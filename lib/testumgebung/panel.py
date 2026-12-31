"""Webpanel: kleiner Server nur auf 127.0.0.1, dieselben Regeln wie die Befehle (alles läuft über core.Umgebung).

Anmeldung: Der Panel-Prozess öffnet den Browser selbst mit einem Einmal-Link. Link und Token werden nie ausgegeben,
solange ein Browser geöffnet werden kann."""
import argparse
import hmac
import json
import os
import re
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from . import config, report, sizing
from .config import Fehler
from .core import Umgebung

IDLE = 30 * 60
TOKEN_TTL = 60
MAX_BODY = 64 * 1024
MAX_BERICHT = 1024 * 1024
MAX_BILD = 20 * 1024 * 1024
HTML = Path(__file__).with_name("panel.html")
CLI = Path(__file__).resolve().parents[2] / "scripts" / "testumgebung"
ORDNER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,100}")
UNERWARTET = "Unerwarteter Fehler im Panel. Es wurde abgebrochen. /testumgebung:status zeigt den Stand."


class Antwort(Exception):
    """Abbruch mit HTTP-Status und lesbarer Meldung."""

    def __init__(self, status, text):
        super().__init__(text)
        self.status = status


def _bad(text="Ungültige Anfrage."):
    return Antwort(400, text)


def _same(a, b):
    return bool(a) and bool(b) and hmac.compare_digest(a.encode(), b.encode())


def _build():
    try:
        from . import build
    except ImportError:
        return None
    return build


# ---------- Hintergrundaufträge ----------
class Jobs:
    """Lange Aktionen. Je Maschine (Schlüssel) läuft höchstens eine."""

    def __init__(self):
        self.all, self.lock, self.next = [], threading.Lock(), 0

    def running(self):
        return [j for j in self.all if j["status"] == "laeuft"]

    def start(self, titel, keys, func):
        keys = set(keys)
        with self.lock:
            busy = next((j for j in self.running() if j["keys"] & keys), None)
            if busy:
                raise Antwort(409, f"Dafür läuft gerade schon „{busy['titel']}“. Bitte warten, bis es fertig ist.")
            self.next += 1
            job = dict(id=self.next, titel=titel, keys=keys, status="laeuft", fortschritt="Wird gestartet",
                       meldung="", details=[], beginn=time.time(), ende=None)
            self.all = [j for j in self.all if j["status"] == "laeuft"] + \
                       [j for j in self.all if j["status"] != "laeuft"][-20:] + [job]
        threading.Thread(target=self._run, args=(job, func), daemon=True).start()
        return job["id"]

    @staticmethod
    def _run(job, func):
        def progress(text):
            job["fortschritt"] = str(text)[:200]

        try:
            result = func(progress) or {}
            job.update(meldung=result.get("meldung", "Fertig."), details=result.get("details", []))
            status = "fehler" if result.get("fehlgeschlagen") else "fertig"
        except Fehler as e:
            job["meldung"], status = str(e), "fehler"
        except Exception as e:  # nie Interna an die Seite geben
            print(f"Panel: unerwarteter Fehler ({type(e).__name__})", file=sys.stderr)
            job["meldung"], status = UNERWARTET, "fehler"
        job.update(ende=time.time(), fortschritt="", status=status)

    def public(self):
        return [dict(j, keys=sorted(j["keys"])) for j in self.all]


# ---------- Berichte ----------
def _report_base(project):
    project = Path(project).resolve()
    base = report.folder(project)
    # Weder .testumgebung noch berichte dürfen aus dem Projekt herausführen.
    return base if base.is_dir() and base.resolve() == base else None


def _inside(base, *parts):
    """Pfad unter base, ohne Verknüpfungen und ohne Ausbruch. Sonst None."""
    rel = Path(*parts)
    if rel.is_absolute() or ".." in rel.parts or "\0" in str(rel):
        return None
    path = base / rel
    try:
        return path if path.resolve() == path and path.is_file() else None
    except (OSError, RuntimeError):
        return None


def _load_report(base, name):
    if not (base and ORDNER.fullmatch(name)):
        return None
    path = _inside(base, name, "bericht.json")
    if not path or path.stat().st_size > MAX_BERICHT:
        return None
    try:
        data = json.loads(path.read_text())
        steps = [dict(id=str(s.get("id", "")), titel=str(s.get("titel", "")), ergebnis=str(s.get("ergebnis", "")),
                      notiz=str(s.get("notiz") or ""), geaendert=bool(s.get("geaendert")),
                      bild=s["bild"] if isinstance(s.get("bild"), str) else None) for s in data["schritte"]]
        return dict(name=name, titel=str(data.get("titel", name)), datum=str(data.get("datum", "")),
                    maschine=str(data.get("maschine", "")), ergebnis=str(data.get("ergebnis", "")), schritte=steps)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return None


def list_reports(project):
    base, out = _report_base(project), []
    for folder in sorted(base.iterdir(), reverse=True) if base else []:
        if len(out) >= 100:
            break
        if data := _load_report(base, folder.name):
            steps = data.pop("schritte")
            out.append(dict(data, schritte=len(steps),
                            fehlgeschlagen=sum(s["ergebnis"] == "fehlgeschlagen" for s in steps)))
    return out


def report_image(project, name, image):
    base = _report_base(project)
    if not (base and ORDNER.fullmatch(name) and image.lower().endswith(".png")):
        return None
    folder = base / name
    path = _inside(folder, image) if folder.resolve() == folder else None
    if not path or path.stat().st_size > MAX_BILD:
        return None
    data = path.read_bytes()
    return data if data.startswith(b"\x89PNG\r\n\x1a\n") else None


# ---------- Panel ----------
def _server_test(project):
    """Der Verbindungstest des Setups, in einem eigenen Prozess, weil er auf die Standardausgabe schreibt."""
    try:
        r = subprocess.run([sys.executable, str(CLI), "--project", str(project), "check"], capture_output=True,
                           text=True, timeout=120, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise Fehler("Der Verbindungstest hat zu lange gedauert.") from None
    lines = (r.stdout + r.stderr).strip().splitlines()
    return dict(meldung="Verbindungstest bestanden." if r.returncode == 0 else "Verbindungstest nicht bestanden.",
                details=lines[-40:], fehlgeschlagen=r.returncode != 0)


class Panel:
    """Zustand und Aktionen. env und build lassen sich für Tests ersetzen."""

    def __init__(self, project, env=None, factory=Umgebung, build=None, idle=IDLE, pruefen=_server_test):
        self.project = str(project)
        self._env, self.factory, self._fixed = env, factory, env is not None
        self.build = build if build is not None else _build()
        self.idle, self.pruefen = idle, pruefen
        self.jobs = Jobs()
        self.lock = threading.RLock()
        self.csrf, self.session = secrets.token_urlsafe(32), None
        self.token, self.token_until = None, 0
        self.last = time.monotonic()
        self.server = None
        self._builds = {}

    # ---------- Anmeldung ----------
    def new_link(self):
        with self.lock:
            self.token, self.token_until = secrets.token_urlsafe(32), time.monotonic() + TOKEN_TTL
            return f"http://127.0.0.1:{self.port}/?start={self.token}"

    def redeem(self, token):
        with self.lock:
            if not (_same(token, self.token) and time.monotonic() < self.token_until):
                return None
            self.token = None
            self.session = secrets.token_urlsafe(32)
            return self.session

    # ---------- Server ----------
    def listen(self):
        panel = self

        class H(Handler):
            app = panel

        self.server = Server(("127.0.0.1", 0), H)
        self.port = self.server.server_address[1]
        threading.Thread(target=self._watch, daemon=True).start()
        return self.server

    def _watch(self):
        while self.server:
            time.sleep(min(5, self.idle / 4))
            if time.monotonic() - self.last > self.idle and not self.jobs.running():
                self.stop()

    def stop(self):
        server, self.server = self.server, None
        if server:
            server.shutdown()

    # ---------- Daten ----------
    @property
    def env(self):
        with self.lock:
            # Ein Setup im Terminal ändert die Einstellungen, während das Panel läuft.
            if self._env is None or (not self._fixed and self._env.cfg != config.load_saved(self.project)[0]):
                self._env = self.factory(self.project)
            return self._env

    def command(self, sub):
        return " ".join(shlex.quote(x) for x in ("python3", str(CLI), "--project", self.project, sub))

    def state(self):
        out = dict(befehle=dict(passwort=self.command("password"), test=self.command("check")),
                   projekt=self.project, buildserver_modul=bool(self.build),
                   zwecke={k: z["titel"] for k, z in sizing.ZWECKE.items() if k != "windows-ui"})
        try:
            env = self.env
            out.update(env.status())
            out["einstellungen"] = {k: env.cfg.get(k) for k in (
                "host", "port", "user", "node", "disk_storage", "image_storage", "bridge", "node_audit", "isolate")}
        except Fehler as e:
            out.update(proxmox=False, fehler=str(e), maschinen=[], hinweise=[], buildserver={}, kapazitaet={},
                       max_vms=None, ttl_hours=None, herkunft="leer", einstellungen={})
        return out

    def machine(self, data, art=None):
        """Eigene Maschine zu VM-Nummer und Name. Beides muss passen: Proxmox verwendet Nummern wieder."""
        for m in self.env.machines():
            if m["vmid"] == data["vmid"] and m["eigene"] and (art is None or m["art"] == art):
                if "name" in data and m["name"] != data["name"]:
                    break
                return m
        raise _bad("Diese Maschine gibt es so nicht (mehr). Bitte die Seite neu laden.")

    def history(self, ziel):
        """CPU und RAM der letzten Stunde in Prozent, direkt aus den Messwerten von Proxmox."""
        env = self.env
        if not env.connected:
            return []
        if ziel == "node":
            if not env.cfg.get("node_audit"):
                return []
            path, used, total = f"/nodes/{env.node}/rrddata", "memused", "memtotal"
        else:
            if not ziel.isdigit():
                raise _bad()
            m = self.machine(dict(vmid=int(ziel)))
            if m["pool"] == "extern":
                return []
            path, used, total = f"/nodes/{env.node}/qemu/{int(ziel)}/rrddata", "mem", "maxmem"
        out = []
        for row in env.client.get(path, timeframe="hour"):
            cpu, mem, size = row.get("cpu"), row.get(used), row.get(total)
            out.append(dict(zeit=row.get("time"), cpu=None if cpu is None else round(float(cpu) * 100, 1),
                            ram=round(float(mem) / float(size) * 100, 1) if mem is not None and size else None))
        return out

    # ---------- Buildserver ----------
    def build_names(self):
        return sorted(self.env.registry.all("buildserver"))

    def _one(self, name):
        if not self.build or name not in self.build_names():
            raise _bad("Diesen Buildserver gibt es nicht.")
        return self.build.Build(self.env, name)

    def usage(self):
        out = {}
        for name in self.build_names() if self.build else []:
            cached = self._builds.get(name)
            if not cached or time.monotonic() - cached[0] > 30:
                try:
                    value = dict(ok=True, werte=self.build.Build(self.env, name).usage())
                except Fehler as e:
                    value = dict(ok=False, fehler=str(e))
                cached = self._builds[name] = (time.monotonic(), value)
            out[name] = cached[1]
        return out

    def cleanup_list(self, general):
        env = self.env
        out = dict(eintraege=[], dateien_nur_admin=[], buildserver={}, fehler=None)
        if env.connected:
            try:
                out.update(env.cleanup_list())
            except Fehler as e:
                out["fehler"] = str(e)
        for name in self.build_names() if self.build else []:
            try:
                out["buildserver"][name] = dict(ok=True, liste=self.build.Build(env, name).cleanup_list(general))
            except Fehler as e:
                out["buildserver"][name] = dict(ok=False, fehler=str(e))
        return out

    # ---------- Aktionen ----------
    def act(self, name, data):
        spec = ACTIONS.get(name)
        if not spec:
            raise Antwort(404, "Unbekannte Aktion.")
        fields, func = spec
        if not isinstance(data, dict) or set(data) - {k.rstrip("?") for k in fields}:
            raise _bad("Unbekannte Angaben in der Anfrage.")
        for key, kind in fields.items():
            optional, key = key.endswith("?"), key.rstrip("?")
            if key not in data:
                if not optional:
                    raise _bad(f"Es fehlt die Angabe „{key}“.")
                continue
            value = data[key]
            if type(value) is not kind or (kind is str and len(value) > 1000) or (kind is int and not 0 <= value < 10**9) \
                    or (kind is list and (len(value) > 500 or not all(type(x) is str and len(x) < 300 for x in value))):
                raise _bad(f"Ungültiger Wert für „{key}“.")
        return func(self, data) or {}

    def _job(self, titel, keys, func):
        return dict(job=self.jobs.start(titel, keys, func))

    def _guard_building(self, m):
        if m.get("in_arbeit") or m.get("aufbau") and any("erstellen" in j["keys"] for j in self.jobs.running()):
            raise Antwort(409, f"{m['name']} wird gerade erstellt. Bitte warten, bis das fertig ist.")

    def a_power(self, d):
        verbs = dict(start="starten", stop="hart ausschalten", shutdown="herunterfahren", reboot="neu starten")
        if d["aktion"] not in verbs:
            raise _bad()
        m, env = self.machine(d), self.env
        self._guard_building(m)
        return self._job(f"{m['name']} {verbs[d['aktion']]}", [f"vm:{m['vmid']}"],
                         lambda p: dict(meldung=f"{env.power(str(m['vmid']), d['aktion'], progress=p)}: erledigt."))

    def a_reset(self, d):
        m, env = self.machine(d, "test"), self.env
        return self._job(f"{m['name']} zurücksetzen", [f"vm:{m['vmid']}"],
                         lambda p: dict(meldung=f"{env.reset(str(m['vmid']), progress=p, reclone=d.get('neu', False))['name']} ist zurückgesetzt."))

    def a_delete(self, d):
        m, env = self.machine(d), self.env
        self._guard_building(m)
        if not (m["art"] == "test" or m.get("aufbau")):
            raise _bad("Vorlagen und Buildserver werden nie gelöscht.")

        def run(progress):
            now = self.machine(d)
            return dict(meldung=f"{env.delete(str(now['vmid']), progress=progress)} (VM {now['vmid']}) ist gelöscht.")

        return self._job(f"{m['name']} (VM {m['vmid']}) löschen", [f"vm:{m['vmid']}"], run)

    def a_extend(self, d):
        m = self.machine(d, "test")
        self.env.extend(str(m["vmid"]), d["stunden"])
        return dict(meldung=f"{m['name']}: Frist um {d['stunden']} Stunden verlängert.")

    def a_create(self, d):
        t, env = self.machine(dict(vmid=d["vorlage"]), "vorlage"), self.env
        if t.get("aufbau"):
            raise _bad("Diese Vorlage ist noch im Aufbau.")

        def run(progress):
            vm = env.start(str(t["vmid"]), name=d.get("name") or None, ttl_hours=d.get("stunden") or None,
                           progress=progress)
            return dict(meldung=f"{vm['name']} (VM {vm['vmid']}) läuft.")

        return self._job(f"Neue Testmaschine aus {t['name']}", ["erstellen"], run)

    def a_template(self, d):
        env = self.env

        def run(progress):
            vm = env.create_linux_template(
                d["name"], zweck=d["zweck"], release=d.get("release") or "24.04", cores=d.get("cores"),
                ram=d.get("ram"), disk=d.get("disk"), packages=d.get("pakete") or [],
                base_vmid=d.get("rohfassung") or None, progress=progress)
            return dict(meldung=f"Vorlage {vm['name']} (VM {vm['vmid']}) ist fertig.")

        return self._job(f"Neue Linux-Vorlage „{d['name']}“", ["erstellen"], run)

    def a_finish(self, d):
        m, env = self.machine(d), self.env
        if not m.get("aufbau"):
            raise _bad(f"{m['name']} ist schon fertig.")
        self._guard_building(m)
        if m["art"] == "bau":
            return self._finish_build(m)
        return self._job(f"{m['name']} fertig einrichten", ["erstellen", f"vm:{m['vmid']}"],
                         lambda p: dict(meldung=f"{env.finish_template(str(m['vmid']), progress=p)['name']} ist fertig."))

    def _finish_build(self, m):
        """Ein halbfertiger Buildserver wird unter seinem Namen weiter eingerichtet."""
        env = self.env
        name = next((n for n, e in env.registry.all("buildserver").items() if e.get("vmid") == m["vmid"]), None)
        if not (self.build and name):
            raise _bad("Zu dieser VM gibt es keinen Buildserver-Eintrag mehr. Bitte entfernen.")

        def run(progress):
            self.build.create_vm(env, str(m["vorlage"]), name, progress=progress)
            return dict(meldung=f"Buildserver {name} ist fertig.")

        return self._job(f"Buildserver {name} fertig einrichten", ["erstellen", f"vm:{m['vmid']}", f"build:{name}"], run)

    def a_refresh(self, d):
        m, env = self.machine(d, "vorlage"), self.env
        return self._job(f"{m['name']} auffrischen", ["erstellen", f"vm:{m['vmid']}"], lambda p: dict(
            meldung=f"Neue Fassung {env.refresh_template(str(m['vmid']), progress=p)['name']} ist fertig."))

    def a_forget(self, d):
        m = self.machine(d, "vorlage")
        if m.get("aufbau"):
            raise _bad("Eine halbfertige VM bitte fortsetzen oder entfernen.")
        if any(f"vm:{m['vmid']}" in j["keys"] for j in self.jobs.running()):
            raise Antwort(409, f"Für {m['name']} läuft gerade etwas.")
        r = self.env.forget_template(str(m["vmid"]))
        return dict(meldung=f"{r['name']} steht nicht mehr in der Liste.", abhaengig=r["abhaengig"],
                    admin_befehl=r["admin_befehl"])

    def a_adopt(self, d):
        self.env.adopt(d["vmid"])
        return dict(meldung=f"VM {d['vmid']} ist übernommen.")

    def a_register(self, d):
        e = self.env.add_template(d["vmid"], d["os"], d["user"])
        return dict(meldung=f"{e['name']} ist als Vorlage eingetragen.")

    def a_limits(self, d):
        new = {}
        for key in ("max_vms", "ttl_hours"):
            new.update(config.validate(key, str(d[key])))
        with self.lock:
            if config.load(self.project)[1] == "Entwurf":
                raise Fehler("Ein Setup ist noch nicht abgeschlossen. Bitte erst /testumgebung:setup beenden.")
            cfg, origin = config.load_saved(self.project)
            if origin == "leer":
                raise Fehler("Noch nichts eingerichtet. Bitte zuerst /testumgebung:setup ausführen.")
            config.save(self.project, {**cfg, **new}, "project" if origin == "Projekt" else "user")
            if self._fixed:
                self._env.cfg.update(new)
            else:
                self._env = None
        return dict(meldung="Obergrenzen gespeichert.")

    def a_servertest(self, d):
        if not self.env.connected:
            raise Fehler("Es ist kein Proxmox eingerichtet: /testumgebung:setup")
        return self._job("Verbindungstest", ["servertest"], lambda p: self.pruefen(self.project))

    def a_cleanup(self, d):
        env, ids, builds = self.env, d.get("ids") or [], d.get("builds") or {}
        general = d.get("allgemein", False)
        if not all(isinstance(v, list) and v and all(isinstance(x, str) for x in v) for v in builds.values()):
            raise _bad()
        if not ids and not builds:
            raise _bad("Nichts ausgewählt.")
        offered = self.cleanup_list(general)
        items = {x["id"]: x for x in offered["eintraege"]}
        servers = {n: self._one(n) for n in builds}
        if len(set(ids)) != len(ids) or set(ids) - set(items):
            raise _bad("Ein Eintrag steht nicht mehr zur Auswahl. Bitte die Liste neu laden.")
        for name, chosen in builds.items():
            entry = offered["buildserver"].get(name) or {}
            if set(chosen) - _ids(entry.get("liste")):
                raise _bad("Ein Eintrag steht nicht mehr zur Auswahl. Bitte die Liste neu laden.")
        for i in ids:
            self._guard_building({"aufbau": items[i]["gruppe"] == "Halbfertige VM", "name": items[i]["name"]})
        keys = ["aufraeumen", *(f"vm:{items[i]['vmid']}" for i in ids), *(f"build:{n}" for n in builds)]

        def run(progress):
            results = env.cleanup(ids, progress=progress) if ids else []
            for name, server in servers.items():
                progress(f"{name} wird aufgeräumt")
                try:
                    results += _results(name, builds[name], server.cleanup(builds[name]))
                except Fehler as e:
                    results.append(dict(name=name, ok=False, fehler=str(e)))
                self._builds.pop(name, None)
            failed = sum(not r.get("ok", True) for r in results)
            return dict(meldung=f"{len(results) - failed} entfernt" + (f", {failed} nicht möglich." if failed else "."),
                        details=[f"{'Entfernt' if r.get('ok', True) else 'Nicht entfernt'}: {r.get('name', r.get('id'))}"
                                 + ("" if r.get("ok", True) else f" ({r.get('fehler', '')})") for r in results],
                        fehlgeschlagen=bool(failed))

        return self._job("Aufräumen", keys, run)

    def a_build_scan(self, d):
        if not self.build:
            raise Fehler("Die Buildserver-Funktionen sind in dieser Version noch nicht dabei.")
        host, port = config.parse_host(d["host"])[0], d.get("port") or 22
        if not 0 < port < 65536:
            raise _bad("Ungültiger Port.")
        return dict(scan=self.build.scan(host, port, d.get("user") or None))

    def a_build_add(self, d):
        if not self.build:
            raise Fehler("Die Buildserver-Funktionen sind in dieser Version noch nicht dabei.")
        env = self.env

        def run(progress):
            self.build.add_external(env, d["name"], d["host"], d["user"], d["hostkey"], d.get("port") or 22)
            return dict(meldung=f"Buildserver {d['name']} ist eingetragen.")

        return self._job(f"Buildserver „{d['name']}“ hinzufügen", [f"build:{d['name']}"], run)

    def a_build_check(self, d):
        server = self._one(d["name"])

        def run(progress):
            info = server.check()
            lines = [f"{label}: {', '.join(map(str, value)) if isinstance(value, list) else value}"
                     for key, label in CHECK.items() if (value := info.get(key)) not in (None, "", [])]
            return dict(meldung="Geprüft." if not info.get("hinweise") else "Geprüft, mit Hinweisen.",
                        details=lines + [str(x) for x in info.get("hinweise") or []])

        return self._job(f"Buildserver „{d['name']}“ prüfen", [f"build:{d['name']}"], run)

    def a_build_remove(self, d):
        self._one(d["name"])
        if any(f"build:{d['name']}" in j["keys"] for j in self.jobs.running()):
            raise Antwort(409, f"Für {d['name']} läuft gerade etwas.")
        r = self.build.remove(self.env, d["name"]) or {}
        self._builds.pop(d["name"], None)
        return dict(meldung=" ".join(filter(None, [f"{d['name']} steht nicht mehr in der Liste.", r.get("hinweis")])),
                    admin_befehl=r.get("admin_befehl"))

    def a_quit(self, d):
        threading.Timer(.3, self.stop).start()
        return dict(meldung="Panel beendet.")


def _ids(listing):
    """Alle auswählbaren IDs einer Liste vom Buildserver, egal wie sie gruppiert ist."""
    if isinstance(listing, dict):
        own = {listing["id"]} if isinstance(listing.get("id"), str) else set()
        return own.union(*map(_ids, listing.values()))
    return set().union(*map(_ids, listing)) if isinstance(listing, list) else set()


def _results(name, chosen, result):
    if isinstance(result, list) and all(isinstance(x, dict) for x in result):
        return [dict(x, name=f"{name}: {x.get('name', x.get('id'))}") for x in result]
    return [dict(name=f"{name}: {i}", ok=True) for i in chosen]


CHECK = dict(os="System", cores="CPU-Kerne", ram="RAM in GB", disk_frei="Frei in GB", kvm="KVM", java="Java",
             sdk="Android-SDK", images="Android-Images", avds="Emulatoren", emulatoren="Laufende Emulatoren")
_VM = {"vmid": int, "name": str}
ACTIONS = {
    "power": ({**_VM, "aktion": str}, Panel.a_power),
    "reset": ({**_VM, "neu?": bool}, Panel.a_reset),
    "delete": (_VM, Panel.a_delete),
    "extend": ({**_VM, "stunden": int}, Panel.a_extend),
    "create": ({"vorlage": int, "name?": str, "stunden?": int}, Panel.a_create),
    "template": ({"name": str, "zweck": str, "release?": str, "cores?": int, "ram?": int, "disk?": int,
                  "pakete?": list, "rohfassung?": int}, Panel.a_template),
    "finish": (_VM, Panel.a_finish),
    "refresh": (_VM, Panel.a_refresh),
    "forget": (_VM, Panel.a_forget),
    "adopt": ({"vmid": int}, Panel.a_adopt),
    "register": ({"vmid": int, "os": str, "user": str}, Panel.a_register),
    "limits": ({"max_vms": int, "ttl_hours": int}, Panel.a_limits),
    "servertest": ({}, Panel.a_servertest),
    "cleanup": ({"ids?": list, "builds?": dict, "allgemein?": bool}, Panel.a_cleanup),
    "build_scan": ({"host": str, "port?": int, "user?": str}, Panel.a_build_scan),
    "build_add": ({"name": str, "host": str, "port?": int, "user": str, "hostkey": str}, Panel.a_build_add),
    "build_check": ({"name": str}, Panel.a_build_check),
    "build_remove": ({"name": str}, Panel.a_build_remove),
    "quit": ({}, Panel.a_quit),
}


# ---------- HTTP ----------
class Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        pass  # nichts über Anfragen ausgeben


class Handler(BaseHTTPRequestHandler):
    app: Panel
    timeout = 30
    server_version, sys_version = "Testumgebung", ""

    def log_message(self, *args):
        pass  # die Anfragezeile kann das Einmal-Token enthalten

    def send(self, status, body, kind="application/json", nonce=None, extra=()):
        if not isinstance(body, bytes):
            body = json.dumps(body, ensure_ascii=False, default=str).encode()
        csp = "default-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
        if nonce:
            csp += f"; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; img-src 'self' data:; connect-src 'self'"
        self.send_response(status)
        for key, value in (("Content-Type", kind + ("; charset=utf-8" if kind != "image/png" else "")),
                           ("Content-Length", str(len(body))), ("Content-Security-Policy", csp),
                           ("X-Content-Type-Options", "nosniff"), ("X-Frame-Options", "DENY"),
                           ("Referrer-Policy", "no-referrer"), ("Cache-Control", "no-store"),
                           ("Cross-Origin-Resource-Policy", "same-origin"),
                           ("Cross-Origin-Opener-Policy", "same-origin"), *extra):
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def text(self, status, message):
        page = f"<!doctype html><meta charset=utf-8><title>Testumgebung</title><p>{message}</p>"
        self.send(status, page.encode(), "text/html")

    def _host_ok(self):
        return self.headers.get_all("Host") == [f"127.0.0.1:{self.app.port}"]

    def _cookie(self):
        return f"testumgebung_{self.app.port}"

    def _session_ok(self):
        for part in (self.headers.get("Cookie") or "").split(";"):
            key, _, value = part.strip().partition("=")
            if key == self._cookie() and _same(value, self.app.session):
                return True
        return False

    def _guard(self, func):
        try:
            if not self._host_ok():
                raise Antwort(403, "Falscher Host.")
            func()
        except Antwort as e:
            self.close_connection = True
            self.send(e.status, dict(fehler=str(e)))
        except Fehler as e:
            self.send(400, dict(fehler=str(e)))
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            self.close_connection = True
        except Exception as e:
            print(f"Panel: unerwarteter Fehler ({type(e).__name__})", file=sys.stderr)
            self.send(500, dict(fehler=UNERWARTET))

    def do_GET(self):
        self._guard(self._get)

    def do_POST(self):
        self._guard(self._post)

    def _get(self):
        app, url = self.app, urlsplit(self.path)
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        if url.path == "/" and "start" in query:
            session = app.redeem(query["start"])
            if not session:
                return self.text(403, "Dieser Link wurde schon benutzt oder ist abgelaufen. "
                                      "Bitte das Panel neu öffnen: /testumgebung:panel")
            app.last = time.monotonic()
            # Weiterleitung aus der Seite selbst: Kommt der Aufruf aus einer Datei, ginge das Strict-Cookie bei einem
            # HTTP-Redirect nicht mit.
            page = b'<!doctype html><meta charset=utf-8><meta http-equiv="refresh" content="0;url=/">' \
                   b'<title>Testumgebung</title>'
            return self.send(200, page, "text/html", extra=[
                ("Set-Cookie", f"{self._cookie()}={session}; HttpOnly; SameSite=Strict; Path=/")])
        if not self._session_ok():
            if url.path == "/":
                return self.text(403, "Keine gültige Sitzung. Bitte das Panel neu öffnen: /testumgebung:panel")
            raise Antwort(403, "Keine gültige Sitzung. Bitte das Panel neu öffnen.")
        app.last = time.monotonic()
        if url.path == "/":
            nonce = secrets.token_urlsafe(18)
            page = HTML.read_text().replace("__NONCE__", nonce).replace("__CSRF__", app.csrf)
            return self.send(200, page.encode(), "text/html", nonce)
        if url.path == "/api/state":
            return self.send(200, app.state())
        if url.path == "/api/jobs":
            return self.send(200, dict(jobs=app.jobs.public()))
        if url.path == "/api/history":
            return self.send(200, dict(werte=app.history(query.get("ziel", "node"))))
        if url.path == "/api/builds":
            return self.send(200, dict(buildserver=app.usage()))
        if url.path == "/api/cleanup":
            return self.send(200, app.cleanup_list(query.get("allgemein") == "1"))
        if url.path == "/api/adoptable":
            return self.send(200, dict(maschinen=app.env.adoptable() if app.env.connected else []))
        if url.path == "/api/recommend":
            return self.send(200, app.env.recommend(query.get("zweck", "")))
        if url.path == "/api/reports":
            return self.send(200, dict(berichte=list_reports(app.project)))
        if url.path == "/api/report":
            data = _load_report(_report_base(app.project), query.get("name", ""))
            if not data:
                raise Antwort(404, "Diesen Bericht gibt es nicht.")
            return self.send(200, data)
        if url.path == "/api/bild":
            data = report_image(app.project, query.get("name", ""), query.get("datei", ""))
            if not data:
                raise Antwort(404, "Dieses Bild gibt es nicht.")
            return self.send(200, data, "image/png")
        raise Antwort(404, "Nicht gefunden.")

    def _post(self):
        app = self.app
        if self.headers.get_all("Origin") != [f"http://127.0.0.1:{app.port}"]:
            raise Antwort(403, "Falscher Ursprung.")
        if not self._session_ok() or not _same(self.headers.get("X-CSRF-Token"), app.csrf):
            raise Antwort(403, "Keine gültige Sitzung. Bitte das Panel neu öffnen.")
        app.last = time.monotonic()
        length = self.headers.get("Content-Length", "")
        if not length.isdigit() or self.headers.get("Transfer-Encoding"):
            raise Antwort(411, "Länge fehlt.")
        if int(length) > MAX_BODY:
            raise Antwort(413, "Die Anfrage ist zu groß.")
        if self.headers.get_content_type() != "application/json":
            raise Antwort(415, "Nur JSON.")
        try:
            data = json.loads(self.rfile.read(int(length)))
        except (ValueError, RecursionError):
            raise _bad() from None
        if not urlsplit(self.path).path.startswith("/api/"):
            raise Antwort(404, "Nicht gefunden.")
        self.send(200, app.act(urlsplit(self.path).path.removeprefix("/api/"), data))


# ---------- Start ----------
def _state_file():
    base = os.environ.get("XDG_RUNTIME_DIR")
    return Path(base) / "testumgebung" / "panel.json" if base and Path(base).is_dir() else config.user_dir() / "panel.json"


def _proc_start(pid):
    """Startzeit eines eigenen Prozesses, sonst None. Schützt davor, eine wiederverwendete PID zu treffen."""
    try:
        if os.stat(f"/proc/{pid}").st_uid != os.getuid():
            return None
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19]
    except (OSError, IndexError):
        return None


def stop_previous(path):
    """Beendet ein früher gestartetes Panel, aber nur, wenn es wirklich noch derselbe Prozess ist."""
    try:
        old = json.loads(path.read_text())
        pid, start = int(old["pid"]), str(old["start"])
    except (OSError, ValueError, KeyError, TypeError):
        return
    if pid <= 1 or pid == os.getpid() or _proc_start(pid) != start:
        return
    try:
        os.kill(pid, signal.SIGTERM)
        for _ in range(30):
            if _proc_start(pid) != start or Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] == "Z":
                return
            time.sleep(.1)
    except OSError:
        return
    raise Fehler("Im schon geöffneten Panel läuft noch eine Aktion. Bitte dort weiterarbeiten oder warten, bis sie fertig ist.")


def _claim_state(path):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    stop_previous(path)
    path.unlink(missing_ok=True)
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
        json.dump(dict(pid=os.getpid(), start=_proc_start(os.getpid())), f)


def _sandboxed_browser():
    """Snap- und Flatpak-Browser dürfen Dateien in $XDG_RUNTIME_DIR nicht lesen."""
    if not shutil.which("xdg-settings"):
        return True
    try:
        name = subprocess.run(["xdg-settings", "get", "default-web-browser"], capture_output=True, text=True,
                              timeout=5, stdin=subprocess.DEVNULL).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return True
    roots = ["/var/lib/snapd/desktop/applications", "/var/lib/flatpak/exports/share/applications",
             str(Path.home() / ".local/share/flatpak/exports/share/applications")]
    return not name or any((Path(r) / name).exists() for r in roots)


def open_link(link):
    """Öffnet den Browser. Wenn möglich über eine nur selbst lesbare Datei, damit das Token nicht in ps steht."""
    target, temp = link, None
    base = os.environ.get("XDG_RUNTIME_DIR")
    if base and Path(base).is_dir() and not os.environ.get("BROWSER") and not _sandboxed_browser():
        temp = Path(base) / "testumgebung" / f"start-{secrets.token_hex(8)}.html"
        temp.parent.mkdir(mode=0o700, exist_ok=True)
        with os.fdopen(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
            f.write(f'<!doctype html><meta charset="utf-8"><meta http-equiv="refresh" content="0;url={link}">')
        target = temp.as_uri()
        cleanup = threading.Timer(TOKEN_TTL, temp.unlink, kwargs=dict(missing_ok=True))
        cleanup.daemon = True
        cleanup.start()
    try:
        if shutil.which("xdg-open") and not os.environ.get("BROWSER"):
            # Ausgaben des Browsers wegwerfen: Sie könnten die Adresse enthalten.
            p = subprocess.Popen(["xdg-open", target], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, start_new_session=True)
            try:
                return p.wait(5) == 0
            except subprocess.TimeoutExpired:
                return True
        return webbrowser.open(target)
    except (OSError, webbrowser.Error):
        return False


def announce(panel, open_browser=True):
    """Öffnet das Panel oder gibt den Link aus, aber nur an ein echtes Terminal."""
    display = os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
    if open_browser and display and open_link(panel.new_link()):
        print("Panel geöffnet", flush=True)
    elif sys.stdout.isatty():
        print(f"Diesen Link innerhalb von {TOKEN_TTL} Sekunden im Browser auf diesem Rechner öffnen:\n"
              f"{panel.new_link()}", flush=True)
    else:
        raise Fehler("Hier kann kein Browser geöffnet werden. Bitte den Panel-Befehl selbst in einem eigenen "
                     "Terminalfenster ausführen.")


def detach(project) -> None:
    """Startet das Panel als eigenen Prozess im Hintergrund und kehrt zurück, sobald der Browser geöffnet ist.
    Der Kindprozess schreibt in eine Leitung statt in ein Terminal und gibt deshalb nie einen Link aus."""
    env = dict(os.environ, TESTUMGEBUNG_PANEL_DETACHED="1",
               PYTHONPATH=str(Path(__file__).resolve().parents[1]), PYTHONDONTWRITEBYTECODE="1")
    child = subprocess.Popen([sys.executable, "-m", "testumgebung.panel", "--project", str(project)], env=env,
                             stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                             start_new_session=True)
    line = child.stdout.readline().strip()
    child.stdout.close()
    if line != "Panel geöffnet":
        raise Fehler(line.removeprefix("Fehler: ") or "Das Panel konnte nicht gestartet werden.")
    print(line)


def serve(project, open_browser=True) -> None:
    """Startet das Panel und kehrt zurück, wenn es beendet wird."""
    panel = Panel(project)
    server = panel.listen()
    state = _state_file()
    previous = None
    try:
        _claim_state(state)
        if threading.current_thread() is threading.main_thread():
            def ende(*_):
                if not panel.jobs.running():  # ein laufender Aufbau darf nicht mittendrin abbrechen
                    threading.Thread(target=panel.stop).start()
            previous = signal.signal(signal.SIGTERM, ende)
        worker = threading.Thread(target=server.serve_forever, kwargs=dict(poll_interval=.2), daemon=True)
        worker.start()
        announce(panel, open_browser)
        if os.environ.pop("TESTUMGEBUNG_PANEL_DETACHED", None):
            # Niemand liest mehr mit: Spätere Meldungen dürfen an keiner geschlossenen Leitung scheitern.
            null = os.open(os.devnull, os.O_WRONLY)
            os.dup2(null, 1)
            os.dup2(null, 2)
        while worker.is_alive():
            worker.join(1)
    except KeyboardInterrupt:
        pass
    finally:
        panel.stop()
        server.server_close()
        for leftover in state.parent.glob("start-*.html"):
            leftover.unlink(missing_ok=True)
        if previous is not None:
            signal.signal(signal.SIGTERM, previous)
        try:
            if json.loads(state.read_text())["pid"] == os.getpid():
                state.unlink()
        except (OSError, ValueError, KeyError, TypeError):
            pass


def main(argv=None):
    p = argparse.ArgumentParser(prog="testumgebung panel", description="Webpanel im Browser öffnen")
    p.add_argument("--project", default=os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd(), help="Projektordner")
    p.add_argument("--no-browser", action="store_true", help="Link im Terminal ausgeben")
    p.add_argument("--detach", action="store_true", help="im Hintergrund weiterlaufen")
    args = p.parse_args(argv)
    try:
        if args.detach:
            detach(args.project)
            return 0
        serve(args.project, not args.no_browser)
        return 0
    except Fehler as e:
        print(f"Fehler: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

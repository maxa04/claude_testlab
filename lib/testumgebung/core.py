"""Kern für MCP-Server und Webpanel: Vorlagen, Testmaschinen, Snapshots, Aufräumen.

Löschregel: Eine Maschine wird nur gelöscht, wenn sie im Test-Pool liegt, das Kennzeichen trägt UND im lokalen
Verzeichnis steht. Im festen Pool nur, solange sie „im Aufbau“ ist. Geprüft wird direkt vor dem Löschen."""
import contextlib
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.request
from pathlib import Path
from urllib.parse import quote

from . import config, proxmox, rights, secret, sizing, ssh
from .config import Fehler
from .registry import Registry

USER = "tester"
TEST, FEST = rights.TEST_POOL, rights.FEST_POOL
UBUNTU = {"24.04": "noble", "26.04": "resolute"}
IMAGES = "https://cloud-images.ubuntu.com"
NAME = re.compile(r"[a-z0-9]([a-z0-9-]{0,30}[a-z0-9])?")
PAKET = re.compile(r"[a-z0-9][a-z0-9.+-]{0,80}")
GB = 1024 ** 3
# Dem Kernel der Cloud-Images fehlen die Grafiktreiber, erst linux-image-generic bringt sie mit.
DESKTOP = ["linux-image-generic", "xfce4", "xfce4-terminal", "xorg", "lightdm", "lightdm-gtk-greeter", "dbus-x11", "at-spi2-core", "xdotool"]
PRIVAT = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
PRIVAT6 = "fc00::/7,fe80::/10"


def _still(_text):
    pass


def _marker(entry_id, building=False):
    return f"testumgebung:{entry_id}" + (":im-aufbau" if building else "")


def cache_dir():
    path = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "testumgebung"
    path.mkdir(parents=True, exist_ok=True)
    return path


class Umgebung:
    """Alle Aktionen auf einem Proxmox-Server mit den Einstellungen eines Projekts. Threadsicher."""

    def __init__(self, project, client=None, node=None):
        self.project = str(project)
        self.cfg, self.origin = config.load_saved(project)  # ein unterbrochenes Setup steuert nie den Betrieb
        self._client, self._node, self._major, self._where = client, node, None, None
        self._lock, self._types = threading.RLock(), {}
        self.registry = Registry(f"{self.cfg.get('host')}:{self.cfg['port']}")

    # ---------- Verbindung ----------
    @property
    def connected(self):
        """Ist Proxmox eingerichtet? Prüft nicht, ob es gerade erreichbar ist."""
        return bool(self.cfg["proxmox"] and not config.missing(self.cfg))

    @property
    def client(self):
        with self._lock:
            if not self._client:
                if not self.connected:
                    raise Fehler("Es ist kein Proxmox-Server eingerichtet. Bitte zuerst /testumgebung:setup ausführen.")
                client = proxmox.Client(self.cfg["host"], self.cfg["port"], self.cfg.get("fingerprint"))
                client.login(self.cfg["user"], secret.load(self.cfg))
                client.password_source = lambda: secret.load(self.cfg)
                self._client = client
            return self._client

    @property
    def node(self):
        with self._lock:
            if not self._node:
                nodes = [n["node"] for n in self.client.get("/nodes")]
                self._node = self.cfg.get("node") or (nodes[0] if len(nodes) == 1 else None)
                if not self._node:
                    raise Fehler("Mehrere Nodes gefunden. Bitte im Setup einen wählen.")
            return self._node

    @property
    def major(self):
        if self._major is None:
            self._major = int(str(self.client.get("/version")["version"]).split(".")[0])
        return self._major

    def _type(self, vmid):
        """qemu oder lxc. Bei eigenen Maschinen zählt das Verzeichnis, sonst die letzte Pool-Liste."""
        e = self.registry.get(vmid)
        return e.get("typ", "qemu") if e else self._types.get(str(vmid), "qemu")

    def _vm(self, vmid, tail=""):
        return f"/nodes/{self.node}/{self._type(vmid)}/{int(vmid)}{tail}"

    def _config(self, vmid):
        c = self.client.get(self._vm(vmid, "/config"))
        return dict(c, name=c["hostname"]) if "hostname" in c else c

    def _pool(self, pool):
        """Mitglieder eines Pools nach VM-Nummer."""
        out = {str(m["vmid"]): m for m in self.client.get(f"/pools/{pool}").get("members") or [] if "vmid" in m}
        self._types.update({i: m.get("type", "qemu") for i, m in out.items()})
        return out

    def _same_name(self, vmid, e, member):
        """Die Pool-Liste hinkt bis zu 10 Sekunden hinterher. Maßgeblich ist die Konfiguration der VM."""
        if member.get("type", "qemu") != e.get("typ", "qemu"):
            return False  # die Nummer gehört inzwischen etwas anderem
        return member.get("name") == e["name"] or self._config(vmid).get("name") == e["name"]

    # ---------- Übersicht ----------
    def capacity(self):
        """Kerne, RAM und Speicherplatz in GB. None, wenn der Account es nicht lesen darf."""
        out = dict(cores=None, ram_total=None, ram_free=None, cpu=None, disk_total=None, disk_free=None)
        if self.cfg["node_audit"]:
            try:
                s = self.client.get(f"/nodes/{self.node}/status")
                m = s["memory"]
                out.update(cores=s["cpuinfo"]["cpus"], cpu=s.get("cpu"), ram_total=round(m["total"] / GB, 1),
                           ram_free=round(m.get("available", m["free"]) / GB, 1))
            except Fehler:
                pass
        try:
            s = self.client.get(f"/nodes/{self.node}/storage/{self.cfg['disk_storage']}/status")
            out.update(disk_total=round(s["total"] / GB, 1), disk_free=round(s["avail"] / GB, 1))
        except Fehler:
            pass
        return out

    def recommend(self, zweck, parallel=1, emulators=1):
        return sizing.recommend(zweck, self.capacity() if self.connected else None, parallel, emulators)

    def machines(self):
        """Alle Maschinen beider Pools. „eigene“ sagt, ob das Plugin sie verwalten darf."""
        known, now, out = self.registry.all(), time.time(), []
        for pool in (TEST, FEST):
            for vmid, m in self._pool(pool).items():
                e = known.get(vmid) or {}
                own = bool(e) and e.get("pool") == pool and self._same_name(vmid, e, m)
                if own:
                    m = dict(m, name=e["name"])
                art = e.get("art") if own else ("vorlage" if m.get("template") else "unbekannt")
                item = dict(vmid=int(vmid), name=m.get("name", ""), pool=pool, eigene=own, art=art,
                            status=m.get("status", "unknown"), cores=m.get("maxcpu"),
                            ram=round((m.get("maxmem") or 0) / GB, 1), disk=round((m.get("maxdisk") or 0) / GB, 1),
                            cpu=m.get("cpu"), ram_used=round((m.get("mem") or 0) / GB, 1), uptime=m.get("uptime", 0))
                if own:
                    item.update({k: e[k] for k in ("os", "zweck", "erstellt", "ablauf", "vorlage", "ip", "aufbau",
                                                   "ersetzt_durch", "snapshot", "typ") if k in e})
                    item["abgelaufen"] = bool(e.get("ablauf") and e["ablauf"] < now)
                    item["in_arbeit"] = self.registry.held(e["id"])
                out.append(item)
        for vmid, e in known.items():
            if e.get("pool") == "extern" and e["art"] == "vorlage":
                out.append(dict(vmid=int(vmid), name=e["name"], pool="extern", eigene=True, art="vorlage", os=e["os"],
                                status="stopped", erstellt=e.get("erstellt")))
        return sorted(out, key=lambda x: (not x.get("abgelaufen"), x["art"] != "test", x["vmid"]))

    def status(self):
        """Gesamtbild für Claude und Panel. Fehler beim Verbinden stehen unter „fehler“."""
        out = dict(proxmox=self.connected, server=self.cfg.get("host"), herkunft=self.origin,
                   max_vms=self.cfg["max_vms"], ttl_hours=self.cfg["ttl_hours"], passwort_ort=None, fehler=None,
                   kapazitaet={}, maschinen=[], hinweise=[], buildserver=self.registry.all("buildserver"))
        if not self.connected:
            out["hinweise"].append("Kein Proxmox eingerichtet: /testumgebung:setup")
            return out
        try:
            if self._where is None:
                self._where = secret.where(self.cfg)
            out["passwort_ort"] = self._where
            out["kapazitaet"], out["maschinen"] = self.capacity(), self.machines()
        except Fehler as e:
            out["fehler"] = str(e)
            return out
        cap, notes = out["kapazitaet"], out["hinweise"]
        if cap.get("disk_total") and cap["disk_free"] < sizing.RESERVE * cap["disk_total"]:
            notes.append(f"Wenig Speicherplatz: nur noch {cap['disk_free']} GB frei.")
        for m in out["maschinen"]:
            if m.get("abgelaufen"):
                notes.append(f"{m['name']} ist abgelaufen. Stoppen oder aufräumen?")
            if m["art"] == "vorlage" and m["eigene"] and not m.get("ersetzt_durch") \
                    and time.time() - (m.get("erstellt") or time.time()) > 30 * 86400:
                notes.append(f"Vorlage {m['name']} ist älter als 30 Tage. Auffrischen empfohlen.")
            if m.get("in_arbeit"):
                notes.append(f"{m['name']} wird gerade bearbeitet. Bitte abwarten.")
            elif m.get("aufbau"):
                notes.append(f"{m['name']} ist noch im Aufbau (Schritt: {m['aufbau']}). Fortsetzen oder entfernen.")
        return out

    # ---------- Eigentum ----------
    def entry(self, ref, art=None):
        """Findet einen Verzeichniseintrag über VM-Nummer oder Namen. Gibt (vmid, Eintrag) zurück."""
        for vmid, e in self.registry.all().items():
            if str(ref) in (vmid, e["name"]):
                if art and e["art"] != art:
                    raise Fehler(f"{e['name']} ist keine {'Testmaschine' if art == 'test' else 'Vorlage'}.")
                return vmid, e
        raise Fehler(f"{ref} steht nicht im Verzeichnis des Plugins. Vorhandene Maschinen zeigt /testumgebung:status.")

    def verify(self, vmid, e):
        """Vergleicht Pool, Name und Kennzeichen mit dem Server, da Proxmox Nummern wiederverwendet."""
        member = self._pool(e["pool"]).get(str(vmid)) if e["pool"] in (TEST, FEST) else None
        if not member:
            raise Fehler(f"{e['name']} (VM {vmid}) liegt nicht mehr im Pool {e['pool']}. Es wurde nichts geändert.")
        if member.get("type", "qemu") != e.get("typ", "qemu"):
            raise Fehler(f"Nummer {vmid} gehört nicht mehr {e['name']} aus dem Verzeichnis. Es wurde nichts geändert.")
        c = self._config(vmid)
        description = str(c.get("description", ""))
        if c.get("name") != e["name"] or _marker(e["id"]) not in description.replace("\n", " ").split(" ")[0]:
            raise Fehler(f"VM {vmid} ist nicht mehr die Maschine {e['name']} aus dem Verzeichnis. Es wurde nichts geändert.")
        return member

    def hold(self, e):
        """Sperrt eine Maschine für andere Aktionen, auch aus dem Panel oder einer zweiten Sitzung."""
        if not e.get("id"):
            return contextlib.nullcontext()
        return self.registry.hold(e["id"], 1, f"{e['name']} wird gerade schon bearbeitet. Bitte warten, bis das fertig ist.")

    def _destroy(self, vmid, e, progress=_still):
        with self.hold(e):
            self._destroy_held(vmid, e, progress)

    def _destroy_held(self, vmid, e, progress):
        self.verify(vmid, e)
        protected = str(self._config(vmid).get("protection", 0)) == "1"
        if not (e["art"] == "test" and e["pool"] == TEST):
            building = str(self._config(vmid).get("description", "")).startswith(_marker(e["id"], True))
            if not (e.get("aufbau") and building):
                raise Fehler(f"{e['name']} ist eine Vorlage oder ein Buildserver und wird nie gelöscht.")
        if protected:
            if e.get("schutz_frei"):
                raise Fehler(f"{e['name']} hat in Proxmox einen Löschschutz bekommen und bleibt deshalb stehen.")
            self.client.put(self._vm(vmid, "/config"), protection=0)  # nur von der Vorlage geerbt
        if self._state(vmid) != "stopped":
            progress(f"{e['name']} wird gestoppt")
            self.client.do("POST", self._vm(vmid, "/status/stop"),
                           {} if self._type(vmid) == "lxc" else dict(timeout=60))
        progress(f"{e['name']} wird gelöscht")
        self.client.do("DELETE", self._vm(vmid), dict(purge=1))
        self.registry.remove(vmid, only=e["id"])
        for name, b in self.registry.all("buildserver").items():
            if b.get("server") == self.registry.server and str(b.get("vmid")) == str(vmid):
                self.registry.remove(name, "buildserver")

    def delete(self, ref, progress=_still):
        """Löscht eine eigene Testmaschine oder eine halbfertige VM. Der Aufrufer muss vorher gefragt haben."""
        vmid, e = self.entry(ref)
        self._destroy(vmid, e, progress)
        return e["name"]

    def forget_template(self, ref):
        """Nimmt eine Vorlage nur aus der Liste. Auf dem Server bleibt sie."""
        vmid, e = self.entry(ref, "vorlage")
        if e.get("aufbau"):
            raise Fehler(f"{e['name']} ist noch im Aufbau. Bitte fortsetzen oder löschen, sonst bleibt sie verwaist zurück.")
        self.registry.remove(vmid)
        return dict(name=e["name"], abhaengig=[x["name"] for x in self.registry.all().values()
                                               if x.get("vorlage") == int(vmid)],
                    admin_befehl=f"qm set {vmid} --protection 0 && qm destroy {vmid}" if e["pool"] == FEST else None)

    def adoptable(self):
        """Maschinen mit Kennzeichen, die nach Neuinstallation nicht im Verzeichnis stehen."""
        known, out = self.registry.all(), []
        for pool, prefix in ((TEST, "ct-"), (FEST, ("cv-", "cb-"))):
            for vmid, m in self._pool(pool).items():
                if vmid in known or not str(m.get("name", "")).startswith(prefix):
                    continue
                found = re.match(r"testumgebung:([0-9a-f]{16})(?!\S)", str(self._config(vmid).get("description", "")))
                if found:
                    out.append(dict(vmid=int(vmid), name=m["name"], pool=pool, id=found[1], template=bool(m.get("template"))))
        return out

    def adopt(self, vmid):
        item = next((x for x in self.adoptable() if x["vmid"] == int(vmid)), None)
        if not item:
            raise Fehler(f"VM {vmid} trägt kein Kennzeichen des Plugins und kann nicht übernommen werden.")
        c, test = self._config(vmid), item["pool"] == TEST
        builder = item["name"].startswith("cb-")
        if not test and not builder and not item["template"]:
            raise Fehler("Nur fertige Vorlagen, Testmaschinen und Buildserver können übernommen werden.")
        now = time.time()
        os_name = "windows" if str(c.get("ostype", "")).startswith("win") else "linux"
        entry = dict(id=item["id"], name=item["name"], pool=item["pool"], erstellt=now, os=os_name, user=USER,
                     art="test" if test else "bau" if builder else "vorlage", schutz_frei=test)
        lxc = dict(typ="lxc") if self._type(vmid) == "lxc" else {}
        if lxc and not builder:
            raise Fehler("Container können nur als Buildserver übernommen werden.")
        entry.update(lxc)
        if test:
            names = [s["name"] for s in self.client.get(self._vm(vmid, "/snapshot"))]
            entry.update(ablauf=now + self.cfg["ttl_hours"] * 3600, snapshot="start" in names)
        self.registry.put(vmid, entry)
        if builder:
            short, taken = re.sub(r"-\d+$", "", item["name"]).removeprefix("cb-"), self.registry.all("buildserver")
            self.registry.put(item["name"] if short in taken else short, dict(
                art="vm", vmid=int(vmid), vm_name=item["name"], server=self.registry.server, erstellt=now, **lxc), "buildserver")
        if builder or test or os_name == "windows":
            entry = dict(entry, hinweis="Der Zugriff klappt nur mit dem SSH-Schlüssel, mit dem die Maschine erstellt "
                         f"wurde. Fehlt er ({ssh.key_file()}), bitte neu erstellen.")
        return entry

    def add_template(self, vmid, os_name, user):
        """Trägt eine vorhandene Vorlage des Nutzers ein. Der Account darf sie nur ansehen und klonen."""
        vmid = int(vmid)
        if os_name not in ("linux", "windows") or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]{0,31}", user):
            raise Fehler("Betriebssystem (linux oder windows) oder Benutzername ist ungültig.")
        if self.registry.get(vmid):
            raise Fehler(f"VM {vmid} ist schon eingetragen.")
        try:
            c = self._config(vmid)
        except Fehler as e:
            if getattr(e, "status", 0) != 403:
                raise
            raise Fehler(f"Der Account darf VM {vmid} noch nicht sehen. In der Proxmox-Shell freigeben: "
                         f"pveum acl modify /vms/{vmid} --users {self.cfg['user']} --roles PVETemplateUser") from None
        if not c.get("template"):
            raise Fehler(f"VM {vmid} ist keine Vorlage.")
        for k, v in c.items():
            bridge = re.search(r"bridge=([^,]+)", str(v)) if re.fullmatch(r"net\d+", k) else None
            if bridge and bridge[1] != self.cfg["bridge"]:
                raise Fehler(f"Die Vorlage nutzt {bridge[1]}, eingerichtet ist {self.cfg['bridge']}. In der Proxmox-Shell "
                             f"freigeben oder die Netzwerkkarte umstellen: qm set {vmid} --{k} virtio,bridge={self.cfg['bridge']}")
        return self.registry.put(vmid, dict(id="", name=c.get("name", f"vm-{vmid}"), pool="extern", art="vorlage",
                                            os=os_name, user=user, erstellt=time.time()))

    # ---------- Erstellen ----------
    def _reserve(self, entry):
        """Trägt eine freie Nummer ein, bevor etwas erstellt wird: Bricht danach etwas ab, bleibt die VM auffindbar.
        Proxmox reserviert Nummern nicht, deshalb gelten auch Einträge laufender Aufträge als belegt."""
        with self.registry.hold("neue-vm", 120):
            known = self.registry.all()
            if any(e["name"] == entry["name"] and e["id"] != entry["id"] for e in known.values()):
                entry["name"] = self._free_name(re.sub(r"-\d+$", "", entry["name"]))
            vmid = int(self.client.get("/cluster/nextid"))
            while (e := known.get(str(vmid))) and e["id"] != entry["id"] and self.registry.held(e["id"]):
                vmid += 1
                try:
                    self.client.get("/cluster/nextid", vmid=vmid)
                except Fehler as err:
                    if getattr(err, "status", 0) != 400:
                        raise
            self.registry.put(vmid, entry)
            return vmid

    def _new(self, make, entry):
        """Holt eine freie Nummer und erstellt. Bei einem Wettlauf um die Nummer noch einmal."""
        for attempt in range(4):
            vmid = self._reserve(entry)
            try:
                self.client.wait(make(vmid), timeout=3600)
                return vmid
            except Fehler as e:
                # Nur wenn Proxmox den Auftrag abgelehnt hat, gibt es sicher keine VM. Bei Netzproblemen bleibt der
                # Eintrag, denn der Auftrag läuft auf dem Server weiter.
                if getattr(e, "status", 0) or getattr(e, "task", False):
                    exists = str(vmid) in self._pool(entry["pool"])
                    if not (exists and _marker(entry["id"]) in str(self._config(vmid).get("description", ""))):
                        self.registry.remove(vmid, only=entry["id"])
                        if attempt < 3 and "already exist" in str(e):
                            continue
                raise
        raise AssertionError

    def clone(self, source, entry, **extra):
        """Klont und nimmt den Löschschutz weg, den Klone von einer fertigen Vorlage übernehmen."""
        vmid = self._new(lambda i: self.client.post(
            self._vm(source, "/clone"), newid=i, name=entry["name"], pool=entry["pool"], **extra), entry)
        self.client.put(self._vm(vmid, "/config"), protection=0)
        self.registry.update(vmid, schutz_frei=True)
        return vmid

    def grow(self, vmid, gb):
        """Vergrößert die Systemplatte auf gb, falls sie kleiner ist."""
        now = re.search(r"size=(\d+)([MGT])", str(self._config(vmid).get("scsi0", "")))
        if not now or int(now[1]) * dict(M=1 / 1024, G=1, T=1024)[now[2]] < gb:
            self.client.do("PUT", self._vm(vmid, "/resize"), dict(disk="scsi0", size=f"{gb}G"))

    def _free_name(self, stem):
        used = {e["name"] for e in self.registry.all().values()} | \
               {m.get("name") for p in (TEST, FEST) for m in self._pool(p).values()}
        return next(n for n in (f"{stem}-{i:02}" for i in range(1, 1000)) if n not in used)

    def _storage(self, name):
        return next((s for s in self.client.get(f"/nodes/{self.node}/storage") if s["storage"] == name), {})

    def upload_file(self, path, content, filename, progress=_still, sha256=None):
        """Lädt nach image_storage, wenn die Datei dort noch nicht liegt. Gibt die Volume-ID zurück."""
        store = self.cfg["image_storage"]
        volid = f"{store}:{content}/{filename}"
        if any(v["volid"] == volid and v.get("size") == os.path.getsize(path)
               for v in self.client.get(f"/nodes/{self.node}/storage/{store}/content", content=content)):
            return volid
        return self.client.upload(self.node, store, content, path, filename, sha256, progress)

    def make_iso(self, files, label, progress=_still):
        """Baut ein kleines ISO aus {Name: Inhalt} und lädt es hoch. Gleicher Inhalt ergibt dieselbe Datei."""
        if not shutil.which("xorriso"):
            raise Fehler("xorriso fehlt. Installieren: sudo apt install xorriso")
        data = {k: v.encode() if isinstance(v, str) else v for k, v in files.items()}
        digest = hashlib.sha256(json.dumps({k: hashlib.sha256(v).hexdigest() for k, v in data.items()},
                                           sort_keys=True).encode()).hexdigest()[:16]
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "inhalt"
            for name, value in data.items():
                (src / name).parent.mkdir(parents=True, exist_ok=True)
                (src / name).write_bytes(value)
            iso = Path(tmp) / f"testumgebung-{digest}.iso"
            subprocess.run(["xorriso", "-as", "mkisofs", "-quiet", "-V", label, "-J", "-joliet-long", "-r",
                            "-o", str(iso), str(src)], check=True, capture_output=True)
            return self.upload_file(iso, "iso", iso.name, progress)

    def ubuntu_image(self, release, progress=_still):
        """Lädt das offizielle Cloud-Image auf diesen Rechner und prüft es. Gibt (Pfad, SHA-256) zurück."""
        if release not in UBUNTU:
            raise Fehler(f"Ubuntu {release} wird nicht unterstützt. Möglich: {', '.join(UBUNTU)}")
        file = f"{UBUNTU[release]}-server-cloudimg-amd64.img"
        base = f"{IMAGES}/{UBUNTU[release]}/current/"
        try:
            with urllib.request.urlopen(base + "SHA256SUMS", timeout=30) as r:
                sums = r.read().decode()
            want = next(x.split()[0] for x in sums.splitlines() if x.endswith("*" + file))
            path = cache_dir() / f"{UBUNTU[release]}-{want[:12]}.qcow2"
            if path.exists():
                return path, want
            tmp, digest, done = path.with_suffix(f".{os.getpid()}.teil"), hashlib.sha256(), 0
            try:
                with urllib.request.urlopen(base + file, timeout=60) as r, open(tmp, "wb") as f:
                    size = int(r.headers.get("Content-Length") or 0)
                    while chunk := r.read(1 << 20):
                        f.write(chunk)
                        digest.update(chunk)
                        done += len(chunk)
                        progress(f"Ubuntu {release} herunterladen {done * 100 // size if size else 0} %")
                if digest.hexdigest() != want:
                    raise Fehler("Die Prüfsumme des Ubuntu-Images stimmt nicht. Bitte erneut versuchen.")
                tmp.replace(path)
            finally:
                tmp.unlink(missing_ok=True)
            return path, want
        except (OSError, StopIteration) as e:
            raise Fehler(f"Ubuntu-Image konnte nicht geladen werden: {e or 'nicht gefunden'}") from None

    def new_entry(self, name, pool, art, os_name, **more):
        return dict(id=secrets.token_hex(8), name=name, pool=pool, art=art, os=os_name, user=USER,
                    erstellt=time.time(), **more)

    def base_params(self, entry, cores, ram, cpu="x86-64-v2-AES"):
        """Gemeinsame Grundwerte jeder neuen VM im festen Pool."""
        params = dict(name=entry["name"], pool=entry["pool"], description=_marker(entry["id"], True), cores=cores,
                      cpu=cpu, memory=ram * 1024, agent="enabled=1", scsihw="virtio-scsi-single", vga="std",
                      keyboard="de", net0=f"virtio,bridge={self.cfg['bridge']},firewall=1")
        if os.environ.get("TESTUMGEBUNG_OHNE_KVM"):  # nur für Tests in einer VM ohne verschachtelte Virtualisierung
            params.update(kvm=0, cpu="qemu64")
        return params

    def create_linux_template(self, name, zweck="linux-ui", release="24.04", cores=None, ram=None, disk=None,
                              packages=(), base_vmid=None, progress=_still):
        """Erstellt eine Ubuntu-Vorlage. base_vmid: auf Proxmox 8 vom Administrator angelegte VM mit Image."""
        if zweck not in ("dienst", "linux-ui", "build", "android"):
            raise Fehler("Zweck für Linux: dienst, linux-ui, build oder android")
        size = self._size(zweck, cores, ram, disk)
        packages = list(packages)
        if bad := [p for p in packages if not PAKET.fullmatch(p)]:
            raise Fehler("Ungültige Paketnamen: " + ", ".join(bad))
        name = self._stem(name, "cv")
        if self.major < 9 and not base_vmid:
            raise Fehler("Auf Proxmox 8 legt der Administrator zuerst die Rohfassung an. Befehl anzeigen: "
                         "testumgebung script image --copy")
        entry = self.new_entry(name, FEST, "vorlage", "linux", zweck=zweck, aufbau="erstellen", groesse=size,
                               desktop=zweck == "linux-ui", release=release)
        with self.hold(entry):
            return self._create_linux(entry, size, packages, base_vmid, progress)

    def _create_linux(self, entry, size, packages, base_vmid, progress):
        zweck, release = entry["zweck"], entry["release"]
        seed = self.make_iso(self._seed(entry, packages), "cidata", progress)
        params = {**self.base_params(entry, size["cores"], size["ram"], "host" if zweck == "android" else "x86-64-v2-AES"),
                  "ostype": "l26", "serial0": "socket", "boot": "order=scsi0", "ide3": f"{seed},media=cdrom"}
        if base_vmid:
            member = self._pool(FEST).get(str(int(base_vmid)))
            if not member or self.registry.get(base_vmid) or member.get("name") != "cv-rohfassung":
                raise Fehler(f"VM {base_vmid} ist keine Rohfassung aus dem Administrator-Skript.")
            vmid = int(base_vmid)
            self.registry.put(vmid, entry)
            self.client.put(self._vm(vmid, "/config"), **{k: v for k, v in params.items() if k != "pool"})
        else:
            path, sha = self.ubuntu_image(release, progress)
            progress("Image wird hochgeladen")
            image = self.upload_file(path, "import", f"testumgebung-{path.name}", progress, sha)
            store = self.cfg["disk_storage"]
            fmt = ",format=qcow2" if self._storage(store).get("type") in ("dir", "nfs", "cifs", "cephfs") else ""
            progress("VM wird erstellt")
            vmid = self._new(lambda i: self.client.post(
                f"/nodes/{self.node}/qemu", vmid=i, **{**params, "name": entry["name"]},
                scsi0=f"{store}:0,import-from={image}{fmt},discard=on,ssd=1,iothread=1"), entry)
        return self.finish_template(vmid, progress)

    def _size(self, zweck, cores, ram, disk):
        rec = self.recommend(zweck)
        size = dict(cores=cores or rec["cores"], ram=ram or rec["ram"], disk=disk or rec["disk"])
        sizing.check_size(zweck, **size)
        cap = self.capacity()
        if cap["cores"] and size["cores"] > cap["cores"]:
            raise Fehler(f"Der Server hat nur {cap['cores']} Kerne.")
        self._room(cap, size["ram"], size["disk"])
        return size

    @staticmethod
    def _room(cap, ram, disk):
        if cap["ram_free"] is not None and cap["ram_free"] - ram < sizing.RESERVE * cap["ram_total"]:
            raise Fehler(f"Zu wenig RAM: {ram} GB nötig, {cap['ram_free']} GB frei, 20 % sollen frei bleiben.")
        if cap["disk_free"] is not None and cap["disk_free"] - disk < sizing.RESERVE * cap["disk_total"]:
            raise Fehler(f"Zu wenig Speicherplatz: {disk} GB nötig, {cap['disk_free']} GB frei, 20 % sollen frei bleiben.")

    def _stem(self, name, prefix):
        name = name.lower().removeprefix(prefix + "-")
        if not NAME.fullmatch(name):
            raise Fehler("Name: nur Kleinbuchstaben, Ziffern und Bindestrich, höchstens 32 Zeichen")
        return self._free_name(f"{prefix}-{name}")

    def _seed(self, entry, packages):
        """Cloud-Init-Dateien für den ersten Start. Enthält keine Geheimnisse, nur den öffentlichen Schlüssel."""
        desktop = entry.get("desktop")
        wanted = ["qemu-guest-agent", "tar", "curl", *(DESKTOP if desktop else []), *packages]
        script = "\n".join([
            "#!/bin/bash", "set -e", "export DEBIAN_FRONTEND=noninteractive", "mkdir -p /var/lib/testumgebung",
            "trap 'echo fehler > /var/lib/testumgebung/ergebnis' ERR",
            "install() { for i in 1 2 3; do apt-get update && apt-get install -y --no-install-recommends \"$@\" "
            "&& return 0; sleep 10; done; return 1; }",
            # Zuerst nur der Agent, damit Fortschritt und Fehler früh sichtbar sind.
            "install qemu-guest-agent", "systemctl start qemu-guest-agent || true",
            "install " + " ".join(wanted), *(["systemctl set-default graphical.target"] if desktop else []),
            "apt-get clean", "echo ok > /var/lib/testumgebung/ergebnis", ""])
        files = [dict(path="/usr/local/sbin/testumgebung-setup", permissions="0755", content=script),
                 dict(path="/usr/local/bin/tu-start", permissions="0755", content=TU_START)]
        if desktop:
            files += [
                dict(path="/etc/lightdm/lightdm.conf.d/50-testumgebung.conf",
                     content=f"[Seat:*]\nautologin-user={USER}\nautologin-user-timeout=0\nuser-session=xfce\n"),
                dict(path="/etc/xdg/autostart/testumgebung.desktop",
                     content="[Desktop Entry]\nType=Application\nName=Testumgebung\n"
                             "Exec=sh -c 'xset s off -dpms; setxkbmap de'\n")]
        user_data = dict(
            hostname=entry["name"], users=[dict(name=USER, shell="/bin/bash", sudo="ALL=(ALL) NOPASSWD:ALL",
                                                lock_passwd=True, ssh_authorized_keys=[ssh.public_key()])],
            keyboard=dict(layout="de"), timezone="Europe/Berlin", ssh_pwauth=False, disable_root=True,
            write_files=files, runcmd=[["/usr/local/sbin/testumgebung-setup"]])
        return {"user-data": "#cloud-config\n" + json.dumps(user_data, ensure_ascii=False, indent=1),
                "meta-data": f"instance-id: {entry['id']}\nlocal-hostname: {entry['name']}\n"}

    def finish_template(self, ref, progress=_still):
        """Richtet eine VM im Aufbau fertig ein. Setzt nach einem Abbruch beim gemerkten Schritt fort."""
        vmid, e = self.entry(ref)
        with self.hold(e):
            return self._finish(vmid, self.registry.get(vmid) or e, progress)

    def _finish(self, vmid, e, progress):
        if not e.get("aufbau"):
            raise Fehler(f"{e['name']} ist schon fertig.")
        if e["art"] == "bau":
            from . import build
            name = next((n for n, b in self.registry.all("buildserver").items() if str(b.get("vmid")) == vmid), None)
            if not name:
                raise Fehler(f"{e['name']} gehört zu keinem Buildserver mehr. Bitte entfernen.")
            return build._finish_vm(self, vmid, name, progress)
        if e["os"] == "windows":
            from . import windows
            return windows.finish(self, vmid, progress)
        self.verify(vmid, e)
        if e["aufbau"] == "erstellen" and e.get("ersetzt"):
            e = self.registry.update(vmid, aufbau="auffrischen")
        if e["aufbau"] == "auffrischen":
            self.power(vmid, "start")
            shell = self.ssh(vmid, 900, progress)
            shell.wait(progress=progress)
            progress("Updates werden installiert")
            shell.run("sudo cloud-init status --wait", timeout=600)
            shell.ok("sudo sh -c 'export DEBIAN_FRONTEND=noninteractive; dpkg --configure -a; apt-get update "
                     "&& apt-get -y full-upgrade && apt-get -y autoremove && apt-get clean'", timeout=3600)
            e = self.registry.update(vmid, aufbau="verallgemeinern")
        if e["aufbau"] == "erstellen":
            self.grow(vmid, e["groesse"]["disk"])
            e = self.registry.update(vmid, aufbau="einrichten")
        if e["aufbau"] == "einrichten":
            self.power(vmid, "start")
            progress("Erster Start, Pakete werden installiert. Das dauert einige Minuten.")
            shell = self.ssh(vmid, 1800, progress)
            shell.wait(progress=progress)
            # Nach einem Fehlschlag, etwa ohne Internet, läuft die Einrichtung beim Fortsetzen noch einmal.
            shell.run("grep -qs fehler /var/lib/testumgebung/ergebnis && sudo rm /var/lib/testumgebung/ergebnis && "
                      "sudo systemd-run sh -c '/usr/local/sbin/testumgebung-setup >>/var/log/cloud-init-output.log 2>&1'")
            end = time.monotonic() + 3600
            while not (result := shell.run("cat /var/lib/testumgebung/ergebnis 2>/dev/null").out.strip()):
                if time.monotonic() > end:
                    raise Fehler("Die Einrichtung dauert zu lange.")
                line = shell.run("sudo tail -n1 /var/log/cloud-init-output.log").out.strip()
                progress("Einrichtung: " + line[:100])
                time.sleep(5)
            if result != "ok":
                log = shell.run("sudo tail -n 25 /var/log/cloud-init-output.log").out
                raise Fehler(f"Die Einrichtung in der VM ist fehlgeschlagen:\n{log}")
            e = self.registry.update(vmid, aufbau="verallgemeinern")
        if e["aufbau"] in ("verallgemeinern", "umwandeln"):
            self.generalize(vmid, progress)
        return self._probe_and_list(vmid, progress)

    def generalize(self, vmid, progress=_still):
        """Macht eine Linux-VM klonfest und wandelt sie in eine Vorlage um."""
        progress("Vorlage wird klonfest gemacht")
        if self.registry.get(vmid)["aufbau"] == "umwandeln":
            self.power(vmid, "shutdown")  # schon bereinigt, die Hostschlüssel sind weg
        else:
            if self._state(vmid) == "stopped":
                self.registry.update(vmid, hostkey=None)
                self.power(vmid, "start")
            shell = self.ssh(vmid, 900, progress)
            shell.ok("sudo sh -c 'cloud-init clean --logs --seed; rm -f /etc/netplan/50-cloud-init.yaml "
                     "/etc/ssh/ssh_host_* /var/lib/dbus/machine-id; truncate -s 0 /etc/machine-id; "
                     "rm -rf /var/log/journal/*; fstrim -a || true; sync'", timeout=300)
            self.registry.update(vmid, aufbau="umwandeln")
            self.power(vmid, "shutdown")
        changes = dict(ciuser=USER, sshkeys=quote(ssh.public_key(), safe=""), ipconfig0="ip=dhcp", ciupgrade=0)
        current = self._config(vmid)
        if self.major < 8 or "ciupgrade" in current:
            changes.pop("ciupgrade")
        if "ide3" in current:
            changes["delete"] = "ide3"
        self.client.put(self._vm(vmid, "/config"), **changes)
        if "ide2" not in current:
            self.client.put(self._vm(vmid, "/config"), ide2=f"{self.cfg['disk_storage']}:cloudinit")
        if self.cfg["isolate"]:
            self._isolate(vmid)
        self._to_template(vmid, progress)

    def _to_template(self, vmid, progress=_still):
        if not self._config(vmid).get("template"):
            progress("Umwandeln in eine Vorlage")
            self.client.do("POST", self._vm(vmid, "/template"))
        self.registry.update(vmid, aufbau="probelauf")

    def _isolate(self, vmid):
        """Sperrt Ziele im lokalen Netz. Klone übernehmen die Firewall-Regeln der Vorlage."""
        base = self._vm(vmid, "/firewall")
        for r in sorted(self.client.get(base + "/rules"), key=lambda r: -r["pos"]):
            self.client.delete(f"{base}/rules/{r['pos']}")
        nets = ",".join(PRIVAT)
        # Proxmox fügt neue Regeln oben ein, deshalb steht die Sperre hier zuerst.
        for dest in (nets, PRIVAT6):
            self.client.post(base + "/rules", type="out", action="DROP", dest=dest, enable=1, comment="kein lokales Netz")
            for proto in ("udp", "tcp"):
                self.client.post(base + "/rules", type="out", action="ACCEPT", dest=dest, proto=proto, dport="53", enable=1)
        self.client.post(base + "/rules", type="in", action="ACCEPT", proto="tcp", dport="22", source=nets, enable=1)
        self.client.put(base + "/options", enable=1, dhcp=1, policy_in="DROP", policy_out="ACCEPT")

    def isolation_works(self, ref):
        """Prüft aus einer Linux-Testmaschine heraus, ob der Proxmox-Server unerreichbar ist."""
        vmid, _ = self.entry(ref, "test")
        r = self.ssh(vmid).run(f"timeout 5 bash -c '</dev/tcp/{self.cfg['host']}/{self.cfg['port']}' "
                               "2>/dev/null && echo offen || echo zu")
        if r.out.strip() not in ("offen", "zu"):
            raise Fehler("Die Abschottung konnte nicht geprüft werden: " + (r.err.strip()[-300:] or "keine Antwort"))
        return r.out.strip() == "zu"

    def _probe_and_list(self, vmid, progress):
        """Probeklon starten, SSH und Konsole prüfen, dann eintragen und vor Löschen schützen."""
        progress("Probelauf mit einem Klon")
        _, e = self.entry(vmid)
        clone = self.start(vmid, name="probe", snapshot=False, progress=progress)["vmid"]
        try:
            if e.get("desktop") and e["os"] == "linux":
                progress("Desktop wird geprüft")
                if self.ssh(clone).run(f"for i in $(seq 90); do pgrep -u {USER} xfce4-session && exit 0; sleep 2; done; exit 1",
                                       timeout=240).rc:
                    raise Fehler("Der Desktop ist im Probelauf nicht gestartet. Die Vorlage bleibt im Aufbau.")
            with self.console(clone) as c:
                c.screenshot()
        finally:
            self._destroy(clone, self.registry.get(clone), progress)
        self.client.put(self._vm(vmid, "/config"), description=_marker(e["id"]), protection=1)
        entry = self.registry.update(vmid, aufbau=None, erstellt=time.time())
        if old := e.get("ersetzt"):
            if self.registry.get(old):
                self.registry.update(old, ersetzt_durch=int(vmid))
        progress("Vorlage ist fertig")
        return dict(vmid=int(vmid), **entry)

    def refresh_template(self, ref, progress=_still):
        """Neue Fassung einer eigenen Linux-Vorlage mit aktuellen Updates. Die alte bleibt bestehen."""
        old, e = self.entry(ref, "vorlage")
        if e["pool"] != FEST or e["os"] != "linux" or e.get("aufbau"):
            raise Fehler("Auffrischen geht nur mit fertigen, vom Plugin erstellten Linux-Vorlagen. "
                         "Windows-Vorlagen bitte neu erstellen.")
        self.verify(old, e)
        stem = re.sub(r"-\d+$", "", e["name"]).removeprefix("cv-")
        entry = self.new_entry(self._stem(stem, "cv"), FEST, "vorlage", "linux", zweck=e.get("zweck"),
                               aufbau="auffrischen", groesse=e.get("groesse"), desktop=e.get("desktop"),
                               release=e.get("release"), ersetzt=int(old))
        with self.hold(entry):
            progress("Vorlage wird kopiert")
            vmid = self.clone(old, entry, full=1, storage=self.cfg["disk_storage"], description=_marker(entry["id"], True))
            self.client.put(self._vm(vmid, "/config"), sshkeys=quote(ssh.public_key(), safe=""))
            return self.finish_template(vmid, progress)

    # ---------- Testmaschinen ----------
    def _state(self, vmid):
        return self.client.get(self._vm(vmid, "/status/current"))["status"]

    def power(self, ref, action, progress=_still):
        """start, stop (hart), shutdown (sauber, notfalls hart), reboot"""
        if action not in ("start", "stop", "shutdown", "reboot"):
            raise Fehler("Aktion: start, stop, shutdown oder reboot")
        vmid, e = self.entry(ref)
        with self.hold(e):
            return self._power(vmid, e, action, progress)

    def _power(self, vmid, e, action, progress):
        self.verify(vmid, e)
        state = self._state(vmid)
        if (action == "start") == (state == "running") and action != "reboot":
            return e["name"]
        progress(f"{e['name']}: {action}")
        extra = dict(timeout=180, forceStop=1) if action == "shutdown" else dict(timeout=180) if action == "reboot" else {}
        self.client.do("POST", self._vm(vmid, f"/status/{action}"), extra, 400)
        return e["name"]

    def _limits(self, template_id, without=None):
        """without: VM, die gleich ersetzt wird und deshalb nicht mitzählt"""
        active = [i for i in self._pool(TEST) if i != str(without) and self._state(i) == "running"]
        if len(active) >= self.cfg["max_vms"]:
            raise Fehler(f"Es laufen schon {len(active)} von höchstens {self.cfg['max_vms']} Testmaschinen. "
                         "Erst eine stoppen oder aufräumen.")
        cap, c = self.capacity(), self._config(template_id)
        cores = int(c.get("cores", 1)) * int(c.get("sockets", 1))
        running = [m for p in (TEST, FEST) for i, m in self._pool(p).items()
                   if m.get("status") == "running" and i != str(without)]
        used = sum(m.get("maxcpu", 0) for m in running)
        if cap["cores"] and used + cores > cap["cores"]:
            raise Fehler(f"Zu wenig Kerne: {used} von {cap['cores']} sind durch laufende Testumgebungs-VMs belegt, "
                         f"{cores} werden gebraucht.")
        ram = int(str(c.get("memory", 512)).split(",")[0].removeprefix("current=")) / 1024
        if without and cap["ram_free"] is not None and self._state(without) == "running":
            ram = max(0, ram - self._pool(TEST).get(str(without), {}).get("mem", 0) / GB)  # wird dabei frei
        self._room(cap, ram, 5)

    def _disk_stores(self, vmid):
        """Speicher, auf denen die Platten einer VM liegen."""
        return {str(v).split(":")[0] for k, v in self._config(vmid).items()
                if re.fullmatch(r"(scsi|virtio|sata|ide|efidisk|tpmstate)\d+", k) and ":" in str(v)
                and ("media=cdrom" not in str(v) or "cloudinit" in str(v))}

    def start(self, template, name=None, ttl_hours=None, snapshot=True, progress=_still, checked=False):
        """Erstellt aus einer Vorlage eine Testmaschine, wartet auf SSH und legt den Start-Snapshot an."""
        tid, t = self.entry(template, "vorlage")
        if t.get("aufbau") and t["aufbau"] != "probelauf":
            raise Fehler(f"{t['name']} ist noch im Aufbau.")
        if not checked:
            self._limits(tid)
        stem = name or re.sub(r"-\d+$", "", t["name"]).removeprefix("cv-").lower()
        hours = ttl_hours or self.cfg["ttl_hours"]
        entry = self.new_entry(self._stem(re.sub(r"[^a-z0-9-]", "-", stem)[:28].strip("-"), "ct"), TEST, "test", t["os"],
                               vorlage=int(tid), ablauf=time.time() + hours * 3600, desktop=t.get("desktop"))
        entry["user"] = t.get("user", USER)
        with self.hold(entry):
            return self._start(tid, t, entry, snapshot, progress)

    def _start(self, tid, t, entry, snapshot, progress):
        feature = self.client.get(self._vm(tid, "/feature"), feature="clone").get("hasFeature")
        if t["pool"] == "extern" and self._disk_stores(tid) - {self.cfg["disk_storage"]}:
            feature = False  # auf dem fremden Speicher darf der Account nichts anlegen
        full = {} if feature else dict(full=1, storage=self.cfg["disk_storage"])
        progress(f"{entry['name']} wird geklont" + ("" if feature else " (vollständige Kopie, das dauert länger)"))
        vmid = self.clone(tid, entry, description=_marker(entry["id"]), **full)
        if t["os"] == "linux":  # auch übernommene Vorlagen tragen womöglich einen älteren Schlüssel
            self.client.put(self._vm(vmid, "/config"), sshkeys=quote(ssh.public_key(), safe=""))
        self.power(vmid, "start")
        shell = self.ssh(vmid, 1800 if t["os"] == "windows" else 900, progress)
        shell.wait(progress=progress)
        if t["os"] == "linux":
            shell.run("sudo -n cloud-init status --wait >/dev/null 2>&1", timeout=600)
        if snapshot:
            if self.client.get(self._vm(vmid, "/feature"), feature="snapshot").get("hasFeature"):
                progress("Start-Snapshot wird angelegt")
                self.client.do("POST", self._vm(vmid, "/snapshot"), dict(
                    snapname="start", description="Zustand direkt nach dem Erstellen"))
                self.registry.update(vmid, snapshot=True)
            else:
                self.registry.update(vmid, snapshot=False)
        return dict(vmid=int(vmid), **self.registry.get(vmid))

    def reset(self, ref, progress=_still, reclone=False):
        """Zurück auf den Start-Snapshot. Ohne Snapshot wird mit reclone=True gelöscht und neu geklont; danach muss
        der Aufrufer ausdrücklich gefragt haben."""
        vmid, e = self.entry(ref, "test")
        with self.hold(e):
            return self._reset(vmid, e, reclone, progress)

    def _reset(self, vmid, e, reclone, progress):
        self.verify(vmid, e)
        if e.get("snapshot"):
            progress("Zurücksetzen auf den Start-Snapshot")
            self.client.do("POST", self._vm(vmid, "/snapshot/start/rollback"))
            # Neuere Fehlerbilder verhindern auf manchen Speichern (ZFS) das Zurücksetzen; Proxmox meldet das selbst.
            self.power(vmid, "start")
            self.registry.update(vmid, ip=None)
            self.ssh(vmid, 900, progress).wait(progress=progress)
            return dict(vmid=int(vmid), **self.registry.get(vmid))
        template = self.registry.get(e.get("vorlage")) or {}
        if template.get("art") != "vorlage" or template.get("aufbau"):
            raise Fehler(f"{e['name']} hat keinen Start-Snapshot, und ihre Vorlage steht nicht mehr in der Liste. "
                         "Es wurde nichts geändert.")
        if not reclone:
            raise Fehler(f"{e['name']} hat keinen Start-Snapshot. Zurücksetzen hieße: löschen und aus {template['name']} "
                         "neu erstellen. Bitte dafür maschine_loeschen und danach maschine_starten verwenden.")
        self._config(e["vorlage"])
        self._limits(e["vorlage"], without=vmid)
        hours = max(1, int((e["ablauf"] - time.time()) / 3600)) if e.get("ablauf") else None
        stem = re.sub(r"-\d+$", "", e["name"]).removeprefix("ct-")
        self._destroy(vmid, e, progress)
        return self.start(e["vorlage"], stem, hours, progress=progress, checked=True)

    def snapshots(self, ref):
        vmid, _ = self.entry(ref, "test")
        return [dict(name=s["name"], zeit=s.get("snaptime"), text=s.get("description", "").strip())
                for s in self.client.get(self._vm(vmid, "/snapshot")) if s["name"] != "current"]

    def snapshot_failure(self, ref, note=""):
        """Hält den Zustand nach einem Fehler fest, sammelt Logs und verlängert die Ablaufzeit um 24 Stunden."""
        vmid, e = self.entry(ref, "test")
        with self.hold(e):
            return self._snapshot_failure(vmid, e, note)

    def _snapshot_failure(self, vmid, e, note):
        self.verify(vmid, e)
        out = dict(snapshot=None, logs="")
        if e.get("snapshot"):
            out["snapshot"] = "fehler-" + time.strftime("%Y%m%d-%H%M%S")
            self.client.do("POST", self._vm(vmid, "/snapshot"), dict(snapname=out["snapshot"], description=note[:500]))
        try:
            out["logs"] = self.logs(vmid)
        except Fehler as err:
            out["logs"] = f"Logs nicht lesbar: {err}"
        self.registry.update(vmid, ablauf=max(e.get("ablauf") or 0, time.time()) + 86400)
        return out

    def extend(self, ref, hours):
        vmid, e = self.entry(ref, "test")
        low, high = config.LIMITS["ttl_hours"]
        if not low <= int(hours) <= high:
            raise Fehler(f"Stunden: {low} bis {high}")
        return self.registry.update(vmid, ablauf=max(e.get("ablauf") or 0, time.time()) + int(hours) * 3600)

    def logs(self, ref, lines=300):
        vmid, e = self.entry(ref)
        if e["os"] == "windows":
            cmd = ("powershell -NoProfile -Command \"[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
                   "Get-WinEvent -FilterHashtable @{LogName='System','Application';Level=1,2,3} "
                   f"-MaxEvents {int(lines) // 3} -ErrorAction SilentlyContinue | Format-List TimeCreated,ProviderName,Message\"")
        else:
            cmd = f"sudo -n journalctl -b --no-pager -n {int(lines)}; tail -n 100 ~/testumgebung/logs/*.log 2>/dev/null"
        return self.ssh(vmid).run(cmd, timeout=120).out

    # ---------- Zugriff auf eine Maschine ----------
    def _agent(self, vmid, tail, **params):
        return self.client.get(self._vm(vmid, "/agent/" + tail), **params)

    def ip(self, vmid, timeout=60, progress=_still):
        """IPv4-Adresse aus dem Guest Agent, bei Containern von Proxmox. Das Netz wird nie abgesucht."""
        from . import container
        end, lxc = time.monotonic() + timeout, self._type(vmid) == "lxc"
        while True:
            try:
                if lxc and (found := container.ip(self, vmid)):
                    return found
                for i in [] if lxc else self._agent(vmid, "network-get-interfaces")["result"]:
                    if i.get("name", "").startswith(("lo", "docker", "br-", "veth", "virbr", "Loopback")):
                        continue
                    for a in i.get("ip-addresses") or []:
                        ip = a["ip-address"]
                        if a["ip-address-type"] == "ipv4" and not ip.startswith(("127.", "169.254.")):
                            return ip
            except Fehler as e:
                if getattr(e, "status", 0) == 403:
                    raise
            if time.monotonic() > end:
                raise Fehler("Der Container hat keine Adresse bekommen. Gibt es im Netz einen DHCP-Server?" if lxc else
                             "Der Guest Agent meldet keine Adresse. Die Konsole zeigt, wo die Maschine hängt.")
            progress("Warten auf die Netzwerkadresse" if lxc else "Warten auf den Guest Agent")
            time.sleep(3)

    def ssh(self, ref, timeout=60, progress=_still):
        """SSH-Verbindung. Der Hostschlüssel kommt über den Guest Agent, nicht aus dem Netz."""
        vmid, e = self.entry(ref)
        self.verify(vmid, e)
        key = e.get("hostkey")
        if not key and e.get("typ") == "lxc":
            from . import container
            key = container.hostkey(self, vmid)
        ip = self.ip(vmid, timeout, progress)
        path = r"C:\ProgramData\ssh\ssh_host_ed25519_key.pub" if e["os"] == "windows" else \
            "/etc/ssh/ssh_host_ed25519_key.pub"
        end = time.monotonic() + max(timeout, 120)
        if e.get("typ") != "lxc" and (not key or e.get("aufbau") not in (None, "verallgemeinern")):
            problem = "kein gültiger Schlüssel"
            while True:
                try:
                    key = self._agent(vmid, "file-read", file=path)["content"].strip()
                    if key.startswith("ssh-ed25519 "):
                        break
                except Fehler as err:
                    problem = err
                    if getattr(err, "status", 0) == 403:
                        end = 0
                if time.monotonic() > end:
                    raise Fehler(f"Der SSH-Hostschlüssel von {e['name']} ist nicht lesbar: {problem}")
                time.sleep(3)
        if key != e.get("hostkey") or ip != e.get("ip"):
            self.registry.update(vmid, hostkey=key, ip=ip)
        return ssh.Ssh(ip, e.get("user", USER), key, windows=e["os"] == "windows")

    def console(self, ref):
        from .console import Console
        vmid, e = self.entry(ref)
        if e.get("typ") == "lxc":
            raise Fehler(f"{e['name']} ist ein Container und hat keinen Bildschirm.")
        self.verify(vmid, e)
        for attempt in range(3):  # direkt nach dem Start oder unter Last klappt der erste Aufbau nicht immer
            try:
                return Console(self.client, self.node, int(vmid), "de")
            except Fehler as err:
                if attempt == 2 or getattr(err, "status", 0) in (401, 403) or self._state(vmid) != "running":
                    raise
                time.sleep(3)
        raise AssertionError

    def launch(self, ref, command):
        """Startet ein Programm in der sichtbaren Sitzung des Testbenutzers. Gibt die Logdatei zurück."""
        vmid, e = self.entry(ref)
        if e.get("typ") == "lxc":
            raise Fehler(f"{e['name']} ist ein Container und hat keinen Bildschirm.")
        shell = self.ssh(vmid)
        if e["os"] == "windows":
            from . import windows
            return windows.launch(shell, command)
        run = "tu-start"
        if shell.run("test -x /usr/local/bin/tu-start").rc:  # eigene Vorlage des Nutzers
            run = "bash ~/testumgebung/tu-start"
            shell.ok("mkdir -p ~/testumgebung && cat > ~/testumgebung/tu-start", TU_START)
        return shell.ok(run, command, timeout=30).strip()

    # ---------- Aufräumen ----------
    def cleanup_list(self):
        """Alles, was gelöscht werden könnte. Vorlagen und Buildserver stehen hier nie."""
        now, items = time.time(), []
        pools = {TEST: self._pool(TEST), FEST: self._pool(FEST)}
        for vmid, e in self.registry.all().items():
            if e["pool"] == "extern":
                continue
            m = pools[e["pool"]].get(vmid)
            if not m and (self.registry.held(e["id"]) or now - e["erstellt"] < 3600):
                continue  # Proxmox nimmt eine VM erst in den Pool auf, wenn das Erstellen fertig ist
            base = dict(vmid=int(vmid), name=e["name"], alter_stunden=round((now - e["erstellt"]) / 3600, 1),
                        groesse_gb=round((m or {}).get("maxdisk", 0) / GB, 1))
            if not m or not self._same_name(vmid, e, m):
                items.append(dict(base, id=f"eintrag:{vmid}:{e['id']}", gruppe="Veralteter Eintrag", hinweis="nur aus der Liste nehmen"))
            elif e["art"] == "test":
                expired = bool(e.get("ablauf") and e["ablauf"] < now)
                items.append(dict(base, id=f"vm:{vmid}:{e['id']}", gruppe="Testmaschine", abgelaufen=expired, status=m.get("status"),
                                  hinweis="abgelaufen" if expired else "noch gültig"))
                items += [dict(id=f"snapshot:{vmid}:{e['id']}:{s['name']}", gruppe="Fehler-Snapshot", vmid=int(vmid),
                               name=f"{e['name']} / {s['name']}", alter_stunden=round((now - (s["zeit"] or now)) / 3600, 1),
                               hinweis=s["text"][:100])
                          for s in self.snapshots(vmid) if s["name"].startswith("fehler-")]
            elif e.get("aufbau") and not self.registry.held(e["id"]):
                items.append(dict(base, id=f"vm:{vmid}:{e['id']}", gruppe="Halbfertige VM", status=m.get("status"),
                                  hinweis=f"stehen geblieben bei: {e['aufbau']}"))
        files = []
        store = self.cfg["image_storage"]
        for content in ("iso", "import"):
            try:
                files += [dict(datei=v["volid"], groesse_gb=round(v.get("size", 0) / GB, 2),
                               admin_befehl=f"pvesm free {v['volid']}")
                          for v in self.client.get(f"/nodes/{self.node}/storage/{store}/content", content=content)
                          if v["volid"].split("/")[-1].startswith("testumgebung-")]
            except Fehler:
                pass
        items.sort(key=lambda x: (not x.get("abgelaufen"), x["gruppe"], -x["alter_stunden"]))
        return dict(eintraege=items, dateien_nur_admin=files)

    def cleanup(self, ids, progress=_still):
        """Löscht genau die übergebenen Einträge aus cleanup_list. Der Aufrufer muss vorher gefragt haben."""
        allowed, out = {x["id"]: x for x in self.cleanup_list()["eintraege"]}, []
        for i in ids:
            item = allowed.get(i)
            try:
                if not item:
                    raise Fehler("steht nicht mehr zur Auswahl")
                kind, vmid, entry_id, *rest = i.split(":", 3)
                e = self.registry.get(vmid)
                if not e or e["id"] != entry_id:  # Proxmox vergibt Nummern neu
                    raise Fehler("ist nicht mehr dieselbe Maschine")
                if kind == "vm":
                    self._destroy(vmid, e, progress)
                elif kind == "snapshot":
                    self.verify(vmid, e)
                    self.client.do("DELETE", self._vm(vmid, f"/snapshot/{rest[0]}"))
                else:
                    self.registry.remove(vmid, only=entry_id)
                out.append(dict(id=i, name=item["name"], ok=True))
            except Fehler as err:
                out.append(dict(id=i, name=item["name"] if item else i, ok=False, fehler=str(err)))
        return out


# Startet ein Programm in der sichtbaren Sitzung. Der Befehl kommt über die Standardeingabe,
# damit Anführungszeichen unterwegs nichts verändern.
TU_START = """#!/bin/bash
cmd=$(cat)
dir="$HOME/testumgebung/logs"; mkdir -p "$dir"
log="$dir/$(date +%Y%m%d-%H%M%S)-$$.log"
export DISPLAY=:0 XAUTHORITY="$HOME/.Xauthority" XDG_RUNTIME_DIR="/run/user/$(id -u)"
export DBUS_SESSION_BUS_ADDRESS="unix:path=$XDG_RUNTIME_DIR/bus"
cd "$HOME/testumgebung/projekt" 2>/dev/null || cd "$HOME"
setsid nohup bash -c "$cmd" >"$log" 2>&1 </dev/null &
echo "$log"
"""

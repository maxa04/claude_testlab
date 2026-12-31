"""Befehle, die das geführte Setup aufruft."""
import argparse
import getpass
import json
import os
import shutil
import subprocess
import sys

from . import config, core, proxmox, rights, secret
from .config import Fehler


def _ready(cfg):
    if not cfg["proxmox"]:
        raise Fehler("Proxmox-Zugriff ist nicht gewährt. Zum Ändern /testumgebung:setup starten.")
    if gaps := config.missing(cfg):
        raise Fehler("Es fehlen noch Angaben: " + ", ".join(gaps))
    return cfg


def _client(cfg, password):
    client = proxmox.Client(cfg["host"], cfg["port"], cfg.get("fingerprint"))
    client.login(cfg["user"], password)
    return client


def doctor():
    ok = sys.version_info >= (3, 10)
    print(("OK     " if ok else "FEHLT  ") + f"Python 3.10 oder neuer (gefunden: {sys.version.split()[0]})")
    if shutil.which("secret-tool"):
        print("OK     Schlüsselbund-Werkzeug secret-tool")
    else:
        print("FEHLT  secret-tool, empfohlen: sudo apt install libsecret-tools\n"
              "       Ohne bleibt das Passwort nur bis zur Abmeldung gespeichert.")
    for name, package, why in (("ssh", "openssh-client", "nötig für alle Maschinen"),
                               ("xorriso", "xorriso", "nötig zum Erstellen von Vorlagen")):
        found = bool(shutil.which(name))
        ok = ok and found
        print(f"OK     {name}" if found else f"FEHLT  {name}, {why}: sudo apt install {package}")
    return 0 if ok else 1


def password(cfg):
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise Fehler("Das Passwort wird nur in einem echten Terminal abgefragt. "
                     "Bitte den Befehl selbst in einem Terminalfenster ausführen.")
    print(f"Proxmox-Account {cfg['user']} auf {cfg['host']}:{cfg['port']}")
    pw = getpass.getpass("Passwort (Eingabe bleibt unsichtbar): ")
    if not pw:
        raise Fehler("Kein Passwort eingegeben.")
    _client(cfg, pw)
    print(f"Anmeldung erfolgreich. Gespeichert: {secret.store(cfg, pw)}.")
    return 0


def check(cfg):
    client = _client(cfg, secret.load(cfg))
    errors = 0

    def line(ok, text):
        nonlocal errors
        errors += not ok
        print(("OK      " if ok else "FEHLER  ") + text)

    line(True, "Anmeldung")
    release = str(client.get("/version").get("version", ""))
    head = release.split(".")[0]
    major = int(head) if head.isdigit() else 0
    line(major >= 8, f"Proxmox-Version {release or 'unbekannt'}" + ("" if major >= 8 else " (nötig: 8 oder 9)"))
    if major == 8:
        print("HINWEIS Automatisches Erstellen von Linux-VMs geht erst ab Version 9.0 ganz ohne Administrator.")

    nodes = [n["node"] for n in client.get("/nodes")]
    node = cfg.get("node") or (nodes[0] if len(nodes) == 1 else "")
    if not node:
        line(False, f"Mehrere Nodes gefunden ({', '.join(nodes)}). Bitte einen wählen: set node=NAME")
    elif node not in nodes:
        line(False, f"Node {node} nicht gefunden. Vorhanden: {', '.join(nodes)}")
        node = ""
    else:
        line(True, f"Node {node}")

    actual, vmids = client.get("/access/permissions"), set()
    for pool in (rights.TEST_POOL, rights.FEST_POOL):
        if "Pool.Audit" not in actual.get(f"/pool/{pool}", {}):
            continue  # erscheint unten als fehlendes Recht
        members = client.get(f"/pools/{pool}").get("members") or []
        vmids |= {m["vmid"] for m in members if "vmid" in m}
        if pool == rights.TEST_POOL:
            foreign = [f"{m['vmid']} {m.get('name', '')}".strip() for m in members
                       if "vmid" in m and not str(m.get("name", "")).startswith("ct-")]
            line(not foreign, "Test-Pool enthält nur Testmaschinen" if not foreign else
                 "Im Test-Pool liegen fremde VMs, bitte dort herausnehmen: " + ", ".join(foreign))

    missing, extra = rights.compare(cfg, major, actual, vmids, node or cfg.get("node") or "")
    line(not missing, "Alle nötigen Rechte vorhanden" if not missing else "Es fehlen Rechte:")
    for path, privs in missing:
        print(f"          {path}: {', '.join(privs)}")
    line(not extra, "Keine überflüssigen Rechte" if not extra else "Zu viele Rechte, bitte entfernen:")
    for path, privs in extra:
        print(f"          {path}: {', '.join(privs)}")
        if command := rights.cleanup_command(cfg, path):
            print(f"          Entfernen in der Proxmox-Shell: {command}")

    if node:
        found = {s["storage"]: s for s in client.get(f"/nodes/{node}/storage")}
        for key, wanted, what in (("disk_storage", "images", "Festplatten"), ("image_storage", "iso", "ISOs")):
            s = found.get(cfg[key])
            content = str((s or {}).get("content", "")).split(",")
            good = bool(s) and wanted in content
            free = f", {s['avail'] / 1e9:.0f} GB frei" if good and s.get("avail") else ""
            line(good, f"Speicher {cfg[key]} für {what}{free}" if good else
                 f"Speicher {cfg[key]} fehlt oder erlaubt keine {what}")
            if good and key == "image_storage" and major >= 9 and "import" not in content:
                print(f"HINWEIS {cfg[key]} erlaubt die Inhaltsart „Import“ nicht. Für automatische Linux-VMs in Proxmox "
                      "unter Rechenzentrum > Storage > Bearbeiten > Inhalt aktivieren.")
        bridges = {n["iface"] for n in client.get(f"/nodes/{node}/network?type=any_bridge")}
        good = cfg["bridge"] in bridges
        line(good, f"Netzwerk {cfg['bridge']}" if good else
             f"Netzwerk {cfg['bridge']} fehlt auf {node} oder ist nicht freigegeben")
    print("\nVerbindungstest bestanden." if not errors else f"\nVerbindungstest nicht bestanden: {errors} Punkt(e) offen.")
    return 1 if errors else 0


def script(cfg, kind, copy, vmid=None, ubuntu="24.04"):
    if kind == "info":
        text = rights.INFO_SCRIPT
    elif kind == "template":
        if not vmid:
            raise Fehler("Bitte --vm NUMMER angeben.")
        text = rights.share_template_script(_ready(cfg), vmid)
    elif kind == "image":
        text = rights.image_script(_ready(cfg), core.UBUNTU[ubuntu])
    else:
        text = (rights.create_script if kind == "create" else rights.revoke_script)(_ready(cfg))
    if not copy:
        print(text, end="")
        return 0
    path = config.user_dir() / f"proxmox-{kind}.sh"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    print(f"Datei: {path}")
    for env, cmd in (("WAYLAND_DISPLAY", ["wl-copy"]), ("DISPLAY", ["xclip", "-selection", "clipboard"])):
        if os.environ.get(env) and shutil.which(cmd[0]):
            try:
                done = subprocess.run(cmd, input=text, text=True, timeout=5,
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0
            except subprocess.TimeoutExpired:
                done = False
            if done:
                print("Zwischenablage: ja, direkt in die Proxmox-Shell einfügen")
                return 0
    print("Zwischenablage: nein. Datei im Texteditor öffnen und alles kopieren.")
    return 0


def main(argv=None):
    p = argparse.ArgumentParser(prog="testumgebung", description="Testumgebung für Claude Code einrichten")
    p.add_argument("--project", default=os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd(), help="Projektordner")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("doctor", help="Voraussetzungen prüfen")
    a = sub.add_parser("probe", help="Server und Zertifikat ansehen")
    a.add_argument("host")
    a.add_argument("--fingerprint", help="mit diesem Fingerabdruck vergleichen")
    sub.add_parser("set", help="Angaben im Entwurf speichern").add_argument("pairs", nargs="+", metavar="name=wert")
    sub.add_parser("show", help="aktuelle Einstellungen anzeigen")
    sub.add_parser("discard", help="unterbrochenes Setup verwerfen")
    a = sub.add_parser("script", help="Befehle für die Proxmox-Shell")
    a.add_argument("kind", choices=("info", "create", "revoke", "image", "template"))
    a.add_argument("--copy", action="store_true", help="in Datei und Zwischenablage statt ausgeben")
    a.add_argument("--vm", type=int, help="nur template: Nummer der eigenen Vorlage")
    a.add_argument("--ubuntu", choices=core.UBUNTU, default="24.04", help="nur image")
    sub.add_parser("password", help="Passwort verdeckt eingeben, nur im eigenen Terminal")
    sub.add_parser("check", help="Verbindung und Rechte prüfen")
    a = sub.add_parser("save", help="geprüfte Einstellungen übernehmen")
    a.add_argument("--scope", choices=("user", "project"), required=True)
    sub.add_parser("forget", help="Passwort und Einstellungen dieses Accounts löschen")
    sub.add_parser("mcp", help="Werkzeuge für Claude Code bereitstellen (startet Claude Code selbst)")
    a = sub.add_parser("panel", help="Webpanel im Browser öffnen")
    a.add_argument("--detach", action="store_true", help="im Hintergrund weiterlaufen")
    args = p.parse_args(argv)
    try:
        if args.cmd == "mcp":
            from . import mcp
            return mcp.serve(args.project)
        if args.cmd == "panel":
            from . import panel
            panel.detach(args.project) if args.detach else panel.serve(args.project)
            return 0
        if args.cmd == "doctor":
            return doctor()
        if args.cmd == "probe":
            result = proxmox.probe(*config.parse_host(args.host))
            if args.fingerprint:
                result["passt"] = config.validate("fingerprint", args.fingerprint)["fingerprint"] == result["fingerprint"]
            print(json.dumps(result, indent=2))
            return 0
        if args.cmd == "set":
            pairs = [x.split("=", 1) if "=" in x else (x, "") for x in args.pairs]
            print(json.dumps(config.update_draft(args.project, pairs), indent=2, ensure_ascii=False))
            return 0
        if args.cmd == "discard":
            config.discard(args.project)
            print("Entwurf verworfen.")
            return 0
        cfg, origin = config.load(args.project)
        if args.cmd == "show":
            print(json.dumps({**cfg, "herkunft": origin}, indent=2, ensure_ascii=False))
        elif args.cmd == "script":
            return script(cfg, args.kind, args.copy, args.vm, args.ubuntu)
        elif args.cmd == "password":
            return password(_ready(cfg))
        elif args.cmd == "check":
            return check(_ready(cfg))
        elif args.cmd == "forget":
            secret.forget(_ready(cfg))
            print(f"Passwort und {config.forget(cfg)} Einstellung(en) gelöscht.")
        elif args.cmd == "save":
            if cfg["proxmox"]:
                try:
                    failed = check(_ready(cfg))
                except Fehler as e:
                    raise Fehler(f"{e} Gespeichert wird erst, wenn check besteht.") from None
                if failed:
                    raise Fehler("Nicht gespeichert: check muss zuerst bestehen.")
            print(f"Gespeichert: {config.save(args.project, cfg, args.scope)}")
        return 0
    except Fehler as e:
        print(f"Fehler: {e}", file=sys.stderr)
        return 1
    except (KeyboardInterrupt, EOFError):
        print("\nAbgebrochen.", file=sys.stderr)
        return 1

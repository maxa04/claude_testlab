"""Befehle, die das geführte Setup aufruft."""
import argparse
import getpass
import json
import shutil
import sys

from . import config, proxmox, rights, secret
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
    pw = secret.load(cfg)
    if not pw:
        raise Fehler("Es ist kein Passwort gespeichert. Bitte zuerst den Passwort-Befehl im Terminal ausführen.")
    client = _client(cfg, pw)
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
    node = cfg.get("node") or (nodes[0] if nodes else None)
    line(bool(node), "Node " + (node or "nicht gefunden"))
    if len(nodes) > 1:
        print(f"HINWEIS Mehrere Nodes gefunden ({', '.join(nodes)}), geprüft wird {node}.")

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

    missing, extra = rights.compare(cfg, major, actual, vmids, node or "")
    line(not missing, "Alle nötigen Rechte vorhanden" if not missing else "Es fehlen Rechte:")
    for path, privs in missing:
        print(f"          {path}: {', '.join(privs)}")
    line(not extra, "Keine überflüssigen Rechte" if not extra else "Zu viele Rechte, bitte entfernen:")
    for path, privs in extra:
        print(f"          {path}: {', '.join(privs)}")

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
                      "unter Datacenter > Storage > Bearbeiten > Inhalt aktivieren.")
    print("\nVerbindungstest bestanden." if not errors else f"\nVerbindungstest nicht bestanden: {errors} Punkt(e) offen.")
    return 1 if errors else 0


def main(argv=None):
    p = argparse.ArgumentParser(prog="testumgebung", description="Testumgebung für Claude Code einrichten")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("doctor", help="Voraussetzungen prüfen")
    sub.add_parser("probe", help="Server und Zertifikat ansehen").add_argument("host")
    sub.add_parser("set", help="Angaben im Entwurf speichern").add_argument("pairs", nargs="+", metavar="name=wert")
    sub.add_parser("show", help="aktuelle Einstellungen anzeigen")
    a = sub.add_parser("admin-script", help="Befehle für den Proxmox-Administrator")
    a.add_argument("--revoke", action="store_true", help="Zugriff wieder entziehen")
    sub.add_parser("password", help="Passwort verdeckt eingeben, nur im eigenen Terminal")
    sub.add_parser("forget", help="gespeichertes Passwort löschen")
    sub.add_parser("check", help="Verbindung und Rechte prüfen")
    s = sub.add_parser("save", help="geprüfte Einstellungen übernehmen")
    s.add_argument("--scope", choices=("user", "project"), required=True)
    args = p.parse_args(argv)
    try:
        if args.cmd == "doctor":
            return doctor()
        if args.cmd == "probe":
            print(json.dumps(proxmox.probe(*config.parse_host(args.host)), indent=2))
            return 0
        if args.cmd == "set":
            pairs = [x.split("=", 1) if "=" in x else (x, "") for x in args.pairs]
            print(json.dumps(config.update_draft(pairs), indent=2, ensure_ascii=False))
            return 0
        cfg, origin = config.load()
        if args.cmd == "show":
            print(json.dumps({**cfg, "herkunft": origin}, indent=2, ensure_ascii=False))
        elif args.cmd == "admin-script":
            print((rights.revoke_script if args.revoke else rights.admin_script)(_ready(cfg)), end="")
        elif args.cmd == "password":
            return password(_ready(cfg))
        elif args.cmd == "forget":
            secret.forget(_ready(cfg))
            print("Gespeichertes Passwort gelöscht.")
        elif args.cmd == "check":
            return check(_ready(cfg))
        elif args.cmd == "save":
            if cfg["proxmox"]:
                try:
                    failed = check(_ready(cfg))
                except Fehler as e:
                    raise Fehler(f"{e} Gespeichert wird erst, wenn check besteht.") from None
                if failed:
                    raise Fehler("Nicht gespeichert: check muss zuerst bestehen.")
            print(f"Gespeichert: {config.save(cfg, args.scope)}")
        return 0
    except Fehler as e:
        print(f"Fehler: {e}", file=sys.stderr)
        return 1
    except (KeyboardInterrupt, EOFError):
        print("\nAbgebrochen.", file=sys.stderr)
        return 1

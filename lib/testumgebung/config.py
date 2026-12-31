"""Einstellungen: Eingaben prüfen, Entwurf und gespeicherten Stand verwalten. Nie Passwörter."""
import hashlib
import json
import os
import re
from pathlib import Path
from urllib.parse import urlsplit


class Fehler(Exception):
    """Fehler mit einer Meldung, die der Nutzer direkt lesen kann."""


# Diese Namen landen in Befehlen, die als root laufen. Deshalb nur harmlose Zeichen.
NAME = re.compile(r"[A-Za-z][A-Za-z0-9._-]{0,62}")
USER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,58}@pve")
HOST = re.compile(r"[A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?|[0-9A-Fa-f:]*:[0-9A-Fa-f:.]+")
LIMITS = {"max_vms": (1, 20), "ttl_hours": (1, 24 * 90)}
TYPES = {"proxmox": bool, "node_audit": bool, "isolate": bool, "max_vms": int, "ttl_hours": int}
DEFAULTS = {"proxmox": False, "port": 8006, "user": "claude-test@pve", "node_audit": False,
            "isolate": False, "max_vms": 3, "ttl_hours": 24}
REQUIRED = ("host", "user", "disk_storage", "image_storage", "bridge")


def parse_host(text):
    text = text.strip()
    try:
        url = urlsplit(text if "://" in text else "//" + text)
        host, port = url.hostname or "", url.port or 8006
    except ValueError:
        raise Fehler(f"Ungültige Adresse: {text!r}") from None
    if not HOST.fullmatch(host):
        raise Fehler(f"Ungültige Adresse: {text!r}. Beispiel: 192.168.1.10 oder pve.lan")
    return host, port


def validate(key, value):
    """Prüft einen Wert und gibt die zu speichernden Einträge zurück."""
    if key == "host":
        host, port = parse_host(value)
        return {"host": host, "port": port}
    if key in ("proxmox", "node_audit", "isolate"):
        if value.lower() not in ("ja", "nein"):
            raise Fehler(f"{key}: bitte ja oder nein angeben")
        return {key: value.lower() == "ja"}
    if key == "user":
        if not USER.fullmatch(value):
            raise Fehler("Der Account muss auf @pve enden, z. B. claude-test@pve. root ist nicht erlaubt.")
        return {key: value}
    if key in ("disk_storage", "image_storage", "bridge", "node"):
        if not NAME.fullmatch(value):
            raise Fehler(f"{key}: {value!r} enthält unerlaubte Zeichen")
        return {key: value}
    if key in LIMITS:
        low, high = LIMITS[key]
        if not value.isdigit() or not low <= int(value) <= high:
            raise Fehler(f"{key}: bitte eine Zahl von {low} bis {high} angeben")
        return {key: int(value)}
    if key == "fingerprint":
        if not value:
            return {key: None}  # Zertifikat ist inzwischen allgemein vertrauenswürdig
        digits = value.replace(":", "").upper()
        if not re.fullmatch(r"[0-9A-F]{64}", digits):
            raise Fehler("Der Fingerabdruck muss ein SHA-256-Wert mit 64 Hex-Zeichen sein")
        return {key: ":".join(digits[i:i + 2] for i in range(0, 64, 2))}
    raise Fehler(f"Unbekannte Einstellung: {key}")


def user_dir():
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "testumgebung"


def _project_file(project, kind):
    """Liegt beim Nutzer, nie im Projekt: Ein fremdes Repo darf keine Einstellungen mitbringen."""
    digest = hashlib.sha256(str(Path(project).resolve()).encode()).hexdigest()[:24]
    return user_dir() / kind / f"{digest}.json"


def _draft(project):
    return _project_file(project, "entwuerfe")


def _saved(project):
    return _project_file(project, "projekte")


def _read(path):
    """Gespeichertes wird geprüft wie eine Eingabe, weil es in root-Befehlen landet."""
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return None
    except ValueError:
        raise Fehler(f"{path} ist beschädigt. Bitte prüfen oder löschen.") from None
    try:
        if not isinstance(data, dict):
            raise Fehler("kein gültiger Aufbau")
        port, out = data.pop("port", 8006), {}
        for key, value in data.items():
            if key == "fingerprint" and value is None:
                continue
            if type(value) is not TYPES.get(key, str):
                raise Fehler(f"{key}: falscher Typ")
            out.update(validate(key, ("nein", "ja")[value] if isinstance(value, bool) else str(value)))
        if type(port) is not int or not 0 < port < 65536:
            raise Fehler("port: ungültig")
        return {**out, "port": port}
    except Fehler as e:
        raise Fehler(f"{path} enthält ungültige Angaben ({e}). Bitte prüfen oder löschen.") from None


def _write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.touch(mode=0o600)
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    tmp.replace(path)


def load(project):
    """Laufendes Setup vor Projekt vor Nutzer. Gibt (Einstellungen, Herkunft) zurück."""
    data = _read(_draft(project))
    return ({**DEFAULTS, **data}, "Entwurf") if data is not None else load_saved(project)


def load_saved(project):
    """Wie load, aber ohne ein unterbrochenes Setup."""
    for path, origin in ((_saved(project), "Projekt"), (user_dir() / "config.json", "Nutzer")):
        data = _read(path)
        if data is not None:
            return {**DEFAULTS, **data}, origin
    return dict(DEFAULTS), "leer"


def update_draft(project, pairs):
    cfg, _ = load(project)
    new = {}
    for key, value in pairs:
        new.update(validate(key, value))
    if (new.get("host", cfg.get("host")), new.get("port", cfg["port"])) != (cfg.get("host"), cfg["port"]):
        for key in ("fingerprint", "node"):  # gehören zum alten Server
            cfg.pop(key, None)
    cfg.update(new)
    _write(_draft(project), cfg)
    return cfg


def discard(project):
    _draft(project).unlink(missing_ok=True)


def missing(cfg):
    return [k for k in REQUIRED if not cfg.get(k)]


def save(project, cfg, scope):
    if scope == "project":
        path = _saved(project)
    else:
        path = user_dir() / "config.json"
        _saved(project).unlink(missing_ok=True)  # hätte sonst weiter Vorrang
    _write(path, cfg)
    discard(project)
    return path


def forget(cfg):
    """Entfernt alle Einstellungen, die denselben Account auf demselben Server nutzen."""
    count = 0
    for path in [user_dir() / "config.json", *user_dir().glob("projekte/*.json"), *user_dir().glob("entwuerfe/*.json")]:
        other = {**DEFAULTS, **(_read(path) or {})}
        if all(other.get(k) == cfg.get(k) for k in ("host", "port", "user")):
            path.unlink()
            count += 1
    return count

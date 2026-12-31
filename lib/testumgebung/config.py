"""Einstellungen: Eingaben prüfen, Entwurf und gespeicherten Stand verwalten. Nie Passwörter."""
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
DEFAULTS = {"proxmox": False, "port": 8006, "user": "claude-test@pve", "node_audit": False}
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
    if key in ("proxmox", "node_audit"):
        if value.lower() not in ("ja", "nein"):
            raise Fehler(f"{key}: bitte ja oder nein angeben")
        return {key: value.lower() == "ja"}
    if key == "user":
        if not USER.fullmatch(value):
            raise Fehler("Der Account muss auf @pve enden, z. B. claude-test@pve. root ist nicht erlaubt.")
        return {key: value}
    if key in ("disk_storage", "image_storage", "bridge"):
        if not NAME.fullmatch(value):
            raise Fehler(f"{key}: {value!r} enthält unerlaubte Zeichen")
        return {key: value}
    if key == "fingerprint":
        digits = value.replace(":", "").upper()
        if not re.fullmatch(r"[0-9A-F]{64}", digits):
            raise Fehler("Der Fingerabdruck muss ein SHA-256-Wert mit 64 Hex-Zeichen sein")
        return {key: ":".join(digits[i:i + 2] for i in range(0, 64, 2))}
    raise Fehler(f"Unbekannte Einstellung: {key}")


def user_dir():
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "testumgebung"


def project_dir():
    return Path(os.environ.get("CLAUDE_PROJECT_DIR") or Path.cwd()) / ".testumgebung"


def _read(path):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return None
    except ValueError:
        raise Fehler(f"{path} ist beschädigt. Bitte prüfen oder löschen.") from None


def _write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.touch(mode=0o600)
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    tmp.replace(path)


def load():
    """Laufendes Setup vor Projekt vor Nutzer. Gibt (Einstellungen, Herkunft) zurück."""
    for path, origin in ((user_dir() / "draft.json", "Entwurf"), (project_dir() / "config.json", "Projekt"),
                         (user_dir() / "config.json", "Nutzer")):
        data = _read(path)
        if data is not None:
            return {**DEFAULTS, **data}, origin
    return dict(DEFAULTS), "leer"


def update_draft(pairs):
    cfg, _ = load()
    new = {}
    for key, value in pairs:
        new.update(validate(key, value))
    if (new.get("host", cfg.get("host")), new.get("port", cfg["port"])) != (cfg.get("host"), cfg["port"]):
        cfg.pop("fingerprint", None)  # gehört zum alten Server
    cfg.update(new)
    _write(user_dir() / "draft.json", cfg)
    return cfg


def missing(cfg):
    return [k for k in REQUIRED if not cfg.get(k)]


def save(cfg, scope):
    if scope == "project":
        path = project_dir() / "config.json"
        _write(path, cfg)
        ignore = path.with_name(".gitignore")
        lines = ignore.read_text().splitlines() if ignore.exists() else []
        lines += [x for x in ("config.json", "berichte/") if x not in lines]
        ignore.write_text("\n".join(lines) + "\n")
    else:
        path = user_dir() / "config.json"
        _write(path, cfg)
    (user_dir() / "draft.json").unlink(missing_ok=True)
    return path

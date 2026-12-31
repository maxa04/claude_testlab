"""Passwortspeicher: Schlüsselbund, sonst nur im Arbeitsspeicher-Ordner bis zur Abmeldung."""
import hashlib
import os
import shutil
import subprocess
from pathlib import Path

from .config import Fehler


def _attrs(cfg):
    return ["dienst", "testumgebung", "server", f"{cfg['host']}:{cfg['port']}", "account", cfg["user"]]


def _tool(args, text=None):
    """Gibt (Ausgabe, erreichbar) zurück. Nichts gefunden: ("", True)."""
    if os.environ.get("TESTUMGEBUNG_KEIN_SCHLUESSELBUND") or not shutil.which("secret-tool"):
        return "", False
    try:
        r = subprocess.run(["secret-tool", *args], input=text, capture_output=True, text=True, timeout=60)
    except subprocess.TimeoutExpired:
        return "", False
    # secret-tool meldet „nicht gefunden“ als Fehler ohne Text, echte Störungen mit Text.
    return (r.stdout, True) if r.returncode == 0 else ("", not r.stderr.strip())


def _file(cfg):
    base = os.environ.get("XDG_RUNTIME_DIR")
    if not base or not Path(base).is_dir():
        return None
    name = hashlib.sha256("|".join(_attrs(cfg)).encode()).hexdigest()[:24]
    return Path(base) / "testumgebung" / name


def store(cfg, password):
    """Speichert und gibt den Ort zurück."""
    path = _file(cfg)
    if _tool(["store", "--label", f"Testumgebung {cfg['user']}", *_attrs(cfg)], password)[1]:
        if path:
            path.unlink(missing_ok=True)
        return "Schlüsselbund"
    if not path:
        raise Fehler("Kein Schlüsselbund erreichbar. Installieren: sudo apt install libsecret-tools gnome-keyring")
    path.parent.mkdir(mode=0o700, exist_ok=True)
    path.unlink(missing_ok=True)
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
        f.write(password)
    return "Arbeitsspeicher, nur bis zur Abmeldung"


def load(cfg):
    path = _file(cfg)
    if path and path.exists():
        return path.read_text()
    value, reachable = _tool(["lookup", *_attrs(cfg)])
    if not value:
        why = "" if reachable or not shutil.which("secret-tool") else " (Schlüsselbund nicht erreichbar oder gesperrt)"
        raise Fehler(f"Es ist kein Passwort gespeichert{why}. Bitte den Passwort-Befehl im Terminal ausführen.")
    return value


def forget(cfg):
    path = _file(cfg)
    if path:
        path.unlink(missing_ok=True)
    if shutil.which("secret-tool") and not os.environ.get("TESTUMGEBUNG_KEIN_SCHLUESSELBUND"):
        if not _tool(["clear", *_attrs(cfg)])[1]:
            raise Fehler("Schlüsselbund nicht erreichbar oder gesperrt. Bitte entsperren und erneut versuchen.")


def where(cfg):
    """Sagt, wo das Passwort liegt, ohne es auszugeben."""
    path = _file(cfg)
    if path and path.exists():
        return "Arbeitsspeicher, nur bis zur Abmeldung"
    return "Schlüsselbund" if _tool(["lookup", *_attrs(cfg)])[0] else None

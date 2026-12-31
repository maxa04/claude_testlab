"""Lokales Verzeichnis der eigenen Maschinen. Nur was hier steht, darf das Plugin löschen."""
import contextlib
import fcntl
import json
import re
import threading
import time

from . import config
from .config import Fehler

_HELD = threading.local()


class Registry:
    """Einträge gelten je Proxmox-Server. Schlüssel der Maschinen ist die VM-Nummer als Text."""

    def __init__(self, server):
        self.server = server
        self.path = config.user_dir() / "verzeichnis.json"

    def _load(self):
        try:
            data = json.loads(self.path.read_text())
            if not isinstance(data, dict):
                raise ValueError
        except FileNotFoundError:
            data = {}
        except ValueError:
            raise Fehler(f"{self.path} ist beschädigt. Bitte prüfen oder löschen.") from None
        return data

    def _part(self, data, kind):
        key = self.server if kind == "maschinen" else "alle"
        return data.setdefault(key, {}).setdefault(kind, {})

    @contextlib.contextmanager
    def _change(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path.with_name("verzeichnis.lock"), "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            data = self._load()
            yield data
            config._write(self.path, data)

    def all(self, kind="maschinen"):
        return self._part(self._load(), kind)

    def get(self, key, kind="maschinen"):
        return self.all(kind).get(str(key))

    def put(self, key, entry, kind="maschinen"):
        with self._change() as data:
            self._part(data, kind)[str(key)] = entry
        return entry

    def update(self, key, kind="maschinen", **values):
        with self._change() as data:
            entry = self._part(data, kind).get(str(key))
            if entry is None:
                raise Fehler(f"{key} steht nicht im Verzeichnis.")
            entry.update(values)
            return dict(entry)

    def remove(self, key, kind="maschinen", only=None):
        """only: nur entfernen, wenn der Eintrag noch diese Kennung hat."""
        with self._change() as data:
            part = self._part(data, kind)
            if only and (part.get(str(key)) or {}).get("id") != only:
                return None
            return part.pop(str(key), None)

    def _lock_file(self, key):
        path = self.path.with_name("sperren") / re.sub(r"[^A-Za-z0-9_-]", "_", key)
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    @contextlib.contextmanager
    def hold(self, key, wait=0.0, busy="Hier läuft gerade schon eine andere Aktion. Bitte warten, bis sie fertig ist."):
        """Sperre über Threads und Prozesse hinweg (MCP-Server und Panel). Im selben Thread mehrfach nutzbar.
        Endet ein Prozess, gibt das Betriebssystem sie frei."""
        held = _HELD.__dict__.setdefault("keys", set())
        if key in held:
            yield
            return
        end = time.monotonic() + wait
        with open(self._lock_file(key), "w") as f:
            while True:
                try:
                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() > end:
                        raise Fehler(busy) from None
                    time.sleep(.1)
            held.add(key)
            try:
                yield
            finally:
                held.discard(key)

    def held(self, key):
        """Arbeitet gerade jemand daran?"""
        path = self._lock_file(key)
        if not path.exists():
            return False
        with open(path) as f:
            try:
                fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
                return False
            except BlockingIOError:
                return True

"""Kleiner Proxmox-Zugang. Prüft das Zertifikat, bevor irgendetwas gesendet wird."""
import hashlib
import http.client
import json
import os
import secrets
import socket
import ssl
import threading
import time
from urllib.parse import quote, urlencode

from .config import Fehler

TIMEOUT = 10


def _tls(host, port, verify):
    ctx = ssl.create_default_context()
    if not verify:
        ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
    return ctx.wrap_socket(socket.create_connection((host, port), TIMEOUT), server_hostname=host)


def _fingerprint(sock):
    digest = hashlib.sha256(sock.getpeercert(True)).hexdigest().upper()
    return ":".join(digest[i:i + 2] for i in range(0, 64, 2))


def _unreachable(host, port, err):
    return Fehler(f"{host}:{port} ist nicht erreichbar ({err}). Adresse, Netzwerk und Firewall prüfen.")


def probe(host, port):
    """Liest nur das Zertifikat. trusted=True: Ubuntu vertraut ihm bereits."""
    try:
        with _tls(host, port, False) as s:
            fp = _fingerprint(s)
        try:
            _tls(host, port, True).close()
            trusted = True
        except ssl.SSLError:
            trusted = False
    except OSError as e:
        raise _unreachable(host, port, e) from None
    return {"host": host, "port": port, "trusted": trusted, "fingerprint": fp}


class Client:
    """Darf aus mehreren Threads benutzt werden: jede Anfrage hat ihre eigene Verbindung."""

    def __init__(self, host, port, fingerprint):
        self.host, self.port, self.fingerprint = host, port, fingerprint
        self._ticket = self._csrf = self._user = None
        self._since, self._lock = 0, threading.Lock()
        self.password_source = None  # liefert das Passwort erneut, wenn das Ticket abgelaufen ist

    def open_tls(self):
        """Geprüfte TLS-Verbindung, auch für die Konsole."""
        sock = None
        try:
            sock = _tls(self.host, self.port, not self.fingerprint)
            if self.fingerprint and _fingerprint(sock) != self.fingerprint:
                sock.close()
                raise Fehler("Das Zertifikat des Servers passt nicht zum bestätigten Fingerabdruck. "
                             "Es wurde nichts gesendet. Neu erstellt? Dann den Fingerabdruck neu prüfen.")
            return sock
        except ssl.SSLCertVerificationError:
            raise Fehler("Diesem Zertifikat wird nicht vertraut. Es wurde nichts gesendet. "
                         "Bitte zuerst den Fingerabdruck bestätigen.") from None
        except OSError as e:
            raise _unreachable(self.host, self.port, e) from None

    def auth_headers(self):
        """Cookie und CSRF-Schutz. Nie ausgeben oder protokollieren."""
        return {"Cookie": "PVEAuthCookie=" + quote(self._ticket, safe=""),
                "CSRFPreventionToken": self._csrf or ""} if self._ticket else {}

    def _request(self, method, path, body=None, headers=None, timeout=TIMEOUT, auth=True):
        conn = http.client.HTTPConnection(self.host, self.port, timeout=timeout)
        try:
            conn.sock = self.open_tls()
            conn.sock.settimeout(timeout)
            if headers is None:
                headers = {"Content-Type": "application/x-www-form-urlencoded"} if body else {}
            conn.request(method, "/api2/json" + path, body, {**headers, **(self.auth_headers() if auth else {})})
            res = conn.getresponse()
            return res.status, res.read(), res.reason
        except (BrokenPipeError, ConnectionResetError):
            raise Fehler(f"{self.host} hat die Übertragung abgebrochen. Bei großen Dateien ist oft /var/tmp auf dem "
                         "Proxmox-Server voll. Näheres zeigt dort: journalctl -u pveproxy") from None
        except (OSError, http.client.HTTPException) as e:
            raise _unreachable(self.host, self.port, e) from None
        finally:
            conn.close()

    @staticmethod
    def _data(raw):
        try:
            return json.loads(raw)["data"]
        except (ValueError, KeyError, TypeError):
            raise Fehler("Unerwartete Antwort. Läuft unter dieser Adresse wirklich Proxmox?") from None

    def login(self, user, password):
        status, raw, _ = self._request("POST", "/access/ticket",
                                       urlencode({"username": user, "password": password}), auth=False)
        if status == 401:
            raise Fehler("Anmeldung abgelehnt: Passwort falsch, oder der Account existiert noch nicht.")
        if status != 200:
            raise Fehler(f"Anmeldung fehlgeschlagen (HTTP {status}).")
        data = self._data(raw) or {}
        if data.get("NeedTFA"):
            raise Fehler("Für den Account ist Zwei-Faktor aktiv. Das wird noch nicht unterstützt; "
                         "bitte für diesen Test-Account abschalten.")
        if not data.get("ticket"):
            raise Fehler("Proxmox hat kein Anmeldeticket geliefert.")
        self._ticket, self._csrf, self._user = data["ticket"], data.get("CSRFPreventionToken"), user
        self._since = time.time()

    def _renew(self):
        """Tickets gelten 2 Stunden. Ein gültiges Ticket ersetzt dabei das Passwort.
        Uhrzeit statt monotonic, weil sie auch weiterläuft, wenn der Rechner schläft."""
        with self._lock:
            age = time.time() - self._since
            if self._ticket and age > 3600:
                expired = age > 7000 and self.password_source
                self.login(self._user, self.password_source() if expired else self._ticket)

    def call(self, method, path, params=None, timeout=30):
        self._renew()
        params = {k: int(v) if isinstance(v, bool) else v for k, v in (params or {}).items() if v is not None}
        body = None
        if params and method in ("GET", "DELETE"):
            path += "?" + urlencode(params)
        elif method != "GET":
            body = urlencode(params)
        status, raw, reason = self._request(method, path, body, timeout=timeout)
        if status != 200:
            detail = reason or ""
            try:
                detail += "".join(f"; {k}: {str(v).strip()}" for k, v in (json.loads(raw).get("errors") or {}).items())
            except (ValueError, AttributeError):
                pass
            err = Fehler(f"Proxmox verweigert {path.split('?')[0]} (HTTP {status}). {detail}".strip())
            err.status = status
            raise err
        return self._data(raw)

    def get(self, path, **params):
        return self.call("GET", path, params)

    def post(self, path, **params):
        return self.call("POST", path, params)

    def put(self, path, **params):
        return self._unlocked(lambda: self.call("PUT", path, params))

    def delete(self, path, **params):
        return self.call("DELETE", path, params)

    @staticmethod
    def _unlocked(func, tries=5):
        """Hält Proxmox eine VM noch kurz gesperrt, wurde nichts getan. Dann noch einmal versuchen."""
        for attempt in range(tries):
            try:
                return func()
            except Fehler as e:
                if "can't lock file" not in str(e) or attempt == tries - 1:
                    raise
                time.sleep(5)

    def do(self, method, path, params=None, timeout=900):
        """Startet einen Auftrag und wartet, bis er fertig ist."""
        self._unlocked(lambda: self.wait(self.call(method, path, params), timeout))

    def wait(self, upid, timeout=900, progress=None):
        """Wartet auf eine Proxmox-Aufgabe. Antworten ohne Aufgabe gelten als fertig."""
        if not isinstance(upid, str) or not upid.startswith("UPID:"):
            return
        base = f"/nodes/{upid.split(':')[1]}/tasks/{quote(upid, safe='')}"
        end, pause, misses = time.monotonic() + timeout, .3, 0
        while True:
            try:
                state, misses = self.get(base + "/status"), 0
            except Fehler as e:  # kurze Aussetzer im Netz überstehen
                misses += 1
                if getattr(e, "status", 0) or misses > 10:
                    raise
                time.sleep(3)
                continue
            if state.get("status") == "stopped":
                break
            if time.monotonic() > end:
                raise Fehler(f"Proxmox ist nach {timeout} Sekunden noch nicht fertig ({state.get('type')}).")
            if progress:
                progress(state.get("type") or "")
            time.sleep(pause)
            pause = min(pause * 1.5, 3)
        result = str(state.get("exitstatus", ""))
        if result != "OK" and not result.startswith("WARNINGS"):
            lines = [str(x.get("t", "")) for x in self.get(base + "/log", limit=500)][-6:]
            err = Fehler(f"Proxmox meldet einen Fehler: {result}\n" + "\n".join(lines))
            err.task = True
            raise err

    def upload(self, node, storage, content, path, filename, sha256=None, progress=None):
        """Lädt eine Datei hoch, ohne sie ganz in den Speicher zu lesen."""
        self._renew()
        mark, size = "testumgebung" + secrets.token_hex(12), os.path.getsize(path)
        # Die Reihenfolge ist wichtig: Proxmox liest die Felder nur genau so.
        fields = {"content": content, **({"checksum-algorithm": "sha256", "checksum": sha256} if sha256 else {})}
        head = "".join(f'--{mark}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'
                       for k, v in fields.items())
        head = (head + f'--{mark}\r\nContent-Disposition: form-data; name="filename"; filename="{filename}"\r\n'
                "Content-Type: application/octet-stream\r\n\r\n").encode()
        tail = f"\r\n--{mark}--\r\n".encode()

        def body():
            yield head
            done = 0
            with open(path, "rb") as f:
                while chunk := f.read(1 << 20):
                    yield chunk
                    done += len(chunk)
                    if progress:
                        progress(f"Hochladen {done * 100 // max(size, 1)} %")
            yield tail

        status, raw, reason = self._request(
            "POST", f"/nodes/{node}/storage/{storage}/upload", body(),
            {"Content-Type": f"multipart/form-data; boundary={mark}", "Content-Length": str(len(head) + size + len(tail))},
            timeout=600)
        if status != 200:
            raise Fehler(f"Hochladen auf {storage} fehlgeschlagen (HTTP {status}). {reason}")
        self.wait(self._data(raw))
        return f"{storage}:{content}/{filename}"

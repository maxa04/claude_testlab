"""Kleiner Proxmox-Zugang. Prüft das Zertifikat, bevor irgendetwas gesendet wird."""
import hashlib
import http.client
import json
import socket
import ssl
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
    def __init__(self, host, port, fingerprint):
        self.host, self.port, self.fingerprint, self._ticket = host, port, fingerprint, None

    def _request(self, method, path, body=None):
        conn = http.client.HTTPConnection(self.host, self.port, timeout=TIMEOUT)
        try:
            conn.sock = _tls(self.host, self.port, not self.fingerprint)
            if self.fingerprint and _fingerprint(conn.sock) != self.fingerprint:
                raise Fehler("Das Zertifikat des Servers passt nicht zum bestätigten Fingerabdruck. "
                             "Es wurde nichts gesendet. Neu erstellt? Dann den Fingerabdruck neu prüfen.")
            headers = {"Content-Type": "application/x-www-form-urlencoded"} if body else {}
            if self._ticket:
                headers["Cookie"] = "PVEAuthCookie=" + quote(self._ticket, safe="")
            conn.request(method, "/api2/json" + path, body, headers)
            res = conn.getresponse()
            return res.status, res.read()
        except ssl.SSLCertVerificationError:
            raise Fehler("Diesem Zertifikat wird nicht vertraut. Es wurde nichts gesendet. "
                         "Bitte zuerst den Fingerabdruck bestätigen.") from None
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
        status, raw = self._request("POST", "/access/ticket", urlencode({"username": user, "password": password}))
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
        self._ticket = data["ticket"]

    def get(self, path):
        status, raw = self._request("GET", path)
        if status != 200:
            raise Fehler(f"Proxmox verweigert {path} (HTTP {status}).")
        return self._data(raw)

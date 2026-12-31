"""Bildschirm einer VM über die Proxmox-Konsole bedienen (WebSocket + RFB 3.8). Ohne root."""
import base64
import hashlib
import os
import select
import ssl
import struct
import threading
import time
import unicodedata
import zlib
from urllib.parse import quote

from .config import Fehler

TIMEOUT = 15
KEY_PAUSE = .012  # QEMU verteilt Tasten selbst im 10-ms-Takt und verwirft, was sich zu weit staut
ENC_RAW, ENC_SIZE, ENC_EXTKEY = 0, -223, -258
BUTTONS = {"left": 1, "middle": 2, "right": 4}


class _Lost(Exception):
    """Verbindung weg. Bleibt intern, nach außen gibt es Fehler."""


# --- DES, nur für die VNC-Anmeldung ----------------------------------------

def _bits(table):
    return [int(x) for x in table.split()]


_IP = [x + 8 * i for x in (58, 60, 62, 64, 57, 59, 61, 63) for i in range(0, -8, -1)]
_FP = [_IP.index(i) + 1 for i in range(1, 65)]
_E = [(4 * row + i - 1) % 32 + 1 for row in range(8) for i in range(6)]
_P = _bits("16 7 20 21 29 12 28 17 1 15 23 26 5 18 31 10 2 8 24 14 32 27 3 9 19 13 30 6 22 11 4 25")
_PC1 = _bits("57 49 41 33 25 17 9 1 58 50 42 34 26 18 10 2 59 51 43 35 27 19 11 3 60 52 44 36 "
             "63 55 47 39 31 23 15 7 62 54 46 38 30 22 14 6 61 53 45 37 29 21 13 5 28 20 12 4")
_PC2 = _bits("14 17 11 24 1 5 3 28 15 6 21 10 23 19 12 4 26 8 16 7 27 20 13 2 "
             "41 52 31 37 47 55 30 40 51 45 33 48 44 49 39 56 34 53 46 42 50 36 29 32")
# je 4 Zeilen mit 16 Werten, ein Hex-Zeichen pro Wert
_SBOX = (
    "e4d12fb83a6c5907" "0f74e2d1a6cb9538" "41e8d62bfc973a50" "fc8249175b3ea06d",
    "f18e6b34972dc05a" "3d47f28ec01a69b5" "0e7ba4d158c6932f" "d8a13f42b67c05e9",
    "a09e63f51dc7b428" "d709346a285ecbf1" "d6498f30b12c5ae7" "1ad069874fe3b52c",
    "7de3069a1285bc4f" "d8b56f03472c1ae9" "a690cb7df13e5284" "3f06a1d8945bc72e",
    "2c417ab6853fd0e9" "eb2c47d150fa3986" "421bad78f9c5630e" "b8c71e2d6f09a453",
    "c1af92680d34e75b" "af427c9561de0b38" "9ef528c3704a1db6" "432c95fabe17608d",
    "4b2ef08d3c975a61" "d0b7491ae35c2f86" "14bdc37eaf680592" "6bd814a7950fe23c",
    "d2846fb1a93e50c7" "1fd8a374c56b0e92" "7b419ce206adf358" "21e74a8dfc90356b",
)


def _permute(value, width, table):
    out = 0
    for bit in table:
        out = out << 1 | (value >> (width - bit)) & 1
    return out


def des_encrypt(key, data):
    """DES im ECB-Modus, key 8 Bytes, data ein Vielfaches von 8."""
    k = _permute(int.from_bytes(key, "big"), 64, _PC1)
    c, d, subkeys = k >> 28, k & 0xFFFFFFF, []
    for shift in (1, 1, 2, 2, 2, 2, 2, 2, 1, 2, 2, 2, 2, 2, 2, 1):
        c, d = ((v << shift | v >> (28 - shift)) & 0xFFFFFFF for v in (c, d))
        subkeys.append(_permute(c << 28 | d, 56, _PC2))
    out = b""
    for pos in range(0, len(data), 8):
        block = _permute(int.from_bytes(data[pos:pos + 8], "big"), 64, _IP)
        left, right = block >> 32, block & 0xFFFFFFFF
        for sub in subkeys:
            x, f = _permute(right, 32, _E) ^ sub, 0
            for i, box in enumerate(_SBOX):
                six = x >> (42 - 6 * i) & 63
                f = f << 4 | int(box[(six >> 5 << 1 | six & 1) * 16 + (six >> 1 & 15)], 16)
            left, right = right, left ^ _permute(f, 32, _P)
        out += _permute(right << 32 | left, 64, _FP).to_bytes(8, "big")
    return out


def vnc_response(password, challenge):
    """VNC nimmt die ersten 8 Zeichen als Schlüssel und spiegelt die Bits jedes Bytes."""
    raw = password.encode("utf-8")[:8].ljust(8, b"\0")
    return des_encrypt(bytes(int(f"{b:08b}"[::-1], 2) for b in raw), challenge)


# --- Verbindung -------------------------------------------------------------

def _xor(data, mask):
    n = len(data)
    pad = (mask * (n // 4 + 1))[:n]
    return (int.from_bytes(data, "little") ^ int.from_bytes(pad, "little")).to_bytes(n, "little")


class _Stream:
    """Byte-Strom über einen Socket. data enthält die noch nicht gelesenen Nutzdaten."""

    def __init__(self, sock):
        self.sock, self.data = sock, bytearray()
        sock.settimeout(TIMEOUT)

    def feed(self, chunk):
        self.data += chunk

    def send(self, data):
        try:
            self.sock.sendall(data)
        except OSError:
            raise _Lost from None

    def _recv(self):
        try:
            chunk = self.sock.recv(1 << 20)
        except (BlockingIOError, ssl.SSLWantReadError):
            raise
        except OSError:
            raise _Lost from None
        if not chunk:
            raise _Lost
        self.feed(chunk)

    def read(self, n):
        while len(self.data) < n:
            self._recv()
        out = self.data[:n]
        del self.data[:n]
        return out

    def unpack(self, fmt):
        return struct.unpack(fmt, self.read(struct.calcsize(fmt)))

    def poll(self, timeout):
        """True, sobald Nutzdaten da sind; wartet höchstens timeout Sekunden, ohne den Strom zu stören."""
        end = time.monotonic() + timeout
        while not self.data:
            try:
                self.sock.settimeout(0)
                try:
                    self._recv()
                finally:
                    self.sock.settimeout(TIMEOUT)
            except (BlockingIOError, ssl.SSLWantReadError):
                left = end - time.monotonic()
                if left <= 0:
                    return False
                select.select([self.sock], [], [], left)
        return True

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


class _WebSocket(_Stream):
    """RFC 6455 als Client. Fragmentierung ist egal, weil RFB ohnehin ein Byte-Strom ist."""

    def __init__(self, sock, host, path, headers):
        super().__init__(sock)
        self.raw, self.open = bytearray(), False
        key = base64.b64encode(os.urandom(16)).decode()
        lines = [f"GET {path} HTTP/1.1", f"Host: {host}", "Upgrade: websocket", "Connection: Upgrade",
                 f"Sec-WebSocket-Key: {key}", "Sec-WebSocket-Version: 13", "Sec-WebSocket-Protocol: binary",
                 *(f"{k}: {v}" for k, v in headers.items() if v)]
        super().send(("\r\n".join(lines) + "\r\n\r\n").encode())
        while (end := self.data.find(b"\r\n\r\n")) < 0:
            if len(self.data) > 65536:
                raise _Lost
            self._recv()
        head = self.data[:end].decode("latin-1").split("\r\n")
        rest = self.data[end + 4:]
        del self.data[:]
        status = (head[0].split() + ["", ""])[1]
        if status != "101":
            raise Fehler(f"Proxmox lehnt die Konsole ab (HTTP {status[:3]}). Läuft die VM, und darf der "
                         "Account ihre Konsole benutzen?")
        got = {k.strip().lower(): v.strip() for k, _, v in (line.partition(":") for line in head[1:])}
        accept = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest())
        if got.get("sec-websocket-accept") != accept.decode():
            raise Fehler("Die Antwort auf die WebSocket-Anfrage ist ungültig.")
        self.open = True
        self.feed(rest)

    def feed(self, chunk):
        if not self.open:  # noch HTTP
            self.data += chunk
            return
        raw = self.raw
        raw += chunk
        while len(raw) >= 2:
            op, size, start = raw[0] & 15, raw[1] & 127, 2
            if size > 125:
                start = 4 if size == 126 else 10
                if len(raw) < start:
                    return
                size = int.from_bytes(raw[2:start], "big")
            masked = raw[1] & 128
            start += 4 if masked else 0
            if size > 1 << 27:
                raise _Lost
            if len(raw) < start + size:
                return
            payload = raw[start:start + size]
            if masked:
                payload = _xor(payload, bytes(raw[start - 4:start]))
            del raw[:start + size]
            if op < 3:
                self.data += payload
            elif op == 8:
                raise _Lost
            elif op == 9:
                self._frame(10, bytes(payload))

    def _frame(self, op, data):
        n, mask = len(data), os.urandom(4)
        if n < 126:
            head = bytes((0x80 | op, 0x80 | n))
        elif n < 65536:
            head = bytes((0x80 | op, 0xFE)) + n.to_bytes(2, "big")
        else:
            head = bytes((0x80 | op, 0xFF)) + n.to_bytes(8, "big")
        super().send(head + mask + _xor(data, mask))

    def send(self, data):
        self._frame(2, data)

    def close(self):
        try:
            self._frame(8, b"\x03\xe8")
        except _Lost:
            pass
        super().close()


# --- Tastatur ---------------------------------------------------------------

def _row(first, plain, shifted):
    return {first + i: (p, s) for i, (p, s) in enumerate(zip(plain, shifted))}


# Scancode -> (ohne Umschalt, mit Umschalt)
_LAYOUTS = {
    "us": {0x29: ("`", "~"), 0x2B: ("\\", "|"),
           **_row(0x02, "1234567890-=", "!@#$%^&*()_+"), **_row(0x10, "qwertyuiop[]", "QWERTYUIOP{}"),
           **_row(0x1E, "asdfghjkl;'", 'ASDFGHJKL:"'), **_row(0x2C, "zxcvbnm,./", "ZXCVBNM<>?")},
    "de": {0x29: ("^", "°"), 0x2B: ("#", "'"), 0x56: ("<", ">"),
           **_row(0x02, "1234567890ß´", '!"§$%&/()=?`'), **_row(0x10, "qwertzuiopü+", "QWERTZUIOPÜ*"),
           **_row(0x1E, "asdfghjklöä", "ASDFGHJKLÖÄ"), **_row(0x2C, "yxcvbnm,.-", "YXCVBNM;:_")},
}
_ALTGR = {"de": {"²": 0x03, "³": 0x04, "{": 0x08, "[": 0x09, "]": 0x0A, "}": 0x0B, "\\": 0x0C,
                 "@": 0x10, "€": 0x12, "~": 0x1B, "µ": 0x32, "|": 0x56}, "us": {}}
_DEAD = {"de": "^´`", "us": ""}
_ACCENTS = {"\u0301": "´", "\u0300": "`", "\u0302": "^"}
SPACE, ENTER, TAB, SHIFT, ALTGR = 0x39, 0x1C, 0x0F, 0x2A, 0xB8


def _charmap(layout):
    """Zeichen -> Liste von Anschlägen (scancode, keysym, umschalt, altgr)."""
    chars = {}
    for code, pair in _LAYOUTS[layout].items():
        for shift, c in enumerate(pair):
            chars[c] = (code, _keysym(c), bool(shift), False)
    for c, code in _ALTGR[layout].items():
        chars[c] = (code, _keysym(c), False, True)
    space = (SPACE, 0x20, False, False)
    out = {c: [s, space] if c in _DEAD[layout] else [s] for c, s in chars.items()}
    out.update({" ": [space], "\n": [(ENTER, 0xFF0D, False, False)], "\t": [(TAB, 0xFF09, False, False)]})
    if _DEAD[layout]:
        for base in "aeiouAEIOU":
            for mark, dead in _ACCENTS.items():
                out[unicodedata.normalize("NFC", base + mark)] = [chars[dead], chars[base]]
    return out


def _keysym(c):
    return ord(c) if ord(c) < 256 else 0x20AC if c == "€" else 0x01000000 | ord(c)


# Namen für key(): Namen -> (scancode, keysym)
_NAMED = {
    "ctrl strg control": (0x1D, 0xFFE3), "rctrl rstrg": (0x9D, 0xFFE4), "shift umschalt": (SHIFT, 0xFFE1),
    "rshift": (0x36, 0xFFE2), "alt": (0x38, 0xFFE9), "altgr": (ALTGR, 0xFE03),
    "super win windows meta cmd": (0xDB, 0xFFEB), "menu menü kontextmenü": (0xDD, 0xFF67),
    "enter return eingabe": (ENTER, 0xFF0D), "esc escape": (0x01, 0xFF1B), "tab tabulator": (TAB, 0xFF09),
    "backspace rücktaste rücklöschen": (0x0E, 0xFF08), "space leertaste leer": (SPACE, 0x20),
    "delete del entf entfernen": (0xD3, 0xFFFF), "insert ins einfg einfügen": (0xD2, 0xFF63),
    "home pos1": (0xC7, 0xFF50), "end ende": (0xCF, 0xFF57), "pageup pgup bildauf": (0xC9, 0xFF55),
    "pagedown pgdn bildab": (0xD1, 0xFF56), "up hoch oben": (0xC8, 0xFF52), "down runter unten": (0xD0, 0xFF54),
    "left links": (0xCB, 0xFF51), "right rechts": (0xCD, 0xFF53), "capslock feststelltaste": (0x3A, 0xFFE5),
    "numlock": (0x45, 0xFF7F), "scrolllock rollen": (0x46, 0xFF14), "print druck": (0xB7, 0xFF61),
    "pause": (0xC6, 0xFF13),
    **{f"f{i + 1}": (code, 0xFFBE + i) for i, code in enumerate((*range(0x3B, 0x45), 0x57, 0x58))},
}
_KEYS = {name: stroke for names, stroke in _NAMED.items() for name in names.split()}
_ALIASES = {"plus": "+", "minus": "-"}


# --- Bild -------------------------------------------------------------------

def _png(bgrx, width, height):
    rgb = bytearray(width * height * 3)
    rgb[0::3], rgb[1::3], rgb[2::3] = bgrx[2::4], bgrx[1::4], bgrx[0::4]
    view, row = memoryview(rgb), width * 3
    raw = b"".join(x for y in range(height) for x in (b"\0", view[y * row:(y + 1) * row]))

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 1)) + chunk(b"IEND", b""))


def _changed(a, b):
    """Anzahl der Pixel, deren Farbe sich zwischen zwei BGRX-Puffern unterscheidet."""
    if a == b:
        return 0
    x = (int.from_bytes(a, "little") ^ int.from_bytes(b, "little")).to_bytes(len(a), "little")
    merged = 0
    for channel in range(3):
        merged |= int.from_bytes(x[channel::4], "little")
    return len(a) // 4 - merged.to_bytes(len(a) // 4, "little").count(0)


class Console:
    def __init__(self, client, node, vmid, layout="de"):
        self._init(layout)
        self._client, self._node, self._vmid = client, node, int(vmid)
        self._start()

    @classmethod
    def from_socket(cls, sock, password, layout="de"):
        """Nacktes RFB ohne WebSocket, zum Testen gegen ein lokales qemu -vnc."""
        self = cls.__new__(cls)
        self._init(layout)
        self._stream, self._password = _Stream(sock), password
        self._start()
        return self

    def _init(self, layout):
        if layout not in _LAYOUTS:
            raise Fehler(f"Unbekanntes Tastaturlayout: {layout}. Möglich: de, us")
        self._chars, self._layout = _charmap(layout), layout
        self._client = self._stream = self._seen = None
        self._password, self._closed, self._sent = "", False, False
        self._lock = threading.RLock()
        self.width = self.height = 0

    def _start(self):
        try:
            self._connect()
        except _Lost:
            self._drop()
            raise Fehler("Die Konsole hat die Verbindung beim Aufbau beendet. Läuft die VM?") from None
        except BaseException:
            self._drop()
            raise

    # --- Protokoll ---

    def _connect(self):
        if self._client:
            base = f"/nodes/{self._node}/qemu/{self._vmid}"
            data = self._client.post(base + "/vncproxy", websocket=1)
            self._password = data["ticket"]
            path = (f"/api2/json{base}/vncwebsocket?port={quote(str(data['port']), safe='')}"
                    f"&vncticket={quote(self._password, safe='')}")
            sock = self._client.open_tls()
            try:
                self._stream = _WebSocket(sock, f"{self._client.host}:{self._client.port}", path,
                                          self._client.auth_headers())
            except BaseException:
                sock.close()
                raise
        self._handshake()

    def _handshake(self):
        s = self._stream
        version = bytes(s.read(12))
        if not version.startswith(b"RFB "):
            raise Fehler("Die Gegenstelle spricht kein VNC (RFB).")
        if version < b"RFB 003.008":
            raise Fehler("Der VNC-Server ist zu alt (RFB 3.8 nötig).")
        s.send(b"RFB 003.008\n")
        types = s.read(s.unpack(">B")[0])
        if 2 in types:
            s.send(b"\x02")
            s.send(vnc_response(self._password, bytes(s.read(16))))
        elif 1 in types:
            s.send(b"\x01")
        else:
            raise Fehler("Der VNC-Server bietet keine unterstützte Anmeldung an.")
        if s.unpack(">I")[0]:
            raise Fehler("Die Konsole hat die Anmeldung abgelehnt.")
        s.send(b"\x01")  # Bildschirm mit anderen teilen
        width, height, name = s.unpack(">HH16xI")
        s.read(name)
        self._resize(width, height)
        # 32 Bit, Little Endian, im Speicher also B G R X
        s.send(struct.pack(">B3xBBBBHHHBBB3x", 0, 32, 24, 0, 1, 255, 255, 255, 16, 8, 0))
        s.send(struct.pack(">BxH3i", 2, 3, ENC_RAW, ENC_SIZE, ENC_EXTKEY))
        self._extkey, self._pending = False, False
        self._full()
        if self._seen is None:
            self._see()

    def _resize(self, width, height):
        if not 0 < width <= 8192 or not 0 < height <= 8192:
            raise _Lost
        self.width, self.height = width, height
        self._fb = bytearray(width * height * 4)
        self._covered = bytearray(width * height)

    def _request(self, incremental):
        self._stream.send(struct.pack(">BBHHHH", 3, incremental, 0, 0, self.width, self.height))
        self._pending = True

    def _message(self):
        """Verarbeitet eine Nachricht des Servers."""
        s = self._stream
        kind = s.read(1)[0]
        if kind == 0:
            for _ in range(s.unpack(">xH")[0]):
                self._rect()
            self._pending = False
        elif kind == 1:  # Farbtabelle
            s.read(s.unpack(">x2xH")[0] * 6)
        elif kind == 3:  # Zwischenablage
            s.read(s.unpack(">3xI")[0])
        elif kind != 2:  # 2 = Signalton
            raise _Lost

    def _rect(self):
        s = self._stream
        x, y, w, h, encoding = s.unpack(">HHHHi")
        if encoding == ENC_EXTKEY:
            self._extkey = True
        elif encoding == ENC_SIZE:
            self._resize(w, h)
        elif encoding == ENC_RAW and x + w <= self.width and y + h <= self.height:
            data = memoryview(s.read(w * h * 4))
            width, fb, mark = self.width, self._fb, b"\1" * w
            for row in range(h):
                start = (y + row) * width + x
                fb[start * 4:(start + w) * 4] = data[row * w * 4:(row + 1) * w * 4]
                self._covered[start:start + w] = mark
        else:
            raise _Lost

    def _drain(self):
        """Holt ab, was schon angekommen ist, und bemerkt dabei eine tote Verbindung."""
        end = time.monotonic() + 2
        while self._stream.poll(0) and time.monotonic() < end:
            self._message()

    def _full(self):
        """Ein vollständiges, frisches Bild."""
        end, size = time.monotonic() + TIMEOUT, None
        while True:
            if size != (self.width, self.height):
                size = (self.width, self.height)
                self._covered[:] = bytes(len(self._covered))
                self._request(0)
            self._message()
            if size == (self.width, self.height) and 0 not in self._covered:
                return
            if time.monotonic() > end:
                raise _Lost

    def _update(self, wait):
        """Fragt nach Änderungen und wartet höchstens wait Sekunden darauf."""
        if not self._pending:
            self._request(1)
        if self._stream.poll(max(wait, 0)):
            self._message()

    def _drop(self):
        if self._stream:
            self._stream.close()
            self._stream = None

    def _run(self, action, repeatable=True):
        """Sperre, Prüfung und höchstens ein neuer Verbindungsaufbau."""
        with self._lock:
            if self._closed:
                raise Fehler("Die Konsole ist geschlossen.")
            self._sent = False
            for attempt in (0, 1):
                try:
                    if self._stream:
                        self._drain()
                    elif self._client:
                        self._connect()
                    else:
                        raise Fehler("Die Verbindung zur Konsole ist beendet.")
                    return action()
                except _Lost:
                    self._drop()
                    if self._sent and not repeatable:
                        raise Fehler("Die Konsole wurde während der Eingabe getrennt. Sie kam vielleicht nur "
                                     "teilweise an; bitte den Bildschirm prüfen.") from None
                    if attempt or not self._client:
                        raise Fehler("Die Verbindung zur Konsole ist abgebrochen. Läuft die VM noch?") from None
                except Fehler:
                    raise  # Eingabefehler: die Verbindung ist in Ordnung
                except BaseException:
                    if self._client:
                        self._drop()  # der Datenstrom ist vielleicht mitten in einer Nachricht
                    raise

    # --- Bild ---

    def _see(self):
        """Merkt sich, was der Aufrufer zuletzt gesehen hat (Vergleich für wait_change)."""
        self._seen = (self.width, self.height, bytes(self._fb))

    def screenshot(self):
        def action():
            self._full()
            self._see()
            return _png(self._fb, self.width, self.height), self.width, self.height
        return self._run(action)

    def wait_still(self, timeout=30, quiet=1.5):
        def action():
            self._full()
            ref, size = bytes(self._fb), (self.width, self.height)
            since = time.monotonic()
            while True:
                now = time.monotonic()
                if now - since >= quiet:
                    self._full()  # QEMU meldet Änderungen nach Ruhe verspätet: ganz nachsehen
                elif now >= end:
                    break
                else:
                    self._update(min(since + quiet - now, end - now, .5))
                if size != (self.width, self.height) or _changed(ref, self._fb) > self._noise(*size):
                    ref, size, since = bytes(self._fb), (self.width, self.height), time.monotonic()
                elif now - since >= quiet:
                    self._see()
                    return True
            self._see()
            return False
        end = time.monotonic() + timeout
        return self._run(action)

    def wait_change(self, timeout=30, region=None):
        """Ändert sich das Bild gegenüber dem zuletzt gesehenen (screenshot oder wait_*)?"""
        def action():
            if region:
                x, y, w, h = region
                if w < 1 or h < 1:
                    raise Fehler("Der Bereich braucht Breite und Höhe.")
                self._check(x, y)
                self._check(x + w - 1, y + h - 1)
            width, height, old = self._seen
            self._full()
            while True:
                if (width, height) != (self.width, self.height):
                    changed = True
                elif region:
                    changed = _changed(self._crop(old, region), self._crop(self._fb, region)) > w * h // 1000
                else:
                    changed = _changed(old, self._fb) > self._noise(width, height)
                left = end - time.monotonic()
                if changed or left <= 0:
                    self._see()
                    return changed
                self._update(min(left, .5))
        end = time.monotonic() + timeout
        return self._run(action)

    @staticmethod
    def _noise(width, height):
        """So viele geänderte Pixel gelten als Ruhe, z. B. ein blinkender Cursor."""
        return max(width * height // 1000, 150)

    def _crop(self, buf, region):
        x, y, w, h = region
        return b"".join(buf[(r * self.width + x) * 4:(r * self.width + x + w) * 4] for r in range(y, y + h))

    # --- Maus ---

    def _check(self, x, y):
        if not (0 <= x < self.width and 0 <= y < self.height):
            raise Fehler(f"Punkt {x},{y} liegt außerhalb des Bildschirms ({self.width}x{self.height}).")

    def _pointer(self, x, y, mask=0, pause=.02):
        self._stream.send(struct.pack(">BBHH", 5, mask, int(x), int(y)))
        self._sent = True
        time.sleep(pause)

    def move(self, x, y):
        def action():
            self._check(x, y)
            self._pointer(x, y)
        self._run(action)

    def click(self, x, y, button="left", double=False):
        if button not in BUTTONS:
            raise Fehler(f"Unbekannte Maustaste: {button}. Möglich: {', '.join(BUTTONS)}")

        def action():
            self._check(x, y)
            self._pointer(x, y)
            for _ in range(2 if double else 1):
                self._pointer(x, y, BUTTONS[button], .04)
                self._pointer(x, y, 0, .06)
        self._run(action, repeatable=False)

    def drag(self, x1, y1, x2, y2):
        def action():
            self._check(x1, y1)
            self._check(x2, y2)
            self._pointer(x1, y1)
            self._pointer(x1, y1, 1, .1)
            for i in range(1, 11):  # Oberflächen erkennen das Ziehen erst an Zwischenschritten
                self._pointer(x1 + (x2 - x1) * i / 10, y1 + (y2 - y1) * i / 10, 1)
            time.sleep(.05)
            self._pointer(x2, y2)
        self._run(action, repeatable=False)

    def scroll(self, x, y, dy):
        def action():
            self._check(x, y)
            self._pointer(x, y)
            for _ in range(abs(int(dy))):
                self._pointer(x, y, 16 if dy > 0 else 8)
                self._pointer(x, y)
        self._run(action, repeatable=False)

    # --- Tasten ---

    def _send_key(self, down, code, keysym):
        if self._extkey:  # Scancode: es zählt das Layout im Gast
            self._stream.send(struct.pack(">BBHII", 255, 0, down, keysym, code))
        else:
            self._stream.send(struct.pack(">BBxxI", 4, down, keysym))
        self._sent = True
        time.sleep(KEY_PAUSE)

    def _press(self, keys):
        """Drückt (scancode, keysym) der Reihe nach und lässt sie rückwärts wieder los."""
        for code, keysym in keys:
            self._send_key(1, code, keysym)
        for code, keysym in reversed(keys):
            self._send_key(0, code, keysym)

    def type(self, text):
        """Tippt den Text. Gibt die Zeichen zurück, die das Layout nicht kann ("" = alles getippt)."""
        text = text.replace("\r\n", "\n")
        missing = "".join(dict.fromkeys(c for c in text if c not in self._chars))

        def action():
            us = _charmap("us") if not self._extkey else None
            for c in text:
                if c not in self._chars:
                    continue
                if us is None:
                    strokes = self._chars[c]
                else:  # nur Keysyms: der Server wählt die Taste, QEMU nach US-Belegung
                    strokes = [(0, self._chars[c][0][1] if c in "\n\t" else _keysym(c),
                                c in us and us[c][0][2], False)]
                for code, keysym, shift, altgr in strokes:
                    mods = [(SHIFT, 0xFFE1)] * shift + [(ALTGR, 0xFE03)] * altgr
                    self._press([*mods, (code, keysym)])
        self._run(action, repeatable=False)
        return missing

    def _combo(self, combo):
        text = combo.strip() or combo
        if text == "+" or text.endswith("++"):
            names = [n for n in text[:-1].split("+") if n] + ["+"]
        else:
            names = [n.strip() for n in text.split("+")]
        keys, shift = [], False
        for name in names:
            low = _ALIASES.get(name.lower(), name.lower())
            if low in _KEYS:
                keys.append(_KEYS[low])
                shift = shift or _KEYS[low][0] in (SHIFT, 0x36)
                continue
            char = name if len(name) == 1 and not name.isalpha() else low
            if len(char) != 1 or char not in self._chars or char in " \n\t" or len(
                    unicodedata.normalize("NFD", char)) > 1 and char not in "äöüÄÖÜ":
                raise Fehler(f"Unbekannte Taste: {name!r}. Gültig sind einzelne Zeichen des Layouts, plus, minus "
                             f"und: {', '.join(_KEYS)}")
            code, keysym, needs_shift, altgr = self._chars[char][0]
            if needs_shift and not shift:
                keys.append(_KEYS["shift"])
                shift = True
            if altgr:
                keys.append(_KEYS["altgr"])
            # QEMU gleicht die Feststelltaste am Keysym ab: es muss zu Umschalt passen
            keys.append((code, _keysym(char.upper()) if shift and char.isalpha() and char != "ß" else keysym))
        return keys

    def key(self, combo):
        keys = self._combo(combo)
        self._run(lambda: self._press(keys), repeatable=False)

    def close(self):
        with self._lock:
            self._closed = True
            self._drop()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

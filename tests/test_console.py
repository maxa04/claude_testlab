import base64, hashlib, json, os, socket, ssl, struct, subprocess, sys, threading, time, zlib
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
from testumgebung import console, proxmox  # noqa: E402
from testumgebung.config import Fehler  # noqa: E402

TICKET = "PVEVNC:6789::geheim+/="


class Screen:
    """Fake-Proxmox: TLS, vncproxy, WebSocket und dahinter ein kleiner RFB-Server."""

    def __init__(self, tmp):
        key, cert = str(tmp / "k.pem"), str(tmp / "c.pem")
        subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
                        "-nodes", "-days", "2", "-subj", "/CN=fake", "-keyout", key, "-out", cert],
                       check=True, capture_output=True)
        self.ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.ctx.load_cert_chain(cert, key)
        self.size, self.color, self.extkey, self.types = (64, 40), (10, 20, 30), True, b"\x02"
        self.keys, self.pointer, self.connections, self.pongs, self.errors = [], [], 0, [], []
        self.lock, self.ws = threading.Lock(), None
        self.server = socket.create_server(("127.0.0.1", 0))
        threading.Thread(target=self._accept, daemon=True).start()
        pem = ssl.PEM_cert_to_DER_cert(Path(cert).read_text())
        fp = hashlib.sha256(pem).hexdigest().upper()
        self.client = proxmox.Client("127.0.0.1", self.server.getsockname()[1],
                                     ":".join(fp[i:i + 2] for i in range(0, 64, 2)))
        self.client._ticket, self.client._renew = "PVE:login-ticket", lambda: None

    def _accept(self):
        while True:
            try:
                sock = self.server.accept()[0]
            except OSError:
                return
            threading.Thread(target=self._serve, args=(sock,), daemon=True).start()

    def _serve(self, sock):
        try:
            with self.ctx.wrap_socket(sock, server_side=True) as s:
                f = s.makefile("rb")
                method, target = f.readline().decode().split()[:2]
                headers = {}
                while (line := f.readline().decode().strip()):
                    k, v = line.split(":", 1)
                    headers[k.lower()] = v.strip()
                assert "PVEAuthCookie=PVE%3Alogin-ticket" in headers["cookie"]
                url = urlsplit(target)
                if method == "POST":
                    assert url.path == "/api2/json/nodes/pve/qemu/100/vncproxy"
                    assert f.read(int(headers["content-length"])) == b"websocket=1"
                    body = json.dumps({"data": {"ticket": TICKET, "port": "5900"}}).encode()
                    s.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(body) + body)
                    return
                assert url.path == "/api2/json/nodes/pve/qemu/100/vncwebsocket"
                assert parse_qs(url.query) == {"port": ["5900"], "vncticket": [TICKET]}
                assert headers["sec-websocket-protocol"] == "binary"
                accept = base64.b64encode(hashlib.sha1(
                    (headers["sec-websocket-key"] + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest())
                s.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                          b"Sec-WebSocket-Accept: " + accept + b"\r\n\r\n")
                self.connections += 1
                self.ws = s
                self._rfb(s, f)
        except (OSError, EOFError):
            pass
        except Exception as e:  # im Test sichtbar machen
            self.errors.append(repr(e))

    def _rfb(self, s, f):
        buf = bytearray()

        def exact(n):
            data = f.read(n)
            if len(data) < n:
                raise EOFError
            return data

        def read(n):
            while len(buf) < n:
                op, size = exact(2)
                assert size & 128, "Client-Frames müssen maskiert sein"
                size &= 127
                if size == 126:
                    size = int.from_bytes(exact(2), "big")
                mask = exact(4)
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(exact(size)))
                if op & 15 == 10:
                    self.pongs.append(payload)
                elif op & 15 == 8:
                    raise EOFError
                else:
                    buf.extend(payload)
            out = bytes(buf[:n])
            del buf[:n]
            return out

        def frame(op, data, fin=True):
            n = len(data)
            head = bytes((op | (128 if fin else 0),))
            head += (bytes((n,)) if n < 126 else b"\x7e" + n.to_bytes(2, "big") if n < 65536
                     else b"\x7f" + n.to_bytes(8, "big"))
            s.sendall(head + data)

        def send(data):  # zerstückelt, mit Ping dazwischen
            frame(2, data[:3], fin=False)
            frame(9, b"hallo")
            frame(0, data[3:])

        def update(*rects):
            send(struct.pack(">BxH", 0, len(rects)) + b"".join(rects))

        def raw(x, y, w, h, color):
            r, g, b = color
            return struct.pack(">HHHHi", x, y, w, h, 0) + bytes((b, g, r, 0)) * (w * h)

        send(b"RFB 003.008\n")
        assert read(12) == b"RFB 003.008\n"
        send(bytes((len(self.types),)) + self.types)
        assert read(1) == self.types[-1:]
        if self.types == b"\x02":
            challenge = os.urandom(16)
            send(challenge)
            ok = read(16) == console.vnc_response(TICKET, challenge)
            send(struct.pack(">I", not ok) + (b"" if ok else struct.pack(">I", 2) + b"no"))
        else:
            send(bytes(4))
        assert read(1) == b"\x01"
        known = self.size
        send(struct.pack(">HH16xI", *known, 4) + b"fake")
        sent = None
        while True:
            kind = read(1)[0]
            if kind == 0:
                assert read(19)[3:7] == bytes((32, 24, 0, 1))
            elif kind == 2:
                codes = struct.unpack(">3i", read(struct.unpack(">xH", read(3))[0] * 4))
                assert codes == (0, -223, -258)
                if self.extkey:
                    update(struct.pack(">HHHHi", 0, 0, 0, 0, -258))
                send(b"\x02" + struct.pack(">B3xI", 3, 2) + b"hi" + struct.pack(">BxHH", 1, 0, 1) + bytes(6))
            elif kind == 3:
                incremental = read(9)[0]
                if self.size != known:
                    known = self.size
                    update(struct.pack(">HHHHi", 0, 0, *known, -223))
                    continue
                if not incremental or sent != self.color:
                    sent = self.color
                    w, h = known
                    update(raw(0, 0, w, h // 2, sent), raw(0, h // 2, w, h - h // 2, sent))
            elif kind == 4:
                down, keysym = struct.unpack(">BxxI", read(7))
                self.keys.append((down, keysym))
            elif kind == 5:
                self.pointer.append(struct.unpack(">BHH", read(5)))
            elif kind == 255:
                sub, down, keysym, code = struct.unpack(">BHII", read(11))
                assert sub == 0
                self.keys.append((down, code))
            else:
                raise AssertionError(f"unbekannte Nachricht {kind}")

    def drop(self):
        self.ws.shutdown(socket.SHUT_RDWR)
        time.sleep(.05)

    def downs(self):
        time.sleep(.05)
        out = [code for down, code in self.keys if down]
        assert sorted(out) == sorted(code for down, code in self.keys if not down)  # nichts bleibt gedrückt
        self.keys.clear()
        return out


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(console, "KEY_PAUSE", 0)


@pytest.fixture
def screen(tmp_path):
    s = Screen(tmp_path)
    yield s
    s.server.close()
    assert not s.errors


def png_pixels(png):
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    pos, chunks = 8, {}
    while pos < len(png):
        n = int.from_bytes(png[pos:pos + 4], "big")
        kind, data = png[pos + 4:pos + 8], png[pos + 8:pos + 8 + n]
        assert zlib.crc32(kind + data) == int.from_bytes(png[pos + 8 + n:pos + 12 + n], "big")
        chunks[kind] = data
        pos += 12 + n
    w, h, depth, color = struct.unpack(">IIBB", chunks[b"IHDR"][:10])
    assert (depth, color) == (8, 2) and b"IEND" in chunks
    raw = zlib.decompress(chunks[b"IDAT"])
    assert len(raw) == h * (w * 3 + 1) and set(raw[::w * 3 + 1]) == {0}
    return w, h, b"".join(raw[y * (w * 3 + 1) + 1:(y + 1) * (w * 3 + 1)] for y in range(h))


def test_des():
    out = console.des_encrypt(bytes.fromhex("133457799BBCDFF1"), bytes.fromhex("0123456789ABCDEF") * 2)
    assert out == bytes.fromhex("85E813540F0AB405") * 2
    # VNC spiegelt die Bits des Passworts und nimmt nur 8 Zeichen
    assert console.vnc_response("password-lang", bytes(16)) == console.des_encrypt(
        bytes.fromhex("0e86ceceeef64e26"), bytes(16))


def test_key_tables():
    de, us = console._charmap("de"), console._charmap("us")
    plain = lambda table, c: [(s[0], s[2], s[3]) for s in table[c]]  # scancode, umschalt, altgr
    assert plain(de, "z") == [(0x15, False, False)] and plain(us, "z") == [(0x2C, False, False)]
    assert plain(de, "@") == [(0x10, False, True)] and plain(us, "@") == [(0x03, True, False)]
    assert plain(de, "|") == [(0x56, False, True)]
    assert plain(de, "^") == [(0x29, False, False), (0x39, False, False)]
    assert plain(de, "É") == [(0x0D, False, False), (0x12, True, False)]
    assert plain(de, "à") == [(0x0D, True, False), (0x1E, False, False)]
    assert plain(de, "ê") == [(0x29, False, False), (0x12, False, False)]
    printable = [chr(c) for c in range(32, 127)]
    assert all(c in de for c in printable + list("äöüÄÖÜß§°€µ²³éèàê\n\t"))
    assert all(c in us for c in printable) and "ä" not in us and "é" not in us


def test_whole_path(screen):
    with console.Console(screen.client, "pve", 100) as c:
        assert (c.width, c.height) == (64, 40)
        png, w, h = c.screenshot()
        assert png_pixels(png) == (64, 40, bytes((10, 20, 30)) * (w * h))

        assert c.type("zY@\n日é") == "日"
        assert screen.downs() == [0x15, 0x2A, 0x2C, 0xB8, 0x10, 0x1C, 0x0D, 0x12]
        for combo, codes in (("ctrl+alt+t", [0x1D, 0x38, 0x14]), ("Strg+Alt+Entf", [0x1D, 0x38, 0xD3]),
                             ("super", [0xDB]), ("alt+F4", [0x38, 0x3E]), ("Enter", [0x1C]), ("ctrl+z", [0x1D, 0x15]),
                             ("ctrl++", [0x1D, 0x1B]), ("+", [0x1B]), ("%", [0x2A, 0x06]), ("F12", [0x58])):
            c.key(combo)
            assert screen.downs() == codes, combo
        with pytest.raises(Fehler, match="Gültig sind.*enter"):
            c.key("ctrl+quatsch")

        c.click(3, 4, "right")
        c.drag(0, 0, 20, 10)
        c.scroll(5, 5, 2)
        c.scroll(5, 5, -1)
        time.sleep(.05)
        assert (4, 3, 4) in screen.pointer and (1, 10, 5) in screen.pointer and (0, 20, 10) in screen.pointer
        assert [m for m, _, _ in screen.pointer if m >= 8] == [16, 16, 8]
        with pytest.raises(Fehler, match="außerhalb"):
            c.click(64, 0)

        assert c.wait_still(3, .1) is True
        assert c.wait_change(.2) is False
        screen.color = (200, 0, 0)
        assert c.wait_change(3, region=(0, 0, 10, 10)) is True

        screen.size = (80, 48)
        assert c.wait_change(3) is True and (c.width, c.height) == (80, 48)
        screen.size = (32, 24)
        assert png_pixels(c.screenshot()[0])[:2] == (32, 24)
        assert screen.pongs and set(screen.pongs) == {b"hallo"}

        screen.drop()  # Proxmox beendet Konsolen: beim nächsten Aufruf neu verbinden
        c.key("enter")
        assert screen.downs() == [0x1C] and screen.connections == 2
    with pytest.raises(Fehler, match="geschlossen"):
        c.screenshot()


def test_keysym_fallback_and_no_auth(screen):
    screen.extkey, screen.types = False, b"\x01"
    with console.Console(screen.client, "pve", 100) as c:
        assert c.type("A!ä\n") == ""
        assert screen.downs() == [0xFFE1, ord("A"), 0xFFE1, ord("!"), ord("ä"), 0xFF0D]


def test_errors_hide_secrets(screen, monkeypatch):
    # Client und Server rufen nacheinander auf: erst eine falsche Antwort, dann die erwartete
    answers = iter((bytes(16), b"1" * 16))
    monkeypatch.setattr(console, "vnc_response", lambda *a: next(answers))
    with pytest.raises(Fehler, match="Anmeldung abgelehnt") as e:
        console.Console(screen.client, "pve", 100)
    assert "geheim" not in str(e.value) and "PVE" not in str(e.value)
    with pytest.raises(Fehler, match="Tastaturlayout"):
        console.Console(screen.client, "pve", 100, layout="fr")

"""SSH zu Testmaschinen und Buildserver: eigener Schlüssel, geprüfte Hostschlüssel."""
import io
import os
import shlex
import shutil
import socket
import subprocess
import tarfile
import tempfile
import threading
import time
from pathlib import Path
from typing import NamedTuple

from . import config
from .config import Fehler

NIE = {".git", "node_modules", ".venv", "venv", "__pycache__", ".gradle", ".testumgebung"}


class Ergebnis(NamedTuple):
    rc: int
    out: str
    err: str


def key_file():
    """Eigener Schlüssel des Plugins, wird beim ersten Mal erzeugt."""
    path = config.user_dir() / "ssh" / "id_ed25519"
    if not path.exists():
        if not shutil.which("ssh-keygen"):
            raise Fehler("ssh fehlt. Installieren: sudo apt install openssh-client")
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "testumgebung", "-f", str(path)],
                       check=True, stdin=subprocess.DEVNULL, capture_output=True)
    return path


def public_key():
    return key_file().with_name("id_ed25519.pub").read_text().strip()


class Ssh:
    """hostkey: „ssh-ed25519 AAAA…“ aus vertrauenswürdiger Quelle. Ohne ihn wird nicht verbunden."""

    def __init__(self, host, user, hostkey, port=22, windows=False):
        parts = (hostkey or "").split()
        if len(parts) < 2:
            raise Fehler(f"Für {host} ist kein SSH-Hostschlüssel bekannt.")
        self.host, self.user, self.port, self.windows = host, user, int(port), windows
        self.hostkey = " ".join(parts[:2])

    def _args(self, *extra):
        # Eine Datei je Hostschlüssel, damit wiederverwendete IP-Adressen nichts durcheinanderbringen.
        known = config.user_dir() / "ssh" / "known" / self.hostkey[-24:].replace("/", "_").replace("+", "-")
        line = f"testumgebung {self.hostkey}\n"
        if not known.exists() or known.read_text() != line:
            known.parent.mkdir(parents=True, exist_ok=True)
            tmp = known.with_name(f"{known.name}.{os.getpid()}.{threading.get_ident()}")
            tmp.write_text(line)
            tmp.replace(known)
        return ["ssh", "-F", "none", "-i", str(key_file()), "-p", str(self.port), "-o", "BatchMode=yes",
                "-o", "IdentitiesOnly=yes", "-o", "StrictHostKeyChecking=yes", "-o", "HostKeyAlias=testumgebung",
                "-o", f"HostKeyAlgorithms={self.hostkey.split()[0]}", "-o", f'UserKnownHostsFile="{known}"',
                "-o", "GlobalKnownHostsFile=/dev/null", "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=15",
                "-o", "LogLevel=ERROR", *extra, f"{self.user}@{self.host}"]

    def run(self, command, input=None, timeout=60):
        data = input.encode() if isinstance(input, str) else input
        try:
            r = subprocess.run([*self._args(), command], capture_output=True, timeout=timeout,
                               **({"input": data} if data is not None else {"stdin": subprocess.DEVNULL}))
        except subprocess.TimeoutExpired:
            raise Fehler(f"Der Befehl auf {self.host} lief länger als {timeout} Sekunden: {command[:80]}") from None
        except FileNotFoundError:
            raise Fehler("ssh fehlt. Installieren: sudo apt install openssh-client") from None
        return Ergebnis(r.returncode, r.stdout.decode(errors="replace"), r.stderr.decode(errors="replace"))

    def ok(self, command, input=None, timeout=60):
        r = self.run(command, input, timeout)
        if r.rc:
            raise Fehler(f"Befehl auf {self.host} fehlgeschlagen (Code {r.rc}): {command[:80]}\n"
                         + (r.err or r.out).strip()[-1500:])
        return r.out

    def wait(self, timeout=300, progress=None):
        end, last = time.monotonic() + timeout, ""
        while time.monotonic() < end:
            try:
                r = self.run("echo bereit", timeout=20)
                if r.rc == 0 and "bereit" in r.out:
                    return
                last = r.err.strip()
            except Fehler as e:
                last = str(e)
            if progress:
                progress("Warten auf SSH")
            time.sleep(2)
        raise Fehler(f"SSH zu {self.user}@{self.host} antwortet nicht. {last}")

    def put(self, source, target):
        """Überträgt eine Datei oder einen Ordner in den Ordner target. Vorhandenes dort bleibt."""
        source = Path(source).resolve()
        files = project_files(source) if source.is_dir() else [source]
        base = source if source.is_dir() else source.parent
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            for f in files:
                tar.add(f, arcname=str(f.relative_to(base)), recursive=False)
        if self.windows:
            t = target.replace("/", "\\")
            cmd = f'cmd /c "(if not exist "{t}" mkdir "{t}") && tar -xzf - -C "{t}""'
        else:
            q = shlex.quote(target)
            cmd = f"mkdir -p {q} && tar -xzf - -C {q}"
        self.ok(cmd, buf.getvalue(), timeout=600)
        return len(files)

    def get(self, remote, local, timeout=300):
        """Holt eine einzelne Datei."""
        cmd = f'powershell -NoProfile -Command "[Console]::OpenStandardOutput().Write(($b=[IO.File]::ReadAllBytes(\'{remote}\')),0,$b.Length)"' \
            if self.windows else f"cat -- {shlex.quote(remote)}"
        r = subprocess.run([*self._args(), cmd], capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL)
        if r.returncode:
            raise Fehler(f"{remote} konnte nicht geholt werden: {r.stderr.decode(errors='replace').strip()[-500:]}")
        Path(local).parent.mkdir(parents=True, exist_ok=True)
        # Über eine neue Datei ersetzen: Ein Symlink am Ziel wird so ausgetauscht statt verfolgt.
        local = Path(local)
        with tempfile.NamedTemporaryFile(dir=local.parent, prefix=".holen-", delete=False) as f:
            f.write(r.stdout)
        os.chmod(f.name, 0o644)
        os.replace(f.name, local)
        return local

    def tunnel(self, remote_port, local_port=0):
        """Öffnet einen Tunnel 127.0.0.1:lokal → Maschine:remote_port. Gibt (Prozess, lokaler Port) zurück."""
        if not local_port:
            with socket.socket() as s:
                s.bind(("127.0.0.1", 0))
                local_port = s.getsockname()[1]
        p = subprocess.Popen(self._args("-N", "-o", "ExitOnForwardFailure=yes",
                                        "-L", f"127.0.0.1:{local_port}:127.0.0.1:{int(remote_port)}"),
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        for _ in range(100):
            if p.poll() is not None:
                raise Fehler("Tunnel fehlgeschlagen: " + p.stderr.read().decode(errors="replace").strip())
            with socket.socket() as s:
                if s.connect_ex(("127.0.0.1", local_port)) == 0:
                    return p, local_port
            time.sleep(.1)
        p.terminate()
        raise Fehler("Tunnel kam nicht zustande.")


def project_files(root):
    """Dateien eines Projekts. In Git-Projekten ohne alles, was .gitignore ausschließt."""
    root = Path(root).resolve()
    r = shutil.which("git") and subprocess.run(
        ["git", "-C", str(root), "ls-files", "-coz", "--exclude-standard"], capture_output=True)
    if r and r.returncode == 0:
        names = [Path(os.fsdecode(n)) for n in r.stdout.split(b"\0") if n]
    else:
        names = []
        for folder, dirs, files in os.walk(root):
            dirs[:] = [d for d in dirs if d not in NIE]
            names += [(Path(folder) / f).relative_to(root) for f in files]
    return [root / n for n in sorted(set(names))
            if not NIE & set(n.parts) and ((root / n).is_file() or (root / n).is_symlink())]


def scan_hostkey(host, port=22):
    """Hostschlüssel und Fingerabdruck eines vorhandenen Rechners. Der Nutzer muss ihn bestätigen."""
    r = subprocess.run(["ssh-keyscan", "-T", "10", "-t", "ed25519", "-p", str(int(port)), "--", host],
                       capture_output=True, text=True, stdin=subprocess.DEVNULL)
    line = next((x for x in r.stdout.splitlines() if x and not x.startswith("#")), "")
    if not line:
        raise Fehler(f"{host}:{port} antwortet nicht auf SSH.")
    fp = subprocess.run(["ssh-keygen", "-lf", "-"], input=line, capture_output=True, text=True).stdout.split()
    return " ".join(line.split()[1:3]), fp[1] if len(fp) > 1 else ""

import http.server, json, os, pty, ssl, subprocess, sys, threading, time
from pathlib import Path
from urllib.parse import parse_qs

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
from testumgebung import config, proxmox, rights  # noqa: E402

PW = "geheim-ÄÖ&%"
CFG = dict(proxmox=True, host="pve", port=8006, user="claude-test@pve", disk_storage="local-lvm",
           image_storage="local", bridge="vmbr0", node_audit=True)


def cert(tmp, name):
    k, c = tmp / f"{name}.key", tmp / f"{name}.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj",
                    "/CN=pve", "-keyout", k, "-out", c], check=True, capture_output=True)
    return k, c


class Fake:
    def __init__(self, tmp, port=0, name="a"):
        self.logins, self.tfa, self.release = [], False, "9.1"
        self.members = {"claude-test": [], "claude-fest": []}
        self.perms = {p: {x: 1 for x in v} for p, v in rights.required(CFG, 9).items()}
        fake = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a): pass

            def out(self, code, data=None):
                b = json.dumps({"data": data}).encode()
                self.send_response(code); self.send_header("Content-Length", str(len(b)))
                self.end_headers(); self.wfile.write(b)

            def do_POST(self):
                f = parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())
                fake.logins.append(f)
                if f["password"] != [PW]: return self.out(401)
                d = {"ticket": "PVE:t+/=", "CSRFPreventionToken": "c", "username": f["username"][0]}
                if fake.tfa: d["NeedTFA"] = 1
                self.out(200, d)

            def do_GET(self):
                if "PVEAuthCookie=PVE%3At%2B%2F%3D" not in self.headers.get("Cookie", ""): return self.out(401)
                p = self.path.removeprefix("/api2/json")
                r = {"/version": {"version": fake.release}, "/access/permissions": fake.perms,
                     "/nodes": [{"node": "pve", "status": "online"}],
                     "/nodes/pve/storage": [{"storage": "local", "type": "dir", "content": "iso,import", "avail": 9e10, "active": 1},
                                            {"storage": "local-lvm", "type": "lvmthin", "content": "images", "avail": 5e11, "active": 1}]}
                for k, m in fake.members.items(): r["/pools/" + k] = {"members": m}
                self.out(200, r[p]) if p in r else self.out(403)

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", port), H)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER); k, c = cert(tmp, name); ctx.load_cert_chain(c, k)
        self.srv.socket = ctx.wrap_socket(self.srv.socket, server_side=True)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self): self.srv.shutdown(); self.srv.server_close()


@pytest.fixture
def fake(tmp_path):
    f = Fake(tmp_path); yield f; f.close()


@pytest.fixture
def env(tmp_path):
    for d in ("cfg", "run", "proj", "bin"): (tmp_path / d).mkdir()
    (tmp_path / "run").chmod(0o700)
    return dict(os.environ, XDG_CONFIG_HOME=str(tmp_path / "cfg"), XDG_RUNTIME_DIR=str(tmp_path / "run"),
                TESTUMGEBUNG_KEIN_SCHLUESSELBUND="1", PROJ=str(tmp_path / "proj"))


def run(env, *a):
    return subprocess.run([sys.executable, ROOT / "bin/testumgebung", *a], env=env, cwd=env["PROJ"],
                          stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)


def enter_password(env, pw):
    pid, fd = pty.fork()
    if pid == 0:
        os.chdir(env["PROJ"]); os.execve(sys.executable, [sys.executable, str(ROOT / "bin/testumgebung"), "password"], env)
    out = b""
    while b"Passwort" not in out: out += os.read(fd, 1000)
    time.sleep(.2); os.write(fd, pw.encode() + b"\n")
    try:
        while (b := os.read(fd, 1000)): out += b
    except OSError: pass
    return os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]), out.decode()


def prepare(env, fake, fp=None):
    fp = fp or proxmox.probe("127.0.0.1", fake.port)["fingerprint"]
    r = run(env, "set", "proxmox=ja", f"host=127.0.0.1:{fake.port}", f"fingerprint={fp}", "disk_storage=local-lvm",
            "image_storage=local", "bridge=vmbr0", "node_audit=ja")
    assert r.returncode == 0, r.stderr


@pytest.mark.parametrize("text,want", [
    ("https://192.168.1.10:8006/#v1:0:18", ("192.168.1.10", 8006)), ("pve.lan", ("pve.lan", 8006)),
    ("https://pve.lan/", ("pve.lan", 8006)), ("[fd00::1]:8007", ("fd00::1", 8007))])
def test_host(text, want): assert config.parse_host(text) == want


@pytest.mark.parametrize("key,value", [("bridge", "vmbr0; reboot"), ("disk_storage", "$(id)"), ("image_storage", "a\nb"),
    ("user", "root@pam"), ("user", "x';id'@pve"), ("host", "a b"), ("host", "pve:99999"), ("fingerprint", "ab"), ("unbekannt", "1")])
def test_rejects(key, value):
    with pytest.raises(config.Fehler): config.validate(key, value)


def test_admin_script():
    s = rights.admin_script(CFG)
    assert subprocess.run(["bash", "-n"], input=s, text=True).returncode == 0
    for x in ("/pool/claude-test", "/pool/claude-fest", "/storage/local-lvm", "/storage/local", "/sdn/zones/localnetwork/vmbr0"): assert x in s
    for x in ("Pool.Allocate", "Datastore.Allocate ", 'Datastore.Allocate"', "Permissions.Modify", "Sys.Modify", "--password"): assert x not in s
    assert "Sys.Audit" not in rights.admin_script(dict(CFG, node_audit=False))


@pytest.mark.parametrize("major,has,hasnot", [(8, "VM.Monitor", "VM.GuestAgent"), (9, "VM.GuestAgent.Audit", "VM.Monitor")])
def test_admin_script_runs_per_version(tmp_path, major, has, hasnot):
    log = tmp_path / "log"
    for n, body in {"pveversion": f'echo "pve-manager/{major}.1.2/abc"', "pveum": f'printf "%s|" "$@" >> {log}; echo >> {log}',
                    "hostname": "echo pve"}.items():
        (tmp_path / n).write_text("#!/bin/bash\n" + body + "\n"); (tmp_path / n).chmod(0o755)
    r = subprocess.run(["bash"], input=rights.admin_script(CFG), text=True, capture_output=True,
                       env=dict(os.environ, PATH=f"{tmp_path}:{os.environ['PATH']}"))
    assert r.returncode == 0, r.stderr
    roles = [l for l in log.read_text().splitlines() if l.startswith("role|")]
    assert has in "".join(roles) and hasnot not in "".join(roles)
    assert "acl|modify|/nodes/pve|" in log.read_text()


def test_compare():
    req = rights.required(CFG, 9)
    ok = {p: {x: 1 for x in v} for p, v in req.items()}
    assert rights.compare(CFG, 9, ok, set()) == ([], [])
    del ok["/pool/claude-test"]["VM.Console"]
    ok["/"] = {"Sys.Modify": 1}; ok["/access"] = {}
    ok["/vms/105"] = {"VM.Audit": 1}; ok["/vms/900"] = {"VM.Allocate": 1}; ok["/vms/901"] = {"VM.Clone": 1, "VM.Audit": 1}
    missing, extra = rights.compare(CFG, 9, ok, {105})
    assert missing == [("/pool/claude-test", ["VM.Console"])]
    assert extra == [("/", ["Sys.Modify"]), ("/vms/900", ["VM.Allocate"])]


def test_full_flow(env, fake):
    prepare(env, fake)
    assert run(env, "check").returncode == 1
    code, out = enter_password(env, "falsch"); assert code == 1 and "falsch" not in out.replace("Passwort falsch", "")
    code, out = enter_password(env, PW); assert code == 0, out
    assert PW not in out
    r = run(env, "check"); assert r.returncode == 0, r.stdout + r.stderr
    assert PW not in r.stdout
    assert run(env, "save", "--scope", "project").returncode == 0
    f = Path(env["PROJ"]) / ".testumgebung"
    assert json.loads((f / "config.json").read_text())["bridge"] == "vmbr0"
    assert "config.json" in (f / ".gitignore").read_text()
    assert run(env, "show").returncode == 0 and run(env, "check").returncode == 0
    for p in [f, Path(env["XDG_CONFIG_HOME"])]:
        for x in p.rglob("*"): assert x.is_dir() or PW not in x.read_text()


def test_forget(env, fake):
    prepare(env, fake); assert enter_password(env, PW)[0] == 0
    assert run(env, "forget").returncode == 0
    r = run(env, "check"); assert r.returncode == 1 and "kein Passwort" in r.stderr


def test_password_needs_terminal(env, fake):
    prepare(env, fake); r = run(env, "password")
    assert r.returncode == 1 and "Terminal" in r.stderr and not fake.logins


def test_changed_certificate_sends_nothing(env, fake):
    prepare(env, fake, "AA:" * 31 + "AA")
    code, out = enter_password(env, PW)
    assert code == 1 and "Zertifikat" in out and fake.logins == []


def test_unknown_certificate_without_fingerprint_sends_nothing(fake):
    with pytest.raises(config.Fehler, match="Zertifikat"):
        proxmox.Client("127.0.0.1", fake.port, None).login("claude-test@pve", PW)
    assert fake.logins == []


def test_two_factor(fake):
    fake.tfa = True
    c = proxmox.Client("127.0.0.1", fake.port, proxmox.probe("127.0.0.1", fake.port)["fingerprint"])
    with pytest.raises(config.Fehler, match="Zwei-Faktor"): c.login("claude-test@pve", PW)


def test_check_reports_problems(env, fake):
    prepare(env, fake); enter_password(env, PW)
    fake.perms["/"] = {"VM.Allocate": 1}
    fake.members["claude-test"] = [{"vmid": 100, "name": "nextcloud", "type": "qemu"}]
    r = run(env, "check")
    assert "Zu viele Rechte" in r.stdout and "nextcloud" in r.stdout and r.returncode == 1
    del fake.perms["/"]; fake.members["claude-test"] = []; del fake.perms["/pool/claude-fest"]
    r = run(env, "check"); assert r.returncode == 1 and "/pool/claude-fest" in r.stdout


def test_save_requires_passed_check(env, fake):
    prepare(env, fake)
    r = run(env, "save", "--scope", "user"); assert r.returncode == 1 and "check" in r.stderr


def test_without_proxmox(env):
    assert run(env, "set", "proxmox=nein").returncode == 0
    assert run(env, "save", "--scope", "user").returncode == 0
    assert json.loads(run(env, "show").stdout)["proxmox"] is False


def test_unreachable(env):
    r = run(env, "probe", "127.0.0.1:1"); assert r.returncode == 1 and "erreichbar" in r.stderr and "Traceback" not in r.stderr

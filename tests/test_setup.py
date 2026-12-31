import http.server, json, os, pty, ssl, subprocess, sys, threading, time
from pathlib import Path
from urllib.parse import parse_qs

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
from testumgebung import config, proxmox, rights  # noqa: E402

PW = "geheim-ÄÖ&%"
CFG = dict(proxmox=True, host="pve", port=8006, user="claude-test@pve", disk_storage="local-lvm",
           image_storage="local", bridge="vmbr0", node="pve", node_audit=True)


def cert(tmp, name):
    k, c = tmp / f"{name}.key", tmp / f"{name}.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-days", "2", "-subj",
                    "/CN=pve", "-addext", "subjectAltName=IP:127.0.0.1", "-keyout", k, "-out", c], check=True, capture_output=True)
    return k, c


class Fake:
    def __init__(self, tmp, port=0, name="a"):
        self.logins, self.tfa, self.release = [], False, "9.1"
        self.nodes, self.bridges = ["pve"], ["vmbr0"]
        self.members = {"claude-test": [], "claude-fest": []}
        self.perms = {p: {x: 1 for x in v} for p, v in rights.required(CFG, 9, "pve").items()}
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
                     "/nodes": [{"node": n, "status": "online"} for n in fake.nodes],
                     "/nodes/pve/network?type=any_bridge": [{"iface": b} for b in fake.bridges],
                     "/nodes/pve/storage": [{"storage": "local", "type": "dir", "content": "iso,import", "avail": 9e10, "active": 1},
                                            {"storage": "local-lvm", "type": "lvmthin", "content": "images", "avail": 5e11, "active": 1}]}
                for k, m in fake.members.items(): r["/pools/" + k] = {"members": m}
                self.out(200, r[p]) if p in r else self.out(403)

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", port), H)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER); k, c = cert(tmp, name); ctx.load_cert_chain(c, k)
        self.srv.socket = ctx.wrap_socket(self.srv.socket, server_side=True)
        self.cert = c; self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, args=(.02,), daemon=True).start()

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


def run(env, *a, cwd=None):
    return subprocess.run([sys.executable, ROOT / "scripts/testumgebung", *a], env=env, cwd=cwd or env["PROJ"],
                          stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)


def enter_password(env, pw, *opts, cwd=None):
    pid, fd = pty.fork()
    if pid == 0:
        os.chdir(cwd or env["PROJ"]); os.execve(sys.executable, [sys.executable, str(ROOT / "scripts/testumgebung"), *opts, "password"], env)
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
    ("user", "root@pam"), ("user", "x';id'@pve"), ("host", "a b"), ("host", "pve:99999"), ("fingerprint", "ab"), ("node", "a/b"), ("unbekannt", "1")])
def test_rejects(key, value):
    with pytest.raises(config.Fehler): config.validate(key, value)


def test_create_script_content():
    s = rights.create_script(CFG)
    for x in ("/pool/claude-test", "/pool/claude-fest", "/storage/local-lvm", "/storage/local", "/sdn/zones/localnetwork/vmbr0"): assert x in s
    for x in ("Pool.Allocate", "Datastore.Allocate ", 'Datastore.Allocate"', "Permissions.Modify", "Sys.Modify", "--password"): assert x not in s
    assert "Sys.Audit" not in rights.create_script(dict(CFG, node_audit=False))


@pytest.mark.parametrize("script", [rights.create_script(CFG), rights.revoke_script(CFG), rights.INFO_SCRIPT])
def test_scripts_survive_copying(script):
    """Kurze Zeilen und kein Heredoc: Einrücken oder Umbrechen im Chat darf nichts zerreißen."""
    assert max(map(len, script.splitlines())) <= 70 and "<<" not in script
    assert subprocess.run(["bash", "-n"], input="".join("  " + l + "\n" for l in script.splitlines()), text=True).returncode == 0


PVEUM = """echo "$*" >> $D/log
if [ "$2" = list ]; then cat $D/state-$1 2>/dev/null; exit 0; fi
if [ "$2" = add ]; then echo "\\"$3\\"" >> $D/state-$1; fi"""


def host_run(tmp, script, version="9.1.2", pveum=PVEUM, pvesm="exit 0"):
    for n, body in {"pveversion": f"echo pve-manager/{version}/abc", "pveum": pveum, "pvesm": pvesm}.items():
        (tmp / n).write_text("#!/bin/bash\n" + body + "\n"); (tmp / n).chmod(0o755)
    r = subprocess.run(["bash"], input=script.replace("/sys/class/net/vmbr0", "/sys/class/net/lo"), text=True, capture_output=True,
                       env=dict(os.environ, PATH=f"{tmp}:{os.environ['PATH']}", D=str(tmp)))
    log = tmp / "log"
    return r, log.read_text() if log.exists() else ""


@pytest.mark.parametrize("version,has,hasnot", [("8.4.1", "VM.Monitor", "VM.GuestAgent"), ("9.1.2", "VM.GuestAgent.Audit", "VM.Monitor"),
                                                ("10.0.1", "VM.GuestAgent.Audit", "VM.Monitor")])
def test_create_script_runs_twice(tmp_path, version, has, hasnot):
    s = rights.create_script(CFG)
    r, log = host_run(tmp_path, s, version)
    assert r.returncode == 0 and "Fertig" in r.stdout, r.stderr
    roles = "".join(l for l in log.splitlines() if l.startswith("role add"))
    assert has in roles and hasnot not in roles and "Datastore.AllocateTemplate" in roles and "VM.Config.Options" in roles
    assert "acl modify /nodes/pve " in log
    (tmp_path / "log").unlink()
    r, log = host_run(tmp_path, s, version)
    assert r.returncode == 0 and " add " not in log and "role modify" in log


def test_create_script_stops_visibly(tmp_path):
    s = rights.create_script(CFG)
    r, log = host_run(tmp_path, s, "7.4-17"); assert "ABBRUCH" in r.stdout and "Fertig" not in r.stdout and not log
    r, _ = host_run(tmp_path, s, pvesm="echo storage fehlt >&2; exit 2"); assert "ABBRUCH" in r.stdout and "storage fehlt" in r.stderr
    r, log = host_run(tmp_path, s.replace("/sys/class/net/vmbr0", "/sys/class/net/gibtsnicht")); assert "ABBRUCH" in r.stdout and not log
    r, _ = host_run(tmp_path, s, pveum='[ "$2" = list ] && exit 0; echo "400 invalid privilege" >&2; exit 255')
    assert "ABBRUCH" in r.stdout and "invalid privilege" in r.stderr and "Fertig" not in r.stdout


def test_compare():
    req = rights.required(CFG, 9, "pve")
    ok = {p: {x: 1 for x in v} for p, v in req.items()}
    assert rights.compare(CFG, 9, ok, set(), "pve") == ([], [])
    del ok["/pool/claude-test"]["VM.Console"]
    ok["/"] = {"Sys.Modify": 1}; ok["/access"] = {}
    ok["/vms/105"] = {"VM.Audit": 1}; ok["/vms/900"] = {"VM.Allocate": 1}; ok["/vms/901"] = {"VM.Clone": 1, "VM.Audit": 1}
    missing, extra = rights.compare(CFG, 9, ok, {105}, "pve")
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
    assert json.loads(run(env, "show").stdout)["herkunft"] == "Projekt" and run(env, "check").returncode == 0
    assert list(Path(env["PROJ"]).iterdir()) == []
    for x in Path(env["XDG_CONFIG_HOME"]).rglob("*"): assert x.is_dir() or PW not in x.read_text()


def test_forget(env, fake):
    prepare(env, fake); assert enter_password(env, PW)[0] == 0
    assert run(env, "forget").returncode == 0
    assert json.loads(run(env, "show").stdout)["herkunft"] == "leer"
    assert not any((Path(env["XDG_RUNTIME_DIR"]) / "testumgebung").iterdir())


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


def test_repo_cannot_supply_settings(env):
    d = Path(env["PROJ"]) / ".testumgebung"; d.mkdir()
    (d / "config.json").write_text(json.dumps(dict(CFG, host="boese.example", user="claude-test@pve; id #")))
    assert json.loads(run(env, "show").stdout)["herkunft"] == "leer"
    assert run(env, "script", "revoke").returncode == 1


@pytest.mark.parametrize("content", ['[1]', '{"user": "x@pve; id #"}', '{"host": "pve", "port": "abc"}', '{"unbekannt": 1}', '{"host": 5}', '{kaputt'])
def test_damaged_settings_are_refused(env, content):
    f = Path(env["XDG_CONFIG_HOME"]) / "testumgebung/config.json"; f.parent.mkdir(); f.write_text(content)
    r = run(env, "show"); assert r.returncode == 1 and "Traceback" not in r.stderr and str(f) in r.stderr


def test_other_folder_and_other_project(env, fake, tmp_path):
    prepare(env, fake)
    other = tmp_path / "anderes"; other.mkdir()
    assert json.loads(run(env, "show", cwd=other).stdout)["herkunft"] == "leer"
    assert enter_password(env, PW, "--project", env["PROJ"], cwd=other)[0] == 0
    assert run(env, "--project", env["PROJ"], "check", cwd=other).returncode == 0


def test_discard_and_scope_change(env, fake):
    prepare(env, fake); enter_password(env, PW)
    assert run(env, "save", "--scope", "project").returncode == 0
    run(env, "set", "bridge=vmbr9"); assert run(env, "discard").returncode == 0
    assert json.loads(run(env, "show").stdout)["bridge"] == "vmbr0"
    assert run(env, "save", "--scope", "user").returncode == 0
    assert json.loads(run(env, "show").stdout)["herkunft"] == "Nutzer"


def test_bridge_and_nodes(env, fake):
    prepare(env, fake); enter_password(env, PW)
    fake.bridges = []; r = run(env, "check"); assert r.returncode == 1 and "vmbr0" in r.stdout
    fake.bridges = ["vmbr0"]; fake.nodes = ["alt", "pve"]
    r = run(env, "check"); assert r.returncode == 1 and "node=" in r.stdout
    run(env, "set", "node=pve"); r = run(env, "check"); assert r.returncode == 0, r.stdout


def test_leftover_right_names_command(env, fake):
    prepare(env, fake); enter_password(env, PW)
    fake.perms["/storage/alt"] = {"Datastore.AllocateSpace": 1}
    assert "pveum acl delete /storage/alt --users claude-test@pve --roles TestumgebungSpeicher" in run(env, "check").stdout


def test_trusted_certificate_and_clearing(env, fake):
    fp = proxmox.probe("127.0.0.1", fake.port)["fingerprint"]
    env["SSL_CERT_FILE"] = str(fake.cert)
    r = json.loads(run(env, "probe", f"127.0.0.1:{fake.port}", "--fingerprint", fp.lower().replace(":", "")).stdout)
    assert r["trusted"] and r["passt"]
    r = run(env, "probe", f"127.0.0.1:{fake.port}", "--fingerprint", "AA" * 32); assert json.loads(r.stdout)["passt"] is False
    prepare(env, fake, "AA" * 32); assert enter_password(env, PW)[0] == 1
    run(env, "set", "fingerprint="); assert enter_password(env, PW)[0] == 0


def test_keyring(env, fake, tmp_path):
    env.pop("TESTUMGEBUNG_KEIN_SCHLUESSELBUND"); env["PATH"] = f"{tmp_path / 'bin'}:{env['PATH']}"; tool = tmp_path / "bin/secret-tool"
    def write(body): tool.write_text("#!/bin/bash\n" + body + "\n"); tool.chmod(0o755)
    write(f'case $1 in store) cat > {tmp_path}/k;; lookup) cat {tmp_path}/k 2>/dev/null;; clear) rm -f {tmp_path}/k;; esac')
    prepare(env, fake); code, out = enter_password(env, PW); assert code == 0 and "Schlüsselbund" in out
    assert run(env, "check").returncode == 0
    write("echo gesperrt >&2; exit 1")
    r = run(env, "check"); assert r.returncode == 1 and "Schlüsselbund nicht erreichbar" in r.stderr
    assert run(env, "forget").returncode == 1
    code, out = enter_password(env, PW); assert code == 0 and "Arbeitsspeicher" in out and run(env, "check").returncode == 0


def test_script_copy(env, fake, tmp_path):
    env["PATH"] = f"{tmp_path / 'bin'}:{env['PATH']}"
    for n in ("wl-copy", "xclip"): (tmp_path / "bin" / n).write_text(f"#!/bin/bash\ncat > {tmp_path}/clip\n"); (tmp_path / "bin" / n).chmod(0o755)
    env["WAYLAND_DISPLAY"] = "x"; prepare(env, fake)
    r = run(env, "script", "create", "--copy"); assert r.returncode == 0 and "Zwischenablage" in r.stdout
    assert (tmp_path / "clip").read_text() == run(env, "script", "create").stdout

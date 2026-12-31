"""Buildserver: ohne Netz und ohne Proxmox. „LocalShell“ führt die Server-Skripte mit bash in einem Ordner aus,
ein kleiner SSH-Test nutzt ein eigenes sshd auf 127.0.0.1 (wird ohne sshd übersprungen)."""
import base64
import os
import pwd
import shlex
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
from testumgebung import build, config, core, registry, ssh  # noqa: E402
from testumgebung.config import Fehler  # noqa: E402

KEY = "ssh-ed25519 " + "A" * 68
PNG = b"\x89PNG\r\n\x1a\nbild\x00\xff"


class LocalShell:
    windows = False

    def __init__(self, home, bin_dir):
        self.env = dict(os.environ, HOME=str(home), PATH=f"{bin_dir}:{os.environ['PATH']}")
        self.scripts = []

    def run(self, command, input=None, timeout=60):
        data = input.encode() if isinstance(input, str) else input
        self.scripts.append((data or b"").decode(errors="replace"))
        r = subprocess.run(["bash", "-c", command], input=data or b"", capture_output=True, timeout=timeout,
                           env=self.env)
        return ssh.Ergebnis(r.returncode, r.stdout.decode(errors="replace"), r.stderr.decode(errors="replace"))

    ok, put = ssh.Ssh.ok, ssh.Ssh.put

    def get(self, remote, local, timeout=300):
        Path(local).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(remote, local)
        return Path(local)


class Env:
    def __init__(self):
        self.registry = registry.Registry("None:8006")


@pytest.fixture(autouse=True)
def settings(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))


@pytest.fixture
def box(tmp_path):
    """Buildserver mit LocalShell und nachgebildetem adb."""
    home, tools = tmp_path / "home", tmp_path / "bin"
    home.mkdir()
    tools.mkdir()
    scripts = {
        # „adb shell“ reicht seine Argumente wie das Original an eine weitere Shell weiter.
        "adb": '#!/bin/sh\n[ "$1" = -s ] && shift 2\ncase "$1" in\nshell) shift; exec sh -c "$*";;\n'
               f'exec-out) echo {base64.b64encode(PNG).decode()} | base64 -d;;\n'
               'devices) printf "List of devices attached\\nemulator-5554 device model:sdk_x\\n";;\nesac\n',
        "input": f'#!/bin/sh\nfor a; do printf "%s\\0" "$a"; done >>{tmp_path}/input\necho >>{tmp_path}/input\n',
    }
    for name, text in scripts.items():
        (tools / name).write_text(text)
        (tools / name).chmod(0o755)
    env = Env()
    env.registry.put("b", dict(art="extern", host="h", user="u", port=22, hostkey=KEY), "buildserver")
    b = build.Build(env, "b")
    b._shell = LocalShell(home, tools)
    b.tmp, b.root = tmp_path, home / "testumgebung"
    return b


def test_input_validation(tmp_path):
    env = Env()
    for host, user in (("-oProxyCommand=x", "u"), ("a b", "u"), ("h;id", "u"), ("h", "-l"), ("h", "a@b"), ("h", "$(id)")):
        with pytest.raises(Fehler):
            build.add_external(env, "s", host, user, KEY)
    with pytest.raises(Fehler):
        build.add_external(env, "s", "h", "u", "ssh-rsa AAAA")
    with pytest.raises(Fehler):
        build.scan("-h")
    with pytest.raises(Fehler):
        build.Build(env, "fehlt")


def test_add_external_checks_system(monkeypatch):
    answer = ["ID=ubuntu\nID_LIKE=debian\nMASCHINE=x86_64\n"]
    monkeypatch.setattr(ssh.Ssh, "run", lambda self, *a, **k: ssh.Ergebnis(0, answer[0], ""))
    env = Env()
    assert build.add_external(env, "s", "pc.lan", "max", KEY + " kommentar", 2222)["hostkey"] == KEY
    answer[0] = 'ID="fedora"\nMASCHINE=x86_64\n'
    with pytest.raises(Fehler, match="kein Ubuntu"):
        build.add_external(env, "t", "pc.lan", "max", KEY)
    assert build.remove(env, "s")["admin_befehl"] is None
    with pytest.raises(Fehler):
        build.remove(env, "s")


class Client:
    """So viel Proxmox, wie das Erstellen eines Buildservers braucht."""

    def __init__(self):
        self.vms = {100: dict(name="cv-basis-01", description="testumgebung:t1", scsi0="x:vm-100,size=40G")}
        self.calls, self.fail = [], None

    def get(self, path, **kw):
        if path == "/pools/claude-fest":
            return {"members": [dict(vmid=i, name=v["name"], status=v.get("status", "stopped"))
                                for i, v in self.vms.items()]}
        if path == "/pools/claude-test":
            return {"members": []}
        if path.endswith("/status"):
            return dict(total=1000 * core.GB, avail=900 * core.GB)
        if path == "/cluster/nextid":
            return max(self.vms) + 1
        if path.endswith("/config"):
            return self.vms[int(path.split("/")[-2])]
        raise AssertionError(path)

    def post(self, path, **kw):
        self.calls.append(("post", path, kw))
        self.vms[kw["newid"]] = dict(name=kw["name"], description=kw["description"], scsi0="x:vm,size=40G")

    def put(self, path, **kw):
        if self.fail and path.endswith(self.fail):
            raise Fehler("kaputt")
        self.calls.append(("put", path, kw))
        self.vms[int(path.split("/")[-2])].update({k: v for k, v in kw.items() if k not in ("disk", "size")})

    def do(self, method, path, params=None, timeout=0):
        self.wait(getattr(self, method.lower())(path, **(params or {})))

    def wait(self, *a, **kw):
        pass


def test_create_vm_resume_and_remove(tmp_path, monkeypatch):
    config.save(tmp_path, dict(proxmox=True, host="pve", port=8006, user="claude-test@pve", disk_storage="lvm",
                               image_storage="local", bridge="vmbr0"), "project")
    client = Client()
    env = core.Umgebung(tmp_path, client=client, node="pve")
    env.registry.put(100, dict(id="t1", name="cv-basis-01", pool=core.FEST, art="vorlage", os="linux", erstellt=0))
    shell = type("S", (), dict(wait=lambda self, **k: None, run=lambda self, *a, **k: None))()
    monkeypatch.setattr(env, "power", lambda *a, **k: None)
    monkeypatch.setattr(env, "ssh", lambda *a, **k: shell)
    client.fail = "/resize"
    with pytest.raises(Fehler, match="kaputt"):
        build.create_vm(env, "cv-basis-01", "bau", 8, 16, 100)
    assert env.registry.get(101)["aufbau"] == "klonen"
    assert client.vms[101]["description"].endswith(":im-aufbau")
    out = build.remove(env, "bau")  # halbfertig: VM bleibt zum Löschen eingetragen
    assert out["admin_befehl"] is None and env.registry.get(101)
    env.registry.put("bau", dict(art="vm", vmid=101, vm_name="cb-bau-01", server=env.registry.server), "buildserver")
    client.fail = None
    done = build.create_vm(env, "cv-basis-01", "bau")
    assert done["vmid"] == 101 and len([c for c in client.calls if c[0] == "post"]) == 1
    vm, entry = client.vms[101], env.registry.get(101)
    assert vm["protection"] == 1 and vm["onboot"] == 0 and vm["cpu"] == "host" and vm["memory"] == 16 * 1024
    assert "im-aufbau" not in vm["description"] and entry["art"] == "bau" and not entry["aufbau"]
    assert build.remove(env, "bau")["admin_befehl"] == "qm set 101 --protection 0 && qm destroy 101"
    assert not env.registry.get(101)
    client.vms[100]["scsi0"] = "x:vm-100,size=60G"
    with pytest.raises(Fehler, match="kleiner"):
        build.create_vm(env, "cv-basis-01", "klein", 8, 16, 50)


def test_sync_run_artifacts_fetch(box):
    project = box.tmp / "Mein Projekt"
    project.mkdir()
    for name in ("a.txt", "alt.txt", "local.properties"):
        (project / name).write_text(name)
    slug = box.sync(project)["slug"]
    remote = box.root / "projekte" / slug
    assert slug.startswith("mein-projekt-") and not (remote / "local.properties").exists()
    (project / "alt.txt").unlink()
    (remote / "build.cache").write_text("x")
    box.sync(project)
    assert not (remote / "alt.txt").exists() and (remote / "build.cache").exists()

    seen = []
    r = box.run(slug, "echo \"$GRADLE_USER_HOME\"; printf '%s\\n' 'a \"b\" $(c)'; mkdir out; echo x >out/a.apk; "
                "ln -s /etc/hostname out/raus.apk; exit 3", 30, seen.append)
    assert r["rc"] == 3 and 'a "b" $(c)' in r["log"] and str(box.root / "gradle") in r["log"]
    assert Path(r["logdatei"]).exists()
    assert box.run(slug, "sleep 20", 1)["rc"] == 124
    assert [a["pfad"] for a in box.artifacts(slug)] == ["out/a.apk"]
    assert Path(box.fetch(slug, "out/a.apk", box.tmp / "dl")).read_text() == "x\n"
    for bad in ("../../x", "/etc/passwd", "out/raus.apk", "fehlt.apk", "-x"):
        with pytest.raises(Fehler):
            box.fetch(slug, bad, box.tmp / "dl")
    with pytest.raises(Fehler):
        box.run("../x", "true")


def test_cleanup_stays_inside(box):
    outside = box.tmp / "fremd"
    (outside / "wichtig").mkdir(parents=True)
    (box.root / "projekte" / "alt").mkdir(parents=True)
    (box.root / "projekte" / "alt.dateien").write_text("")
    (box.root / "projekte" / "link").symlink_to(outside)
    (box.root / "avd" / "p.avd").mkdir(parents=True)
    (box.root / "avd" / "p.ini").write_text("")
    (box.root / "gradle").mkdir()
    ids = {x["id"] for x in box.cleanup_list()}
    assert ids == {"projekte/alt", "avd/p.avd", "gradle"}
    result = box.cleanup(["projekte/alt", "avd/p.avd", "projekte/link", "projekte/..", "projekte/alt/../../..", "/etc"])
    assert [x["ok"] for x in result] == [True, True, False, False, False, False]
    assert not (box.root / "projekte" / "alt").exists() and not (box.root / "projekte" / "alt.dateien").exists()
    assert not (box.root / "avd" / "p.ini").exists() and (outside / "wichtig").exists()
    # Ein ganzer Unterordner als Symlink nach draußen: nichts wird gelöscht.
    shutil.rmtree(box.root / "projekte")
    (box.root / "projekte").symlink_to(outside)
    assert box.cleanup(["projekte/wichtig"])[0]["ok"] is False
    with pytest.raises(Fehler):
        box._delete("projekte/wichtig")
    assert (outside / "wichtig").exists()
    general = {x["id"]: x["befehl"] for x in box.cleanup_list(general=True) if x["gruppe"] == "Allgemein"}
    assert all(c.startswith("sudo ") and "volume" not in c for c in general.values())


def test_adb_actions(box):
    nasty = "a b;rm -rf / $(id) `x` 'q' \"d\" 100% %s \\ & | > < * ~ -n"
    box.text("emulator-5554", nasty)
    calls = [line.split("\0")[:-1] for line in (box.tmp / "input").read_text().splitlines()]
    assert all(c[0] == "text" and len(c) == 2 for c in calls)
    # Jeder Aufruf für sich ersetzt %s durch ein Leerzeichen, wie auf dem Gerät.
    assert "".join(c[1].replace("%s", " ") for c in calls) == nasty
    with pytest.raises(Fehler, match="U\\+00E4"):
        box.text("emulator-5554", "Bär")
    (box.tmp / "input").write_text("")
    box.tap("emulator-5554", 10, "20")
    box.swipe("emulator-5554", 1, 2, 3, 4)
    box.key("emulator-5554", "back")
    box.key("emulator-5554", 66)
    log = (box.tmp / "input").read_text()
    assert "KEYCODE_BACK" in log and "keyevent\x0066" in log and "tap\x0010\x0020" in log
    assert box.screenshot("emulator-5554") == PNG
    assert box.devices() == [dict(serial="emulator-5554", state="device", model="sdk_x")]
    for bad in (lambda: box.tap("-e", 1, 1), lambda: box.tap("a;id", 1, 1), lambda: box.launch("emulator-5554", "a;id"),
                lambda: box.key("emulator-5554", "a b"), lambda: box.avd_create("../x"),
                lambda: box.emulator_stop("R58M123"), lambda: box.install("emulator-5554", "../x.apk")):
        with pytest.raises(Fehler):
            bad()


def test_ui_simplified():
    xml = ('<?xml version="1.0"?><hierarchy><node bounds="[0,0][100,100]">'
           '<node text="OK" resource-id="a:id/ok" content-desc="" clickable="true" bounds="[10,20][30,60]"/>'
           '</node></hierarchy>UI hierchary dumped')
    assert build._simplify_ui(xml) == [dict(text="OK", id="a:id/ok", desc="", center=[20, 40], clickable=True)]
    with pytest.raises(Fehler):
        build._simplify_ui('<?xml version="1.0"?><!DOCTYPE x []><x/>')


class Answers:
    """Antwortet auf Skripte, die ein Stichwort enthalten; sonst Erfolg ohne Ausgabe."""

    def __init__(self, **answers):
        self.answers = answers

    def run(self, command, input=None, timeout=60):
        for key, (rc, out) in self.answers.items():
            if key in (input or ""):
                return ssh.Ergebnis(rc, out, "")
        return ssh.Ergebnis(0, "", "")


def test_without_kvm_license_and_sudo(box):
    box._shell = Answers(kvm=(1, ""))
    with pytest.raises(Fehler, match="/dev/kvm"):
        box.emulator_start("p")
    for value in (False, "nein", 1):
        with pytest.raises(Fehler, match="developer.android.com"):
            box.install_android(value)
    box._shell = Answers(**{"dpkg-query": (0, "openjdk-21-jdk-headless\nunzip\n"), "sudo -n": (1, "")})
    out = box.install_android(True)
    assert not out["fertig"] and out["befehle"][1] == "sudo apt-get install -y openjdk-21-jdk-headless unzip"
    box._shell = Answers(**{"/proc/meminfo": (0, "os=Ubuntu\ncores=8\nram=15.6\nfrei=10.0\nkvm=gesperrt\n"
                                                "geraet=emulator-5554 device\n")})
    info = box.check()
    assert info["cores"] == 8 and info["emulatoren"] == ["emulator-5554"] and not info["sudo"]
    assert any("usermod -aG kvm" in n for n in info["hinweise"])


def test_installed_jdk_is_not_reinstalled(box, monkeypatch):
    jvm = box.tmp / "jvm" / "java-21-openjdk-amd64" / "bin"
    jvm.mkdir(parents=True)
    (jvm / "javac").write_text("")
    (jvm / "javac").chmod(0o755)
    monkeypatch.setattr(build, "PRELUDE", build.PRELUDE.replace("/usr/lib/jvm", str(box.tmp / "jvm")))
    for name, rc in (("dpkg-query", 0), ("apt-cache", 0), ("curl", 0), ("unzip", 0), ("sudo", 1)):
        tool = box.tmp / "bin" / name
        tool.write_text(f"#!/bin/sh\necho 'install ok installed'\nexit {rc}\n")
        tool.chmod(0o755)
    monkeypatch.setattr(box, "_job", lambda *a: dict(rc=1, log="bis hierher"))
    with pytest.raises(Fehler, match="bis hierher"):  # direkt beim SDK, ohne Systempakete
        box.install_android(True)
    assert not any("apt-get install" in s for s in box._shell.scripts)


def test_cmdline_tools_from_package_list():
    xml = b"""<r><remotePackage path="cmdline-tools;latest"><archives><archive><complete>
    <checksum type="sha1">%s</checksum><url>commandlinetools-linux-1_latest.zip</url></complete>
    <host-os>linux</host-os></archive></archives></remotePackage></r>""" % (b"a" * 40)
    assert build._latest_tools(xml) == (build.ANDROID_REPO + "commandlinetools-linux-1_latest.zip", "a" * 40)
    with pytest.raises(Fehler):
        build._latest_tools(xml.replace(b"commandlinetools-linux-1_latest.zip", b"http://boese/x.zip"))


SSHD = shutil.which("sshd") or ("/usr/sbin/sshd" if os.path.exists("/usr/sbin/sshd") else None)


@pytest.fixture
def sshd(tmp_path):
    if not (SSHD and shutil.which("ssh") and shutil.which("ssh-keygen") and shutil.which("ssh-keyscan")):
        pytest.skip("sshd oder ssh fehlt")
    home, host_key = tmp_path / "home", tmp_path / "host"
    home.mkdir()
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(host_key)], check=True)
    (tmp_path / "auth").write_text(ssh.public_key() + "\n")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    (tmp_path / "sshd_config").write_text(
        f"Port {port}\nListenAddress 127.0.0.1\nHostKey {host_key}\nAuthorizedKeysFile {tmp_path}/auth\n"
        f"PidFile none\nStrictModes no\nUsePAM no\nPasswordAuthentication no\nSetEnv HOME={home}\n")
    p = subprocess.Popen([SSHD, "-D", "-e", "-f", str(tmp_path / "sshd_config")],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(50):
            with socket.socket() as s:
                if s.connect_ex(("127.0.0.1", port)) == 0:
                    break
            if p.poll() is not None:
                pytest.skip("sshd startet hier nicht")
            time.sleep(.1)
        yield port, home
    finally:
        p.terminate()
        p.wait(5)


def test_over_real_ssh(sshd, tmp_path):
    port, home = sshd
    user = pwd.getpwuid(os.getuid()).pw_name
    env = Env()
    scanned = build.scan("127.0.0.1", port, user)
    assert scanned["fingerabdruck"].startswith("SHA256:") and shlex.split(scanned["befehl"])[0] == "ssh-copy-id"
    try:
        build.add_external(env, "lokal", "127.0.0.1", user, scanned["hostkey"], port)
    except Fehler as e:
        if "kein Ubuntu" in str(e):
            pytest.skip("Testrechner ist kein Ubuntu oder Debian")
        raise
    b = build.Build(env, "lokal")
    project = tmp_path / "p"
    project.mkdir()
    (project / "datei mit leerzeichen.txt").write_text("hallo")
    slug = b.sync(project)["slug"]
    r = b.run(slug, "cat *.txt; cp *.txt aus.apk", 30)
    assert r["rc"] == 0 and "hallo" in r["log"]
    assert Path(b.fetch(slug, "aus.apk", tmp_path / "dl")).read_text() == "hallo"
    assert b.usage()["ram_total"] > 0
    assert str(home) in b.base


def test_project_files_without_git(tmp_path, monkeypatch):
    (tmp_path / "a.txt").write_text("a")
    monkeypatch.setattr(ssh.shutil, "which", lambda name: None)
    assert ssh.project_files(tmp_path) == [tmp_path / "a.txt"]

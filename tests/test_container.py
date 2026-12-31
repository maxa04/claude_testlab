"""Buildserver als Container gegen ein nachgebildetes Proxmox."""
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
from testumgebung import build, config, container, core, ssh  # noqa: E402
from testumgebung.config import Fehler  # noqa: E402

KEY = "ssh-ed25519 " + "A" * 68
TEMPLATE = "ubuntu-24.04-standard_24.04-10_amd64.tar.zst"


class Pve:
    def __init__(self):
        self.ct, self.calls, self.files, self.fail = {}, [], [], None
        self.content = {"local": "iso,vztmpl,import", "lvm": "images,rootdir"}

    def get(self, path, **p):
        return self.call("GET", path, p)

    def put(self, path, **p):
        return self.call("PUT", path, p)

    def post(self, path, **p):
        return self.call("POST", path, p)

    def delete(self, path, **p):
        return self.call("DELETE", path, p)

    def do(self, method, path, params=None, timeout=0):
        self.call(method, path, params)

    def wait(self, *a, **k):
        pass

    def call(self, method, path, p=None):
        p = dict(p or {})
        if method != "GET":
            self.calls.append((method, path, p))
            if self.fail and self.fail in path:
                raise Fehler("kaputt")
        if path == "/pools/claude-fest":
            return {"members": [dict(vmid=i, type="lxc", name=c["hostname"], status=c["status"]) for i, c in self.ct.items()]}
        if path == "/pools/claude-test":
            return {"members": []}
        if path == "/cluster/nextid":
            return 100 + len(self.ct)
        if path.endswith("/storage"):
            return [dict(storage=k, content=v) for k, v in self.content.items()]
        if path.endswith("/content"):
            return [dict(volid=v) for v in self.files]
        if path.endswith("/aplinfo"):
            if method == "POST":
                self.files.append(f"{p['storage']}:vztmpl/{p['template']}")
                return None
            return [dict(template=t) for t in (TEMPLATE.replace("-10_", "-2_"), TEMPLATE, "debian-13-standard_13.1-2_amd64.tar.zst")]
        if re.fullmatch(r"/nodes/pve/storage/\w+/status", path):
            return dict(total=1000 * core.GB, avail=900 * core.GB)
        if path == "/nodes/pve/lxc":
            self.ct[int(p["vmid"])] = dict(p, status="stopped", fw=[])
            return None
        vmid, tail = re.fullmatch(r"/nodes/pve/lxc/(\d+)(.*)", path).groups()  # nie qemu
        c = self.ct[int(vmid)]
        if tail == "/config":
            if method == "PUT":
                c.pop(p.pop("delete", ""), None)
                c.update(p)
            return c
        if tail == "/interfaces":
            return [dict(name="lo", inet="127.0.0.1/8"), dict(name="eth0", inet="10.1.1.7/24")]
        if tail == "/status/current":
            return dict(status=c["status"])
        if tail.startswith("/status/"):
            assert tail != "/status/stop" or "timeout" not in p  # Container kennen diese Angabe nicht
            c["status"] = "running" if tail.endswith(("start", "reboot")) else "stopped"
            return None
        if tail == "/firewall/rules":
            if method == "POST":
                c["fw"].insert(0, p)
            return [dict(r, pos=i) for i, r in enumerate(c["fw"])]
        if tail == "/firewall/options":
            return None
        if method == "DELETE" and not tail:
            assert c["status"] == "stopped" and not c.get("protection")
            del self.ct[int(vmid)]
            return None
        raise AssertionError((method, path))


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    config.save(tmp_path, dict(proxmox=True, host="pve", port=8006, user="claude-test@pve", disk_storage="lvm",
                               image_storage="local", bridge="vmbr0", isolate=True), "project")
    env = core.Umgebung(tmp_path, client=Pve(), node="pve")
    env.shells = []

    def run(self, cmd, input=None, timeout=60):
        env.shells.append((self.user, input))
        return ssh.Ergebnis(0, "bereit", "")

    monkeypatch.setattr(ssh.Ssh, "run", run)
    monkeypatch.setattr(container, "_terminal", lambda env, vmid, cmd, pattern: pattern.search(
        f"root@x:~# {cmd}TUA\r\n{KEY} root@x\r\n"))
    return env


def test_create(env):
    out = container.create(env, "bau")
    ct, e = env.client.ct[100], env.registry.get(100)
    assert out["art"] == "container" and ct["ostemplate"] == "local:vztmpl/" + TEMPLATE
    assert ct["unprivileged"] == 1 and ct["protection"] == 1 and ct["pool"] == core.FEST and "cmode" not in ct
    assert ct["description"] == f"testumgebung:{e['id']}" and not e["aufbau"]
    assert e["user"] == "tester" and e["hostkey"] == KEY and e["ip"] == "10.1.1.7"
    assert any(r["action"] == "DROP" for r in ct["fw"])
    assert any(user == "root" and "useradd" in (text or "") for user, text in env.shells)
    assert env.machines()[0]["typ"] == "lxc" and env.machines()[0]["eigene"]
    for action in (env.delete, env.console, lambda r: env.launch(r, "xterm")):
        with pytest.raises(Fehler):
            action("cb-bau-01")
    assert 100 in env.client.ct
    assert build.remove(env, "bau")["admin_befehl"] == "pct set 100 --protection 0 && pct destroy 100"
    assert env.adopt(100)["typ"] == "lxc" and env.registry.get("bau", "buildserver")["typ"] == "lxc"


def test_resume_and_delete_half_finished(env, monkeypatch):
    env.client.fail = "/status/start"
    with pytest.raises(Fehler, match="kaputt"):
        container.create(env, "bau")
    assert env.registry.get(100)["aufbau"] == "einrichten"
    env.client.fail = None
    container.create(env, "bau")
    assert len([c for c in env.client.calls if c[1] == "/nodes/pve/lxc"]) == 1
    with pytest.raises(Fehler, match="schon fertig"):
        container.create(env, "bau")
    env.client.fail = "/status/start"
    with pytest.raises(Fehler, match="kaputt"):
        container.create(env, "zwei")
    env.client.fail = None
    env.power(101, "start")
    env.delete(101)
    assert list(env.client.ct) == [100] and not env.registry.get("zwei", "buildserver")


def test_missing_requirements(env):
    env.client.content["lvm"] = "images"
    with pytest.raises(Fehler, match="nimmt noch keine Container auf"):
        container.create(env, "bau")
    env.client.content.update(lvm="images,rootdir", local="iso")
    with pytest.raises(Fehler, match="Container-Template"):
        container.create(env, "bau")
    with pytest.raises(Fehler, match="pveam update"):
        env.client.content["local"] = "iso,vztmpl"
        container.create(env, "bau", release="26.04")
    assert not env.client.ct and not env.registry.all() and not env.registry.all("buildserver")


def test_number_taken_by_other_kind(env):
    """Eine VM-Nummer, die jetzt einem fremden Container gehört, wird nie angefasst."""
    env.registry.put(100, env.new_entry("cb-alt-01", core.FEST, "bau", "linux", aufbau="klonen"))
    env.client.ct[100] = dict(hostname="cb-alt-01", status="stopped", description="fremd")
    with pytest.raises(Fehler, match="gehört nicht mehr"):
        env.delete(100)
    assert not env.machines()[0]["eigene"] and 100 in env.client.ct


def test_no_emulator(env):
    container.create(env, "bau")
    b = build.Build(env, "bau")
    for action in (lambda: b.avd_create("x"), lambda: b.emulator_start("x")):
        with pytest.raises(Fehler, match="nur kompilieren"):
            action()

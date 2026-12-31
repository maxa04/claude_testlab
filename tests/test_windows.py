import itertools
import shutil
import subprocess
import sys
import types
import xml.dom.minidom
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
from testumgebung import core, ssh, windows  # noqa: E402
from testumgebung.config import Fehler  # noqa: E402

WIN, VIO = "local:iso/Win11_25H2_German_x64.iso", "local:iso/virtio-win-0.1.285.iso"
KEY, PW = "ssh-ed25519 AAAAC3Nz test'key", 'Tu1!<&>"\'x'
ENTRY = dict(id="0123456789abcdef", name="cv-win-01")


class Client:
    """Gerade so viel Proxmox, wie die Windows-Vorlage braucht."""

    def __init__(self):
        self.calls, self.vms, self.state, self.files = [], {}, "stopped", {}
        self.isos = [WIN, VIO, "local:iso/ubuntu.iso", "local:iso/testumgebung-abc.iso"]

    def get(self, path, **params):
        if path.endswith("/content"):
            return [dict(volid=v) for v in self.isos]
        if path.endswith("/storage"):
            return [dict(storage="local", content="iso,vztmpl", type="dir"),
                    dict(storage="local-lvm", content="images", type="lvmthin")]
        if path.endswith("/status") and "/storage/" in path:
            return dict(total=1000 * core.GB, avail=900 * core.GB)
        if path == "/cluster/nextid":
            return 900
        if path.startswith("/pools/"):
            return dict(members=[dict(vmid=i, name=c["name"]) for i, c in self.vms.items()
                                 if c["pool"] == path.split("/")[-1]])
        if path.endswith("/config"):
            return dict(self.vms[900])
        if path.endswith("/status/current"):
            return dict(status=self.state)
        if path.endswith("/agent/file-read"):
            name = params["file"].split("\\")[-1]
            if name not in self.files:
                raise Fehler("Agent läuft nicht")
            value = self.files[name]
            return dict(content=value.pop(0) if isinstance(value, list) else value)
        raise AssertionError(path)

    def post(self, path, **params):
        self.calls.append(("POST", path, params))
        if path.endswith("/qemu"):
            self.vms[params["vmid"]] = dict(params)

    def put(self, path, **params):
        self.calls.append(("PUT", path, params))
        for k in str(params.get("delete", "")).split(","):
            self.vms[900].pop(k, None)

    def delete(self, path, **params):
        self.calls.append(("DELETE", path, params))

    def call(self, method, path, params=None, timeout=30):
        self.calls.append((method, path, params))
        self.state = "running" if path.endswith("start") else "stopped"

    def do(self, method, path, params=None, timeout=0):
        if "/status/" in path:
            self.call(method, path, params)
        else:
            getattr(self, method.lower())(path, **(params or {}))

    def wait(self, *a, **k):
        pass


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    clock = itertools.count(step=5)
    monkeypatch.setattr(windows, "time", types.SimpleNamespace(monotonic=lambda: next(clock), sleep=lambda s: None))
    monkeypatch.setattr(ssh, "public_key", lambda: KEY)
    client = Client()
    env = core.Umgebung(tmp_path, client=client, node="pve")
    env.cfg.update(disk_storage="local-lvm", image_storage="local", bridge="vmbr0", node_audit=False, isolate=False)
    env.keys, env.commands, env.listed = [], [], []

    class Console:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def key(self, k):
            env.keys.append(k)

        def screenshot(self):
            return b"png", 1, 1

    class Shell:
        def wait(self, *a):
            pass

        def ok(self, command, *a, **k):
            env.commands.append(command)
            client.state = "stopped"  # Sysprep schaltet aus

    env.console = lambda vmid: Console()
    env.ssh = lambda *a, **k: Shell()
    env.make_iso = lambda files, label, progress: (env.listed.append((files, label)), "local:iso/testumgebung-1.iso")[1]
    env._probe_and_list = lambda vmid, progress: dict(vmid=int(vmid), stage=env.registry.get(vmid)["aufbau"])
    return env


def parse(text):
    return xml.dom.minidom.parseString(text.encode())


def values(doc, tag):
    return [n.firstChild.data for n in doc.getElementsByTagName(tag)]


def test_answer_files():
    files = windows.answer_files(ENTRY, KEY, PW, "en-US", "Windows 11 Pro")
    first, clone = parse(files["autounattend.xml"]), parse(files["klon.xml"])
    for doc in (first, clone):
        assert PW in values(doc, "Value")  # richtig maskiert und wieder lesbar
        assert set(values(doc, "InputLocale")) == {"0407:00000407"}
        assert values(doc, "HideOnlineAccountScreens") == ["true"] and values(doc, "ProtectYourPC") == ["3"]
        assert "true" in values(doc, "PreventDeviceEncryption")
        assert values(doc, "Username") == ["tester"] and values(doc, "Name") == ["tester"]
    paths = values(first, "Path")
    assert r"E:\vioscsi\w11\amd64" in paths and r"Z:\NetKVM\w11\amd64" in paths and r"D:\viostor\w11\amd64" in paths
    assert values(first, "Type") == ["EFI", "MSR", "Primary"] and values(first, "WillWipeDisk") == ["true"]
    assert values(first, "Key") == ["/IMAGE/NAME", windows.EDITIONS["Windows 11 Pro"]]
    assert "Windows 11 Pro" in values(first, "Value") and set(values(first, "UILanguage")) == {"en-US"}
    assert windows.LABEL in values(first, "CommandLine")[0] and len(values(first, "CommandLine")[0]) <= 1024
    assert values(clone, "ComputerName") == ["*"] and "klon.ps1" in values(clone, "CommandLine")[0]


def test_scripts():
    files = windows.answer_files(ENTRY, KEY, PW)
    scripts = {k: v for k, v in files.items() if k.endswith(".ps1")}
    assert "test''key" in scripts["setup.ps1"] and "@@" not in scripts["setup.ps1"]
    for name, text in scripts.items():
        assert text.isascii(), name  # PowerShell 5.1 liest Dateien ohne BOM nicht als UTF-8
        assert PW not in text
    assert "/generalize /oobe /shutdown /mode:vm" in scripts["sysprep.ps1"]
    assert r"ssh_host_*" in scripts["sysprep.ps1"]
    assert "OpenStandardInput" in scripts["tu-start.ps1"] and "Interactive" in scripts["tu-start.ps1"]


@pytest.mark.skipif(not shutil.which("pwsh"), reason="pwsh fehlt")
def test_scripts_parse(tmp_path):
    for name, text in windows.answer_files(ENTRY, KEY, PW).items():
        if name.endswith(".ps1"):
            (tmp_path / name).write_text(text)
    check = ("$n=0; Get-ChildItem *.ps1 | % { $e=$null; $null=[System.Management.Automation.Language.Parser]::"
             "ParseFile($_.FullName,[ref]$null,[ref]$e); $n+=$e.Count; $e }; exit $n")
    r = subprocess.run(["pwsh", "-NoProfile", "-Command", check], cwd=tmp_path, capture_output=True, text=True)
    assert r.returncode == 0, r.stdout


def test_list_isos(env):
    assert windows.list_isos(env) == dict(windows=[WIN], virtio=[VIO])


@pytest.mark.parametrize("iso,virtio", [("local:iso/fehlt.iso", VIO), (WIN, "local:iso/ubuntu.iso"),
                                        (VIO, VIO), ("local:iso/testumgebung-abc.iso", VIO)])
def test_refuses_iso(env, iso, virtio):
    with pytest.raises(Fehler, match="Zur Auswahl: local:iso/"):
        windows.create_template(env, "win", iso, virtio)
    assert not env.client.calls and not env.registry.all()


def test_refuses_edition(env):
    with pytest.raises(Fehler, match="Edition"):
        windows.create_template(env, "win", WIN, VIO, edition="Windows 11 Home")


def test_create(env):
    env.client.files = {"stand.txt": "OpenSSH Server", "ergebnis.txt": ["", "ok"]}
    seen = []
    result = windows.create_template(env, "win", WIN, VIO, progress=seen.append)
    p = next(c[2] for c in env.client.calls if c[1].endswith("/qemu"))
    assert (p["ostype"], p["bios"], p["machine"], p["vga"], p["pool"]) == ("win11", "ovmf", "q35", "std", "claude-fest")
    assert p["efidisk0"] == "local-lvm:1,efitype=4m,pre-enrolled-keys=1"
    assert p["tpmstate0"] == "local-lvm:1,version=v2.0" and p["scsi0"].startswith("local-lvm:80,")
    assert p["scsihw"] == "virtio-scsi-single" and p["boot"] == "order=scsi0;ide2"
    assert p["ide2"] == WIN + ",media=cdrom" and p["sata0"].startswith("local:iso/testumgebung-")
    assert p["description"].endswith(":im-aufbau")
    assert env.listed[0][1] == windows.LABEL and "enter" in env.keys
    assert any("tu-sysprep" in c for c in env.commands)
    assert ("PUT", "/nodes/pve/qemu/900/config", dict(boot="order=scsi0", delete="ide0,ide2,sata0")) in env.client.calls
    assert any(c[0] == "DELETE" and "testumgebung-1.iso" in c[1] for c in env.client.calls)
    assert any(c[1].endswith("/template") for c in env.client.calls)
    assert result == dict(vmid=900, stage="probelauf")
    assert any("OpenSSH" in s for s in seen)


def building(env, stage, state="stopped"):
    entry = env.new_entry("cv-win-01", "claude-fest", "vorlage", "windows", aufbau=stage)
    env.client.vms[900] = dict(name=entry["name"], pool="claude-fest", sata0="local:iso/testumgebung-1.iso,media=cdrom",
                               description=core._marker(entry["id"], True))
    env.client.state = state
    env.registry.put(900, entry)


def actions(env):
    return [c[1].split("/")[-1] for c in env.client.calls if "/status/" in c[1]]


def test_resume_running_install_is_not_disturbed(env):
    building(env, "installieren", "running")
    env.client.files = {"ergebnis.txt": "ok"}
    windows.finish(env, 900)
    assert not actions(env) and not env.keys


def test_resume_before_boot_key_restarts(env):
    building(env, "erstellen", "running")
    env.client.files = {"ergebnis.txt": "ok"}
    windows.finish(env, 900)
    assert actions(env)[:2] == ["stop", "start"] and env.keys


def test_resume_after_sysprep(env):
    building(env, "sysprep")
    assert windows.finish(env, 900)["stage"] == "probelauf"
    assert not env.commands and not actions(env)


def test_resume_probe_only(env):
    building(env, "probelauf")
    windows.finish(env, 900)
    assert not env.client.calls


def test_setup_error_keeps_stage(env):
    building(env, "installieren", "running")
    env.client.files = {"ergebnis.txt": "fehler: KEIN-OPENSSH"}
    with pytest.raises(Fehler, match="KEIN-OPENSSH"):
        windows.finish(env, 900)
    assert env.registry.get(900)["aufbau"] == "installieren"


def test_sysprep_error_allows_retry(env):
    building(env, "sysprep", "running")
    env.client.files = {"sysprep.txt": "fehler: Appx"}
    with pytest.raises(Fehler, match="Appx"):
        windows.finish(env, 900)
    assert env.registry.get(900)["aufbau"] == "verallgemeinern"


def test_stall(env):
    building(env, "installieren", "running")
    with pytest.raises(Fehler, match="Konsole"):
        windows.finish(env, 900)


def test_refuses_foreign_vm(env):
    building(env, "installieren")
    env.client.vms[900]["description"] = "von Hand"
    with pytest.raises(Fehler, match="nicht mehr"):
        windows.finish(env, 900)
    assert not env.client.calls
    with pytest.raises(Fehler, match="Verzeichnis"):
        windows.finish(env, 901)


def test_launch():
    class Shell:
        rc = 0

        def run(self, command):
            return self

        def ok(self, command, input, timeout):
            self.got = command, input
            return "C:\\testumgebung\\logs\\a.log\r\n"

    shell, command = Shell(), '"C:\\Program Files\\x.exe" --name "ä b" & echo %CD%'
    assert windows.launch(shell, command) == r"C:\testumgebung\logs\a.log"
    assert shell.got[1] == command and command not in shell.got[0]
    shell.rc = 1
    with pytest.raises(Fehler, match="Plugin erstellt"):
        windows.launch(shell, command)

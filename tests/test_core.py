"""Kern gegen ein nachgebildetes Proxmox im Speicher. Schwerpunkt: Was darf gelöscht werden?"""
import io, json, re, sys, time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
from testumgebung import config, core, mcp, proxmox, report, rights, sizing, ssh  # noqa: E402
from testumgebung.config import Fehler  # noqa: E402

G = 1024 ** 3
KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAItest"


class Pve:
    """Nur so viel Proxmox, wie der Kern benutzt."""

    def __init__(self):
        self.vms, self.calls, self.snap, self.linked = {}, [], True, True
        self.cores, self.mem, self.disk = 32, (128 * G, 100 * G), (1000 * G, 800 * G)
        self.release, self.lag = "9.3.1", False

    def add(self, vmid, name, pool, description="", template=0, status="stopped", **c):
        self.vms[int(vmid)] = dict(name=name, pool=pool, template=template, status=status, snaps=[], fw=[],
                                   config=dict(description=description, cores=2, memory="2048", **c))

    def wait(self, *a, **k): pass

    def do(self, method, path, params=None, timeout=0): self.wait(self.call(method, path, dict(params or {})))

    def upload(self, node, store, content, path, filename, sha=None, progress=None): return f"{store}:{content}/{filename}"

    def get(self, path, **p): return self.call("GET", path, p)
    def post(self, path, **p): return self.call("POST", path, p)
    def put(self, path, **p): return self.call("PUT", path, p)
    def delete(self, path, **p): return self.call("DELETE", path, p)

    def call(self, method, path, p=None, timeout=0):
        p = p or {}
        if method != "GET": self.calls.append((method, path, p))
        if path == "/version": return {"version": self.release}
        if path == "/nodes": return [{"node": "pve"}]
        if path == "/cluster/nextid": return str(next(i for i in range(100, 999) if i not in self.vms))
        if path.endswith("/status") and path.count("/") == 3:
            return {"cpuinfo": {"cpus": self.cores}, "memory": {"total": self.mem[0], "free": self.mem[1]}, "cpu": .1}
        if re.fullmatch(r"/nodes/pve/storage/\S+/status", path): return {"total": self.disk[0], "avail": self.disk[1]}
        if path == "/nodes/pve/storage": return [{"storage": "fest", "type": "dir"}, {"storage": "bilder", "type": "dir"}]
        if "/content" in path: return [{"volid": f"bilder:{p['content']}/testumgebung-x.iso", "size": G}] if p["content"] == "iso" else []
        if m := re.fullmatch(r"/pools/(\S+)", path):
            return {"members": [dict(vmid=i, name=v["name"] if not self.lag else f"VM {i}", status=v["status"], template=v["template"], maxmem=2 * G,
                                     maxcpu=v["config"]["cores"], maxdisk=30 * G) for i, v in self.vms.items() if v["pool"] == m[1]]}
        if path == "/nodes/pve/qemu":
            self.add(p["vmid"], p["name"], p["pool"], p["description"]); self.vms[p["vmid"]]["config"].update(p); return "UPID:x"
        vmid, tail = re.fullmatch(r"/nodes/pve/qemu/(\d+)(.*)", path).groups()
        vm = self.vms[int(vmid)]
        if method == "DELETE" and not tail:
            assert vm["status"] == "stopped" and not vm["config"].get("protection")
            del self.vms[int(vmid)]; return
        if tail == "/config":
            if method == "GET": return dict(vm["config"], template=vm["template"], name=vm["name"])
            for k in str(p.pop("delete", "")).split(","): vm["config"].pop(k, None)
            vm["config"].update(p); vm["name"] = p.get("name", vm["name"]); return
        if tail == "/clone":
            # Proxmox kopiert alles außer „template“, auch den Löschschutz.
            self.add(p["newid"], p["name"], p["pool"]); new = self.vms[p["newid"]]
            new["config"] = {**vm["config"], "description": p["description"]}; new["fw"] = list(vm["fw"]); return
        if tail == "/feature": return {"hasFeature": self.linked if p["feature"] == "clone" else self.snap}
        if tail == "/template": vm["template"] = 1; return
        if tail == "/status/current": return {"status": vm["status"]}
        if tail.startswith("/status/"): vm["status"] = "running" if tail[8:] in ("start", "reboot") else "stopped"; return
        if tail == "/snapshot":
            if method == "POST": vm["snaps"].append(dict(name=p["snapname"], snaptime=time.time(), description=p.get("description", ""))); return
            return [*vm["snaps"], {"name": "current"}]
        if tail.endswith("/rollback"): return
        if tail.startswith("/snapshot/"): vm["snaps"] = [s for s in vm["snaps"] if s["name"] != tail[10:]]; return
        if tail.endswith("network-get-interfaces"):
            return {"result": [{"name": "lo", "ip-addresses": [{"ip-address": "127.0.0.1", "ip-address-type": "ipv4"}]},
                               {"name": "eth0", "ip-addresses": [{"ip-address": "10.1.1.5", "ip-address-type": "ipv4"}]}]}
        if tail.endswith("file-read"): return {"content": KEY + " root@vm\n"}
        if tail == "/firewall/rules":
            if method == "POST": vm["fw"].insert(0, p)
            return [dict(r, pos=i) for i, r in enumerate(vm["fw"])]
        if tail.startswith("/firewall") or tail == "/resize": return
        raise AssertionError((method, path))


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg")); monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("TESTUMGEBUNG_KEIN_SCHLUESSELBUND", "1"); monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    (tmp_path / "proj").mkdir()
    config._write(config.user_dir() / "config.json", dict(
        proxmox=True, host="pve", port=8006, user="claude-test@pve", disk_storage="fest", image_storage="bilder",
        bridge="vmbr0", node="pve", node_audit=True, isolate=True, max_vms=2, ttl_hours=24))

    def run(self, cmd, input=None, timeout=60):
        return ssh.Ergebnis(0, "ok" if "ergebnis" in cmd else "bereit", "")
    monkeypatch.setattr(ssh.Ssh, "run", run)
    img = tmp_path / "noble-abc.qcow2"; img.write_bytes(b"x")
    monkeypatch.setattr(core.Umgebung, "ubuntu_image", lambda *a: (img, "00"))
    monkeypatch.setattr(core.Umgebung, "make_iso", lambda self, files, label, progress=None: "bilder:iso/s.iso")

    class Screen:
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def screenshot(self): return b"", 1, 1
        def close(self): pass
    monkeypatch.setattr(core.Umgebung, "console", lambda self, ref: Screen())
    return core.Umgebung(tmp_path / "proj", client=Pve())


@pytest.fixture
def ready(env):
    return env, env.create_linux_template("ubuntu", "linux-ui")


def test_template(ready):
    env, t = ready
    vm = env.client.vms[t["vmid"]]
    assert t["name"] == "cv-ubuntu-01" and vm["pool"] == "claude-fest" and vm["template"] and vm["config"]["protection"] == 1
    assert ":im-aufbau" not in vm["config"]["description"] and not t["aufbau"]
    assert "ide3" not in vm["config"] and vm["config"]["ide2"] == "fest:cloudinit"
    assert len(env.client.vms) == 1, "Probeklon ist wieder weg"
    for net in (core.PRIVAT[0], "fc00::/7"):
        rules = [r for r in vm["fw"] if net in str(r.get("dest"))]
        assert [r["action"] for r in rules] == ["ACCEPT", "ACCEPT", "DROP"], "DNS vor der Sperre"


def test_start_limits_and_reset(ready):
    env, t = ready
    a = env.start(t["vmid"])
    assert a["name"] == "ct-ubuntu-01" and a["ip"] == "10.1.1.5" and a["snapshot"] and a["ablauf"] > time.time() + 86000
    b = env.start("cv-ubuntu-01")
    with pytest.raises(Fehler, match="höchstens 2"): env.start(t["vmid"])
    assert env.reset(a["vmid"])["vmid"] == a["vmid"]
    env.registry.update(b["vmid"], snapshot=False)
    assert env.reset(b["name"], reclone=True)["name"].startswith("ct-ubuntu-")
    assert len([v for v in env.client.vms.values() if v["pool"] == "claude-test"]) == 2


def test_capacity(ready):
    env, t = ready
    env.client.cores = 1
    with pytest.raises(Fehler, match="Kerne"): env.start(t["vmid"])
    env.client.cores, env.client.mem = 32, (64 * G, 13 * G)
    with pytest.raises(Fehler, match="RAM"): env.start(t["vmid"])
    env.client.mem, env.client.disk = (64 * G, 60 * G), (100 * G, 21 * G)
    with pytest.raises(Fehler, match="Speicherplatz"): env.start(t["vmid"])


def test_never_deletes_templates(ready):
    env, t = ready
    with pytest.raises(Fehler, match="nie gelöscht"): env.delete(t["vmid"])
    env.registry.update(t["vmid"], aufbau="einrichten")  # nur das lokale Verzeichnis behauptet „im Aufbau“
    with pytest.raises(Fehler, match="nie gelöscht"): env.delete(t["vmid"])
    env.registry.update(t["vmid"], art="test", pool="claude-test")
    with pytest.raises(Fehler, match="liegt nicht mehr"): env.delete(t["vmid"])
    assert t["vmid"] in env.client.vms


@pytest.mark.parametrize("change", [dict(name="web"), dict(pool="claude-fest"), dict(config=dict(cores=2, description="")),
                                    dict(config=dict(cores=2, description="testumgebung:0000000000000000"))])
def test_reused_number_is_safe(ready, change):
    env, t = ready
    a = env.start(t["vmid"])
    env.client.vms[a["vmid"]].update(change)
    for action in (env.delete, env.reset, env.ssh, lambda v: env.power(v, "stop")):
        with pytest.raises(Fehler): action(a["vmid"])
    env.cleanup([f"vm:{a['vmid']}:{a['id']}"])
    assert a["vmid"] in env.client.vms


def test_foreign_vm(env):
    env.client.add(500, "ct-fremd-01", "claude-test", "wichtig")
    with pytest.raises(Fehler, match="nicht im Verzeichnis"): env.delete(500)
    assert not env.cleanup_list()["eintraege"] and not env.adoptable()
    with pytest.raises(Fehler): env.adopt(500)
    assert not env.cleanup(["vm:500"])[0]["ok"] and 500 in env.client.vms


def test_cleanup(ready):
    env, t = ready
    a, b = env.start(t["vmid"]), env.start(t["vmid"])
    env.registry.update(b["vmid"], ablauf=1)
    env.snapshot_failure(a["vmid"], "kaputt")
    listing = env.cleanup_list()
    ids = [x["id"] for x in listing["eintraege"]]
    assert ids[0] == f"vm:{b['vmid']}:{b['id']}" and not any(f"vm:{t['vmid']}:" in i for i in ids) and listing["dateien_nur_admin"]
    snap = next(i for i in ids if i.startswith("snapshot:"))
    assert all(x["ok"] for x in env.cleanup([snap, f"vm:{b['vmid']}:{b['id']}"]))
    assert a["vmid"] in env.client.vms and b["vmid"] not in env.client.vms
    assert [s["name"] for s in env.client.vms[a["vmid"]]["snaps"]] == ["start"]
    assert not env.cleanup([f"snapshot:{a['vmid']}:{a['id']}:start"])[0]["ok"], "Start-Snapshot steht nicht zur Auswahl"


def test_adopt(ready):
    env, t = ready
    a = env.start(t["vmid"])
    (config.user_dir() / "verzeichnis.json").unlink()
    assert {x["vmid"] for x in env.adoptable()} == {a["vmid"], t["vmid"]}
    env.adopt(a["vmid"]); env.adopt(t["vmid"])
    assert env.delete(a["vmid"]) == a["name"]
    with pytest.raises(Fehler): env.delete(t["vmid"])


def test_refresh(ready):
    env, t = ready
    new = env.refresh_template(t["vmid"])
    assert new["name"] == "cv-ubuntu-02" and env.registry.get(t["vmid"])["ersetzt_durch"] == new["vmid"]


def test_failed_build_can_be_removed(env, monkeypatch):
    monkeypatch.setattr(ssh.Ssh, "run", lambda self, cmd, *a, **k: ssh.Ergebnis(0, "fehler" if "ergebnis" in cmd else "bereit", ""))
    with pytest.raises(Fehler, match="fehlgeschlagen"): env.create_linux_template("kaputt", "dienst")
    item = env.cleanup_list()["eintraege"][0]
    assert item["gruppe"] == "Halbfertige VM" and env.cleanup([item["id"]])[0]["ok"] and not env.client.vms


def test_proxmox8(env):
    env.client.release = "8.4.1"
    with pytest.raises(Fehler, match="Rohfassung"): env.create_linux_template("alt", "dienst")
    env.client.add(105, "cv-rohfassung", "claude-fest")
    assert env.create_linux_template("alt", "dienst", base_vmid=105)["vmid"] == 105
    env.client.add(106, "web", "claude-fest")
    with pytest.raises(Fehler, match="keine Rohfassung"): env.create_linux_template("alt", "dienst", base_vmid=106)


def test_seed_is_valid(env):
    e = env.new_entry("cv-x-01", "claude-fest", "vorlage", "linux", desktop=True)
    data = json.loads(env._seed(e, ["htop"])["user-data"].split("\n", 1)[1])
    assert data["users"][0]["name"] == "tester" and "htop" in data["write_files"][0]["content"]


def test_sizing():
    r = sizing.recommend("android", dict(cores=64, ram_free=200, ram_total=256, disk_free=900, disk_total=1000), emulators=3)
    assert (r["cores"], r["ram"], r["disk"], r["passt"]) == (12, 32, 180, True)
    r = sizing.recommend("windows-ui", dict(cores=4, ram_free=12, ram_total=16, disk_free=500, disk_total=1000), parallel=2)
    assert r["ram"] == 4 and r["cores"] == 2 and r["passt"]
    assert not sizing.recommend("windows-ui", dict(cores=4, ram_free=5, ram_total=16, disk_free=500, disk_total=1000))["passt"]
    assert len(sizing.recommend("dienst")["hinweise"]) == 3


def test_report(env):
    png = report.keep_image(b"\x89PNG")
    steps = [dict(id="a", titel="A", ergebnis="bestanden", bild=png), dict(id="b", titel="B|x", ergebnis="fehlgeschlagen", notiz="n")]
    first = report.save(env.project, "T", "m", steps); time.sleep(1.1)
    steps[1]["ergebnis"] = "bestanden"
    assert first["fehlgeschlagen"] == 1 and report.save(env.project, "T", "m", steps)["geaendert"] == ["B|x"]
    steps[0]["bild"] = "../../x.png"
    with pytest.raises(Fehler): report.save(env.project, "T", "m", steps)


def rpc(env, tool, /, **args):
    s = mcp.Server(env.project, io.StringIO()); s.ctx._env = env
    s.handle(dict(id=1, method="tools/call", params=dict(name=tool, arguments=args)))
    r = json.loads(s.out.getvalue())
    return r.get("result", r), "isError" in r.get("result", {})


def test_mcp(ready):
    env, t = ready
    specs = {n: s for n, (s, _) in mcp.TOOLS.items()}
    ask = {n for n, s in specs.items() if s.get("_meta", {}).get("anthropic/requiresUserInteraction") is True}
    assert ask == {"maschine_loeschen", "aufraeumen", "buildserver_aufraeumen", "vorlage_austragen",
                   "buildserver_austragen", "android_einrichten"}
    a = env.start(t["vmid"])
    r, bad = rpc(env, "maschine_loeschen", name="ct-falsch-01", vm_nummer=a["vmid"])
    assert bad and a["vmid"] in env.client.vms
    _, bad = rpc(env, "aufraeumen", eintraege=[dict(id=f"vm:{a['vmid']}:{a['id']}", name="harmlos")])
    assert bad and a["vmid"] in env.client.vms
    for args in (dict(maschine=5), dict(), dict(maschine="x", quatsch=1), dict(maschine="x", aktionen=[dict(klick=["a", 1])])):
        assert rpc(env, "bildschirm", **args)[1]
    assert rpc(env, "datei_holen", maschine=a["name"], datei="/etc/passwd", ziel="../../x")[1]
    assert not rpc(env, "maschine_loeschen", name=a["name"], vm_nummer=a["vmid"])[1] and a["vmid"] not in env.client.vms


def test_project_files(tmp_path):
    for n in ("a.py", "node_modules/x.js", ".git/config", "sub/b.txt"):
        (tmp_path / n).parent.mkdir(exist_ok=True, parents=True); (tmp_path / n).write_text("x")
    assert [str(p.relative_to(tmp_path)) for p in ssh.project_files(tmp_path)] == ["a.py", "sub/b.txt"]


def test_rights_cover_new_scripts():
    cfg = dict(user="claude-test@pve", disk_storage="fest")
    import subprocess
    for text in (rights.image_script(cfg), rights.share_template_script(cfg, 900)):
        assert max(map(len, text.splitlines())) < 80
        assert subprocess.run(["bash", "-n"], input=text, text=True).returncode == 0


# ---------- Funde aus der Prüfung ----------
def test_clone_protection(ready):
    env, t = ready
    a = env.start(t["vmid"])
    assert env.client.vms[a["vmid"]]["config"]["protection"] == 0
    assert any("sshkeys" in p for m, path, p in env.client.calls if path.endswith(f"/{a['vmid']}/config"))
    env.client.vms[a["vmid"]]["config"]["protection"] = 1  # vom Nutzer gesetzt
    with pytest.raises(Fehler, match="Löschschutz"):
        env.delete(a["vmid"])
    assert a["vmid"] in env.client.vms


def test_reset_never_loses_the_machine(ready):
    env, t = ready
    env.client.snap = False
    a = env.start(t["vmid"])
    with pytest.raises(Fehler, match="keinen Start-Snapshot"):
        env.reset(a["vmid"])
    env.forget_template(t["vmid"])
    with pytest.raises(Fehler, match="nichts geändert"):
        env.reset(a["vmid"], reclone=True)
    env.registry.remove(a["vmid"])
    env.adopt(a["vmid"])
    with pytest.raises(Fehler, match="nichts geändert"):
        env.reset(a["vmid"], reclone=True)
    assert a["vmid"] in env.client.vms


def test_cleanup_reused_number(ready):
    env, t = ready
    a = env.start(t["vmid"], "alt")
    old = f"vm:{a['vmid']}:{a['id']}"
    env.delete(a["vmid"])
    b = env.start(t["vmid"], "wichtig")
    assert b["vmid"] == a["vmid"] and not env.cleanup([old])[0]["ok"] and b["vmid"] in env.client.vms


def test_parallel_numbers_and_lock(ready):
    import threading
    env, t = ready
    out = []
    ts = [threading.Thread(target=lambda n=n: out.append(env.start(t["vmid"], n))) for n in ("eins", "zwei")]
    [x.start() for x in ts]; [x.join() for x in ts]
    assert len({x["name"] for x in out}) == len({x["vmid"] for x in out}) == 2 and all(env.registry.get(x["vmid"]) for x in out)
    entered, leave = threading.Event(), threading.Event()

    def work():
        with env.hold(out[0]):
            entered.set(); leave.wait(10)
    w = threading.Thread(target=work); w.start(); entered.wait(5)
    try:
        assert next(m for m in env.machines() if m["vmid"] == out[0]["vmid"])["in_arbeit"]
        with pytest.raises(Fehler, match="gerade schon bearbeitet"):
            env.delete(out[0]["vmid"])
    finally:
        leave.set(); w.join()
    env.delete(out[0]["vmid"])


def test_resume_every_stage(ready, monkeypatch):
    env, t = ready
    with pytest.raises(Fehler, match="Aufbau"):
        env.registry.update(t["vmid"], aufbau="einrichten") and env.forget_template(t["vmid"])
    env.registry.update(t["vmid"], aufbau=None)
    monkeypatch.setattr(core.Umgebung, "generalize", lambda *a: (_ for _ in ()).throw(Fehler("Abbruch")))
    with pytest.raises(Fehler, match="Abbruch"):
        env.refresh_template(t["vmid"])
    vmid = next(int(k) for k, e in env.registry.all().items() if e.get("aufbau"))
    for stage in ("erstellen", "auffrischen"):
        env.registry.update(vmid, aufbau=stage)
        with pytest.raises(Fehler, match="Abbruch"):
            env.finish_template(vmid)
        assert env.registry.get(vmid)["aufbau"] == "verallgemeinern"
    env.delete(vmid)  # halbfertig, trotz geerbtem Schutz löschbar
    assert vmid not in env.client.vms and t["vmid"] in env.client.vms


def test_resume_resizes(env, monkeypatch):
    real = core.Umgebung.grow
    monkeypatch.setattr(core.Umgebung, "grow", lambda *a: (_ for _ in ()).throw(Fehler("weg")))
    with pytest.raises(Fehler):
        env.create_linux_template("x", "dienst")
    monkeypatch.setattr(core.Umgebung, "grow", real)
    env.client.calls.clear()
    env.finish_template("cv-x-01")
    assert any(p.endswith("/resize") for _, p, _ in env.client.calls)


def test_adopt_buildserver(env):
    env.client.add(120, "cb-werk-01", "claude-fest", "testumgebung:" + "a" * 16)
    assert env.adopt(120)["art"] == "bau" and env.registry.get("werk", "buildserver")["vmid"] == 120
    with pytest.raises(Fehler, match="nie gelöscht"):
        env.delete(120)


def test_isolation_needs_an_answer(ready, monkeypatch):
    env, t = ready
    a = env.start(t["vmid"])
    monkeypatch.setattr(ssh.Ssh, "run", lambda *a, **k: ssh.Ergebnis(255, "", "keine Verbindung"))
    with pytest.raises(Fehler, match="nicht geprüft"):
        env.isolation_works(a["vmid"])


def test_get_replaces_symlink(tmp_path, monkeypatch):
    import subprocess
    victim, link = tmp_path / "bashrc", tmp_path / "app.apk"
    victim.write_text("alt"); link.symlink_to(victim)
    monkeypatch.setattr(ssh.Ssh, "_args", lambda self, *a: ["sh", "-c"])
    src = tmp_path / "quelle"; src.write_text("neu")
    ssh.Ssh("h", "u", KEY).get(str(src), link)
    assert victim.read_text() == "alt" and link.read_text() == "neu" and not link.is_symlink()


def test_mcp_fits_build(env, monkeypatch):
    """Jedes Buildserver-Werkzeug ruft Build mit passenden Argumenten auf."""
    from unittest.mock import create_autospec
    from testumgebung import build
    b = create_autospec(build.Build, instance=True)
    b.sync.return_value, b.run.return_value, b.artifacts.return_value = dict(slug="p-1"), dict(rc=0), []
    b.screenshot.return_value, b.ui.return_value, b.text.return_value = b"\x89PNG", [], None
    b.logcat.return_value, b.install.return_value, b.fetch.return_value = "log", {}, "x"
    b.cleanup_list.return_value, b.cleanup.return_value = [dict(id="x", name="X")], []
    for m in ("check", "devices", "avd_create", "emulator_start", "install_android"): getattr(b, m).return_value = {}
    monkeypatch.setattr(mcp.Ctx, "build", lambda self, name: b)
    acts = [dict(tippen=[1, 2]), dict(wischen=[1, 2, 3, 4, 300]), dict(text="a"), dict(taste="back")]
    calls = [("buildserver_pruefen", {}), ("android_einrichten", dict(lizenz_angenommen=True, api=36)),
             ("build", dict(befehl="make")), ("build_holen", dict(ablage="p-1", datei="a.apk")),
             ("app_installieren", dict(geraet="g", ablage="p-1", apk="a.apk", paket="a.b")),
             ("android_bildschirm", dict(geraet="g", elemente=True, aktionen=[dict(a, pause=0) for a in acts])),
             ("android_log", dict(geraet="g")), ("buildserver_aufraeumen_liste", {}),
             ("buildserver_aufraeumen", dict(eintraege=[dict(id="x", name="X")])),
             *(("emulator", dict(aktion=a, geraet="emulator-5554")) for a in ("liste", "erstellen", "starten", "stoppen"))]
    for tool, args in calls:
        out, bad = rpc(env, tool, server="s", **args)
        assert not bad, (tool, out)
    b.install.assert_called_once_with("g", "p-1/a.apk")


def test_upload_field_order(tmp_path, monkeypatch):
    """Proxmox 9.3 weist den Upload ab, wenn checksum vor checksum-algorithm steht."""
    c, sent = proxmox.Client("h", 8006, None), []
    monkeypatch.setattr(c, "_request", lambda m, p, body, headers, timeout: (
        sent.append((b"".join(body), headers)), (200, b'{"data":null}', "OK"))[1])
    f = tmp_path / "a.qcow2"; f.write_bytes(b"inhalt")
    assert c.upload("pve", "local", "import", str(f), "a.qcow2", "ab") == "local:import/a.qcow2"
    raw, headers = sent[0]
    assert re.findall(rb' name="([^"]+)"', raw) == [b"content", b"checksum-algorithm", b"checksum", b"filename"]
    assert int(headers["Content-Length"]) == len(raw)


def test_pool_list_lags_behind(env):
    """Echtes Proxmox nennt neue VMs in der Pool-Liste einige Sekunden lang nur „VM 100“."""
    env.client.lag = True
    t = env.create_linux_template("ubuntu", "linux-ui")
    a = env.start(t["vmid"])
    assert next(m for m in env.machines() if m["vmid"] == a["vmid"])["eigene"]
    assert not [x for x in env.cleanup_list()["eintraege"] if x["gruppe"] == "Veralteter Eintrag"]
    env.delete(a["vmid"])


def test_running_creation_is_not_stale(ready):
    """Beim Klonen steht die VM erst am Ende im Pool. Bis dahin darf niemand den Eintrag wegräumen."""
    env, t = ready
    e = env.new_entry("ct-neu-01", "claude-test", "test", "linux")
    env.registry.put(150, e)
    assert not env.cleanup_list()["eintraege"]
    env.registry.update(150, erstellt=1)
    assert env.cleanup_list()["eintraege"][0]["gruppe"] == "Veralteter Eintrag"
    with env.hold(e):
        assert not env.cleanup_list()["eintraege"] and not env.cleanup([f"eintrag:150:{e['id']}"])[0]["ok"]


def test_network_drop_keeps_entry(ready, monkeypatch):
    env, t = ready
    before = set(env.registry.all())
    monkeypatch.setattr(env.client, "wait", lambda *a, **k: (_ for _ in ()).throw(Fehler("nicht erreichbar")))
    with pytest.raises(Fehler, match="nicht erreichbar"):
        env.start(t["vmid"])
    assert len(set(env.registry.all()) - before) == 1


def test_wait_survives_short_drop(monkeypatch):
    c, answers = proxmox.Client("h", 8006, None), [Fehler("weg"), {"status": "stopped", "exitstatus": "OK"}]
    monkeypatch.setattr(proxmox.time, "sleep", lambda s: None)
    monkeypatch.setattr(c, "get", lambda p, **k: (_ for _ in ()).throw(a) if isinstance(a := answers.pop(0), Exception) else a)
    c.wait("UPID:pve:1:")
    assert not answers


def test_reclone_checks_ram_before_deleting(ready):
    env, t = ready
    env.client.snap = False
    a = env.start(t["vmid"])
    env.client.mem = (64 * G, 12 * G)
    with pytest.raises(Fehler, match="RAM"):
        env.reset(a["vmid"], reclone=True)
    assert a["vmid"] in env.client.vms


def test_stopped_vm_is_still_cleaned(ready, monkeypatch):
    env, t = ready
    seen = []
    run = ssh.Ssh.run
    monkeypatch.setattr(ssh.Ssh, "run", lambda self, cmd, *a, **k: (seen.append(cmd), run(self, cmd, *a, **k))[1])
    vm = env.client.vms[t["vmid"]]; vm["config"]["description"] = f"testumgebung:{t['id']}:im-aufbau"; vm["status"] = "stopped"
    env.registry.update(t["vmid"], aufbau="verallgemeinern")
    env.finish_template(t["vmid"])
    assert any("cloud-init clean" in c for c in seen)


def test_locked_vm_is_retried(monkeypatch):
    c, n = proxmox.Client("h", 8006, None), []
    monkeypatch.setattr(proxmox.time, "sleep", lambda s: None)

    def wait(upid, timeout):
        n.append(1)
        if len(n) < 3: raise Fehler("can't lock file '/var/lock/x.conf' - got timeout")
    monkeypatch.setattr(c, "call", lambda *a, **k: "UPID:x"); monkeypatch.setattr(c, "wait", wait)
    c.do("POST", "/x")
    assert len(n) == 3

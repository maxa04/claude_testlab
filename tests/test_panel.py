import http.client
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
from testumgebung import config, panel  # noqa: E402
from testumgebung.config import Fehler  # noqa: E402

XSS = '<img src=x onerror="alert(1)">'
PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 20


def vm(vmid, name, art="test", **more):
    return dict(vmid=vmid, name=name, pool="claude-test" if art == "test" else "claude-fest", eigene=True, art=art,
                status="stopped", os="linux", **more)


class Registry:
    def __init__(self):
        self.servers = {}

    def all(self, kind="maschinen"):
        return self.servers


class Env:
    connected, node = True, "pve"

    def __init__(self):
        self.cfg = dict(node_audit=True, host="pve", port=8006)
        self.calls, self.registry, self.gate = [], Registry(), threading.Event()
        self.gate.set()
        self.vms = [vm(101, "ct-" + XSS), vm(102, "ct-zwei"), vm(200, "cv-ubuntu-01", "vorlage"),
                    dict(vm(300, "fremd"), eigene=False, art="unbekannt")]

    def status(self):
        return dict(proxmox=True, server="pve", fehler=None, hinweise=[XSS], maschinen=self.vms, buildserver={},
                    kapazitaet={}, max_vms=3, ttl_hours=24, herkunft="Nutzer", passwort_ort="Schlüsselbund")

    def machines(self):
        return self.vms

    def delete(self, ref, progress):
        self.gate.wait(5)
        self.calls.append(("delete", ref))
        return "ct-zwei"

    def power(self, ref, action, progress):
        raise RuntimeError("geheimes Detail")

    def cleanup_list(self):
        return dict(eintraege=[dict(id="vm:101", vmid=101, name="ct-eins", gruppe="Testmaschine")], dateien_nur_admin=[])

    def cleanup(self, ids, progress):
        self.calls.append(("cleanup", ids))
        return [dict(id=i, name="ct-eins", ok=True) for i in ids]


@pytest.fixture(autouse=True)
def homes(tmp_path, monkeypatch):
    for name in ("XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_RUNTIME_DIR"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(name, str(tmp_path / name))


class Web:
    def __init__(self, app):
        self.app = app
        app.listen()
        self.server = app.server
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs=dict(poll_interval=.02), daemon=True)
        self.thread.start()
        self.cookie = None
        self.base = f"127.0.0.1:{app.port}"

    def request(self, method, path, body=None, headers=None, host=None):
        c = http.client.HTTPConnection("127.0.0.1", self.app.port, timeout=5)
        c.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
        all_headers = {"Host": host or self.base, **({"Cookie": self.cookie} if self.cookie else {}), **(headers or {})}
        if body is not None:
            all_headers.setdefault("Content-Length", str(len(body)))
        for key, value in all_headers.items():
            if value is not None:
                c.putheader(key, value)
        c.endheaders(body)
        r = c.getresponse()
        data = r.read()
        c.close()
        return r, data

    def login(self):
        r, _ = self.request("GET", "/?start=" + self.app.new_link().split("start=")[1])
        assert r.status == 200
        self.cookie = r.headers["Set-Cookie"].split(";")[0]
        return r

    def get(self, path):
        r, data = self.request("GET", path)
        return r.status, json.loads(data)

    def post(self, action, payload, **headers):
        base = {"Origin": "http://" + self.base, "X-CSRF-Token": self.app.csrf, "Content-Type": "application/json"}
        base.update({k.replace("_", "-"): v for k, v in headers.items()})
        r, data = self.request("POST", "/api/" + action, json.dumps(payload).encode(), base)
        return r.status, json.loads(data)

    def wait_jobs(self):
        for _ in range(200):
            jobs = self.get("/api/jobs")[1]["jobs"]
            if not any(j["status"] == "laeuft" for j in jobs):
                return jobs
            time.sleep(.01)
        raise AssertionError("Auftrag läuft noch")


@pytest.fixture
def web(tmp_path):
    w = Web(panel.Panel(tmp_path, env=Env(), build=False))
    yield w
    w.server.shutdown()
    w.server.server_close()


def test_token_single_use_and_expiry(web):
    link = web.app.new_link()
    token = link.split("start=")[1]
    r, _ = web.request("GET", "/?start=" + token)
    assert r.status == 200 and "HttpOnly" in r.headers["Set-Cookie"] and "SameSite=Strict" in r.headers["Set-Cookie"]
    assert "Path=/" in r.headers["Set-Cookie"]
    r, _ = web.request("GET", "/?start=" + token)
    assert r.status == 403 and "Set-Cookie" not in r.headers
    token = web.app.new_link().split("start=")[1]
    web.app.token_until = time.monotonic() - 1
    assert web.request("GET", "/?start=" + token)[0].status == 403


def test_host_origin_csrf_cookie(web):
    assert web.request("GET", "/api/state")[0].status == 403
    web.login()
    assert web.get("/api/state")[0] == 200
    for host in ("localhost:%d" % web.app.port, "127.0.0.1", "evil.example"):
        assert web.request("GET", "/api/state", host=host)[0].status == 403
    delete = ("delete", dict(vmid=102, name="ct-zwei"))
    assert web.post(*delete, Origin="http://evil.example")[0] == 403
    assert web.post(*delete, Origin=None)[0] == 403
    assert web.post(*delete, X_CSRF_Token="falsch")[0] == 403
    assert web.post(*delete, X_CSRF_Token=None)[0] == 403
    web.cookie = web.cookie[:-2] + "xx"
    assert web.post(*delete)[0] == 403
    assert web.app.env.calls == []


def test_headers_and_page(web):
    web.login()
    r, page = web.request("GET", "/")
    nonce = r.headers["Content-Security-Policy"].split("script-src 'nonce-")[1].split("'")[0]
    assert f'<script nonce="{nonce}">'.encode() in page and b"__NONCE__" not in page and b"__CSRF__" not in page
    assert "frame-ancestors 'none'" in r.headers["Content-Security-Policy"]
    assert r.headers["X-Content-Type-Options"] == "nosniff" and r.headers["Cache-Control"] == "no-store"
    assert r.headers["Referrer-Policy"] == "no-referrer" and r.headers["X-Frame-Options"] == "DENY"
    assert b"innerHTML" not in page and b"http://" not in page.replace(b"http://www.w3.org/2000/svg", b"")


def test_delete_needs_explicit_known_machine(web):
    web.login()
    for body in ({}, {"vmid": 102}, {"name": "ct-zwei"}, {"vmid": "102", "name": "ct-zwei"}, {"vmid": True, "name": "x"},
                 {"vmid": 102, "name": "anders"}, {"vmid": 999, "name": "ct-zwei"}, {"vmid": 300, "name": "fremd"},
                 {"vmid": 200, "name": "cv-ubuntu-01"}, {"vmid": 102, "name": "ct-zwei", "alle": True}, [102]):
        assert web.post("delete", body)[0] == 400, body
    assert web.post("loeschen", {})[0] == 404
    assert web.app.env.calls == []
    assert web.post("delete", dict(vmid=102, name="ct-zwei"))[0] == 200
    assert web.wait_jobs()[-1]["status"] == "fertig"
    assert web.app.env.calls == [("delete", "102")]


def test_one_job_per_machine_and_generic_errors(web):
    web.login()
    env = web.app.env
    env.gate.clear()
    assert web.post("delete", dict(vmid=102, name="ct-zwei"))[0] == 200
    assert web.post("delete", dict(vmid=102, name="ct-zwei"))[0] == 409
    env.gate.set()
    web.wait_jobs()
    assert web.post("power", dict(vmid=101, name="ct-" + XSS, aktion="start"))[0] == 200
    job = web.wait_jobs()[-1]
    assert job["status"] == "fehler" and "geheimes" not in job["meldung"]


def test_cleanup_only_listed_ids(web):
    web.login()
    for body in ({}, {"ids": []}, {"ids": ["vm:999"]}, {"ids": ["vm:101", "vm:101"]}, {"ids": [101]},
                 {"builds": {"x": ["gradle"]}}):
        assert web.post("cleanup", body)[0] == 400, body
    assert web.post("cleanup", {"ids": ["vm:101"]})[0] == 200
    web.wait_jobs()
    assert web.app.env.calls == [("cleanup", ["vm:101"])]


def test_body_limit_and_bad_json(web):
    web.login()
    head = {"Origin": "http://" + web.base, "X-CSRF-Token": web.app.csrf, "Content-Type": "application/json"}
    r, _ = web.request("POST", "/api/limits", None, {**head, "Content-Length": str(panel.MAX_BODY + 1)})
    assert r.status == 413
    assert web.request("POST", "/api/limits", b"{kaputt", head)[0].status == 400
    assert web.request("POST", "/api/limits", b"[" * 60000, head)[0].status == 400
    assert web.post("limits", {}, Content_Type="text/plain")[0] == 415


def test_untrusted_text_only_as_json(web):
    web.login()
    r, data = web.request("GET", "/api/state")
    assert r.headers["Content-Type"].startswith("application/json")
    state = json.loads(data)
    assert state["hinweise"] == [XSS] and state["maschinen"][0]["name"] == "ct-" + XSS
    assert XSS.encode() not in web.request("GET", "/")[1]


def report(folder, image="01.png"):
    folder.mkdir(parents=True)
    (folder / "bericht.json").write_text(json.dumps(dict(
        titel=XSS, datum="2026-12-31 10:00", maschine="ct-eins", ergebnis="bestanden",
        schritte=[dict(id="1", titel=XSS, ergebnis="bestanden", notiz="", bild=image, geaendert=False)])))
    (folder / "01.png").write_bytes(PNG)


def test_reports_and_path_traversal(web, tmp_path):
    web.login()
    base = tmp_path / ".testumgebung" / "berichte"
    report(base / "20261231-100000")
    outside = tmp_path / "geheim"
    report(outside)
    (base / "link").symlink_to(outside)
    (base / "20261231-100000" / "raus.png").symlink_to(outside / "01.png")
    (base / "20261231-100000" / "text.png").write_text("kein Bild")
    status, data = web.get("/api/reports")
    assert status == 200 and [b["name"] for b in data["berichte"]] == ["20261231-100000"]
    assert web.get("/api/report?name=20261231-100000")[1]["titel"] == XSS
    url = "/api/bild?name=20261231-100000&datei="
    r, data = web.request("GET", url + "01.png")
    assert r.status == 200 and data == PNG and r.headers["Content-Type"] == "image/png"
    for bad in (url + "raus.png", url + "text.png", url + "bericht.json", url + "../../../geheim/01.png",
                url + "%2e%2e%2f%2e%2e%2f%2e%2e%2fgeheim%2f01.png", url + str(outside / "01.png"), url + "%00.png",
                "/api/bild?name=link&datei=01.png", "/api/bild?name=..&datei=01.png", "/api/report?name=link",
                "/api/report?name=../../geheim", "/../geheim/01.png"):
        assert web.request("GET", bad)[0].status == 404, bad


def test_report_base_may_not_leave_project(tmp_path):
    project, other = tmp_path / "projekt", tmp_path / "anderswo"
    project.mkdir()
    report(other / "berichte" / "a")
    (project / ".testumgebung").symlink_to(other)
    assert panel.list_reports(project) == [] and panel.report_image(project, "a", "01.png") is None


def test_idle_exit(tmp_path):
    w = Web(panel.Panel(tmp_path, env=Env(), build=False, idle=.2))
    w.thread.join(3)
    assert not w.thread.is_alive()
    w.server.server_close()


def test_quit(web):
    web.login()
    assert web.post("quit", {})[0] == 200
    web.thread.join(3)
    assert not web.thread.is_alive()


class Tty:
    def __init__(self, tty):
        self.tty, self.text = tty, ""

    def isatty(self):
        return self.tty

    def write(self, text):
        self.text += text

    def flush(self):
        pass


def test_link_is_never_printed_when_browser_opens(web, monkeypatch):
    out, opened = Tty(False), []
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setattr(panel, "open_link", lambda link: opened.append(link) or True)
    panel.announce(web.app)
    assert out.text == "Panel geöffnet\n" and "start=" in opened[0]
    monkeypatch.delenv("DISPLAY")
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    with pytest.raises(Fehler):
        panel.announce(web.app)
    assert "start=" not in out.text
    out = Tty(True)
    monkeypatch.setattr(sys, "stdout", out)
    panel.announce(web.app)
    assert web.app.token in out.text


def test_old_panel_is_only_stopped_if_it_is_the_same_process(tmp_path):
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        state = tmp_path / "panel.json"
        state.write_text(json.dumps(dict(pid=child.pid, start="1")))
        panel.stop_previous(state)
        assert child.poll() is None
        state.write_text(json.dumps(dict(pid=child.pid, start=panel._proc_start(child.pid))))
        panel.stop_previous(state)
        assert child.wait(3) == -15
    finally:
        child.kill()


def test_limits_are_saved_but_a_draft_is_kept(tmp_path):
    cfg = dict(config.DEFAULTS, proxmox=False)
    config.save(tmp_path, cfg, "user")
    app = panel.Panel(tmp_path, build=False)
    app.act("limits", dict(max_vms=5, ttl_hours=48))
    assert config.load_saved(tmp_path)[0]["max_vms"] == 5 and app.env.cfg["ttl_hours"] == 48
    with pytest.raises(Fehler):
        app.act("limits", dict(max_vms=99, ttl_hours=48))
    config.update_draft(tmp_path, [("host", "pve")])
    with pytest.raises(Fehler):
        app.act("limits", dict(max_vms=2, ttl_hours=48))
    assert config.load(tmp_path)[1] == "Entwurf"


def test_buildserver_actions(tmp_path):
    seen = []

    class Server:
        def __init__(self, env, name):
            self.name = name

        def usage(self):
            raise Fehler("aus")

        def cleanup_list(self, general):
            return [dict(id="gradle", name="gradle", gruppe="Gradle-Cache")]

        def cleanup(self, ids):
            seen.append(("cleanup", ids))
            return [dict(id=i, name=i, ok=True) for i in ids]

    class Module:
        Build = Server

        @staticmethod
        def scan(host, port, user=None):
            return dict(hostkey="ssh-ed25519 AAAA", fingerabdruck="SHA256:x", befehl="ssh-copy-id")

        @staticmethod
        def add_external(env, name, host, user, hostkey, port):
            seen.append(("add", name, host, user, port))

        @staticmethod
        def remove(env, name):
            return dict(name=name, admin_befehl="qm destroy 1", hinweis=None)

    app = panel.Panel(tmp_path, env=Env(), build=Module)
    app.env.registry.servers = dict(pc=dict(art="extern", host="h", user="u"))
    assert app.usage() == dict(pc=dict(ok=False, fehler="aus"))
    assert app.act("build_scan", dict(host="10.0.0.5"))["scan"]["fingerabdruck"] == "SHA256:x"
    app.act("build_add", dict(name="neu", host="10.0.0.5", user="bob", hostkey="ssh-ed25519 AAAA"))
    app.act("cleanup", dict(builds=dict(pc=["gradle"])))
    while app.jobs.running():
        time.sleep(.01)
    assert ("add", "neu", "10.0.0.5", "bob", 22) in seen and ("cleanup", ["gradle"]) in seen
    for body in (dict(builds=dict(pc=["allgemein:apt"])), dict(builds=dict(weg=["gradle"]))):
        with pytest.raises(panel.Antwort):
            app.act("cleanup", body)
    assert app.act("build_remove", dict(name="pc"))["admin_befehl"] == "qm destroy 1"


def test_no_password_anywhere():
    page = (ROOT / "lib" / "testumgebung" / "panel.html").read_text()
    assert 'type="password"' not in page and "password" not in {k.rstrip("?") for f, _ in panel.ACTIONS.values() for k in f}


def test_detach_returns_without_link(tmp_path, monkeypatch, capsys):
    tools = tmp_path / "bin"
    tools.mkdir()
    for name, script in (("xdg-open", "exit 0"), ("xdg-settings", "echo x.desktop")):
        (tools / name).write_text(f"#!/bin/sh\n{script}\n")
        (tools / name).chmod(0o755)
    monkeypatch.setenv("PATH", f"{tools}:{os.environ['PATH']}")
    monkeypatch.setenv("DISPLAY", ":99")
    monkeypatch.delenv("BROWSER", raising=False)
    panel.detach(tmp_path)
    state = tmp_path / "XDG_RUNTIME_DIR" / "testumgebung" / "panel.json"
    try:
        assert capsys.readouterr().out == "Panel geöffnet\n"
    finally:
        panel.stop_previous(state)
    monkeypatch.delenv("DISPLAY")
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    with pytest.raises(Fehler, match="Terminal"):
        panel.detach(tmp_path)

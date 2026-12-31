"""Buildserver als Proxmox-Container (LXC): sparsam und schnell da, aber ohne Android-Emulator.

Der Container ist unprivilegiert und trägt dasselbe Kennzeichen wie jede VM. Statt des Guest Agents liefert Proxmox
die Adresse, und der SSH-Hostschlüssel wird über die Proxmox-Konsole gelesen, nicht aus dem Netz."""
import re
import time
from urllib.parse import quote

from . import core, ssh
from .config import Fehler
from .console import _Lost, _WebSocket

HOSTKEY = re.compile(r"TUA[\r\n]+(ssh-ed25519 [A-Za-z0-9+/]{40,200}={0,2})")

SETUP = """set -e
exec 9>/run/testumgebung.lock; flock -w 1800 9  # ein abgebrochener Versuch läuft im Container womöglich noch
export DEBIAN_FRONTEND=noninteractive
dpkg --configure -a
for i in 1 2 3; do
  if apt-get update && apt-get -y upgrade && \\
    apt-get install -y --no-install-recommends sudo tar curl unzip git ca-certificates; then ok=1; break; fi
  sleep 10
done
[ "$ok" = 1 ]
apt-get clean
id {user} >/dev/null 2>&1 || useradd -m -s /bin/bash {user}
echo '{user} ALL=(ALL) NOPASSWD:ALL' > /etc/sudoers.d/90-testumgebung
chmod 440 /etc/sudoers.d/90-testumgebung
install -d -m 700 -o {user} -g {user} /home/{user}/.ssh
echo '{key}' > /home/{user}/.ssh/authorized_keys
chown {user}:{user} /home/{user}/.ssh/authorized_keys
chmod 600 /home/{user}/.ssh/authorized_keys
"""


def _needs(env, store, content, label):
    if content not in str(env._storage(store).get("content", "")).split(","):
        raise Fehler(f"Der Speicher „{store}“ nimmt noch keine {label} auf. In Proxmox unter Rechenzentrum → Speicher → "
                     f"{store} → Bearbeiten beim Inhalt „{label}“ zusätzlich auswählen und dann noch einmal versuchen.")


def _version(name):
    return [int(x) for x in re.findall(r"\d+", name)]


def template(env, release, progress=core._still):
    """Volume-ID der Ubuntu-Containervorlage. Fehlt sie, lädt Proxmox sie selbst und prüft sie."""
    if release not in core.UBUNTU:
        raise Fehler(f"Ubuntu {release} wird nicht unterstützt. Möglich: {', '.join(core.UBUNTU)}")
    store, start = env.cfg["image_storage"], f"ubuntu-{release}-standard_"
    there = [v["volid"] for v in env.client.get(f"/nodes/{env.node}/storage/{store}/content", content="vztmpl")
             if v["volid"].split("/")[-1].startswith(start)]
    if there:
        return max(there, key=_version)
    names = [a["template"] for a in env.client.get(f"/nodes/{env.node}/aplinfo")
             if str(a.get("template", "")).startswith(start)]
    if not names:
        raise Fehler(f"Proxmox kennt keine Containervorlage für Ubuntu {release}. In der Proxmox-Shell die Liste "
                     "auffrischen: pveam update")
    name = max(names, key=_version)
    progress(f"Proxmox lädt die Containervorlage für Ubuntu {release}")
    env.client.do("POST", f"/nodes/{env.node}/aplinfo", dict(storage=store, template=name), 1800)
    return f"{store}:vztmpl/{name}"


def create(env, name, cores=None, ram=None, disk=None, release="24.04", progress=core._still):
    """Erstellt einen Container als Buildserver. Ein Abbruch wird beim nächsten Aufruf mit demselben Namen fortgesetzt."""
    from . import build
    name = build._check(core.NAME, name, "Name")
    if done := build.resume(env, name, progress):
        return done
    size = env._size("container", cores, ram, disk)
    _needs(env, env.cfg["image_storage"], "vztmpl", "Container-Template")
    _needs(env, env.cfg["disk_storage"], "rootdir", "Container")
    image = template(env, release, progress)
    entry = env.new_entry(env._stem(name.removeprefix("cb-"), "cb"), core.FEST, "bau", "linux", zweck="container",
                          typ="lxc", aufbau="erstellen", groesse=size, release=release)
    entry["user"] = "root"  # bis der Testbenutzer angelegt ist

    def make(vmid):
        env.registry.put(name, dict(art="vm", typ="lxc", vmid=int(vmid), vm_name=entry["name"],
                                    server=env.registry.server, erstellt=time.time()), "buildserver")
        return env.client.call("POST", f"/nodes/{env.node}/lxc", {
            "vmid": vmid, "hostname": entry["name"], "pool": core.FEST, "ostemplate": image,
            "description": core._marker(entry["id"], True), "unprivileged": 1, "features": "nesting=1", "cmode": "shell",
            "cores": size["cores"], "memory": size["ram"] * 1024, "swap": 512, "onboot": 0,
            "rootfs": f"{env.cfg['disk_storage']}:{size['disk']}", "ssh-public-keys": ssh.public_key(),
            "net0": f"name=eth0,bridge={env.cfg['bridge']},firewall=1,ip=dhcp"})

    with env.hold(entry):
        return build._clone_vm(env, entry, make, name, progress, "Container wird erstellt")


def finish(env, vmid, name, progress):
    """Richtet den Container ein. Jeder Schritt darf wiederholt werden."""
    e = env.registry.get(vmid)
    env.verify(vmid, e)
    if e["aufbau"] == "erstellen":
        if env.cfg["isolate"]:
            env._isolate(vmid)
        env.registry.update(vmid, aufbau="einrichten")
    env.power(vmid, "start")
    progress("Erster Start")
    shell = env.ssh(vmid, 180, progress)
    shell.wait(progress=progress)
    progress("Updates und Werkzeuge werden installiert. Das dauert einige Minuten.")
    shell.ok("bash -s", SETUP.format(user=core.USER, key=ssh.public_key()), timeout=3600)
    progress("Neustart")  # lädt die Updates und beendet den offenen Konsolenmodus
    env.power(vmid, "reboot")
    env.ssh(vmid, 180, progress).wait(progress=progress)
    env.client.put(env._vm(vmid, "/config"), description=core._marker(e["id"]), protection=1)
    entry = env.registry.update(vmid, aufbau=None, user=core.USER, erstellt=time.time())
    progress("Buildserver ist fertig")
    return dict(name=name, art="container", vmid=int(vmid), vm_name=entry["name"], **e["groesse"])


def ip(env, vmid):
    """IPv4-Adresse, die Proxmox selbst im Container sieht. None, solange es keine gibt."""
    for i in env.client.get(env._vm(vmid, "/interfaces")) or []:
        addr = str(i.get("inet") or "").split("/")[0]
        if i.get("name") == "eth0" and addr:
            return addr
    return None


def hostkey(env, vmid):
    """Liest den SSH-Hostschlüssel über die Proxmox-Konsole. Sie muss dafür ohne Anmeldung eine Shell öffnen. Diese
    Einstellung wirkt erst ab dem nächsten Start, deshalb wird ein schon laufender Container einmal neu gestartet."""
    config = env._vm(vmid, "/config")
    if env.client.get(config, current=1).get("cmode") != "shell":
        env.power(vmid, "shutdown")
        env.client.put(config, cmode="shell")
        env.power(vmid, "start")
    # Das Suchmuster steht so nicht im Befehl, sonst würde schon dessen Echo passen.
    out = _terminal(env, vmid, "printf 'TU%s\\n' A; cat /etc/ssh/ssh_host_ed25519_key.pub\n", HOSTKEY)
    env.client.put(config, delete="cmode")
    return out[1]


def _terminal(env, vmid, command, pattern, timeout=90):
    """Schickt einen Befehl an die Textkonsole und wartet, bis die Ausgabe zum Muster passt."""
    client, base = env.client, env._vm(vmid)
    data = client.post(base + "/termproxy")
    path = (f"/api2/json{base}/vncwebsocket?port={quote(str(data['port']), safe='')}"
            f"&vncticket={quote(data['ticket'], safe='')}")
    sock, seen, end = client.open_tls(), bytearray(), time.monotonic() + timeout
    stream = None
    try:
        stream = _WebSocket(sock, f"{client.host}:{client.port}", path, client.auth_headers())
        stream.send(f"{data['user']}:{data['ticket']}\n".encode())
        if bytes(stream.read(2)) != b"OK":
            raise Fehler("Die Konsole des Containers hat die Anmeldung abgelehnt.")
        stream.send(b"1:200:50:")
        raw, again = command.encode(), 0
        while time.monotonic() < end:
            if time.monotonic() > again:  # direkt nach dem Start geht die erste Eingabe manchmal verloren
                stream.send(b"0:%d:" % len(raw) + raw)
                again = time.monotonic() + 5
            if stream.poll(0.5):
                seen += stream.read(1)
                if seen.endswith(b"\n") and (found := pattern.search(seen.decode(errors="replace"))):
                    return found
        raise Fehler("Die Konsole des Containers antwortet nicht.")
    except _Lost:
        raise Fehler("Die Konsole des Containers hat die Verbindung beendet.") from None
    finally:
        (stream or sock).close()

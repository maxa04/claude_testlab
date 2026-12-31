"""Buildserver: eigene Ubuntu-VM oder vorhandener Rechner zum Kompilieren und für Android-Emulatoren.

Alles auf dem Server liegt unter ~/testumgebung. Skripte gehen über die Standardeingabe an bash, Werte werden mit
shlex maskiert."""
import base64
import binascii
import hashlib
import re
import secrets
import shlex
import time
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import quote

from . import config, core, ssh
from .config import Fehler

ANDROID_REPO = "https://dl.google.com/android/repository/"
LIZENZ = "https://developer.android.com/studio/terms"
API = "36"  # breit unterstützt; neuere Stände lädt Gradle bei Bedarf nach
USER = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]{0,31}")
HOSTKEY = re.compile(r"ssh-ed25519 [A-Za-z0-9+/]{40,200}={0,2}")
SLUG = re.compile(r"[a-z0-9][a-z0-9-]{0,60}")
SERIAL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,63}")
PACKAGE = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,60}(\.[A-Za-z][A-Za-z0-9_]{0,60}){1,10}")
AVD = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,50}")
DEVICE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ()+._-]{0,50}")
CLEAN_ID = re.compile(r"(projekte|logs|avd)/[A-Za-z0-9][A-Za-z0-9._-]*|gradle")
GENERAL = {
    "allgemein:docker": ("Ungenutzte Docker-Images (Volumes bleiben)", "sudo docker image prune -a -f"),
    "allgemein:apt": ("apt-Cache", "sudo apt-get clean"),
    "allgemein:journal": ("Systemlogs älter als 7 Tage", "sudo journalctl --vacuum-time=7d"),
}
# Bibliotheken, die der Emulator auch ohne Fenster braucht (bei Ubuntu 24.04 heißen manche …t64).
EMU_LIBS = ["libpulse0", "libnss3", "libx11-6", "libxcursor1", "libxi6", "libxkbfile1", "libgl1", "libegl1",
            "libxdamage1", "libxcomposite1", "libxrandr2", "libxtst6", "libasound2", "libxkbcommon0"]

# Gilt für jedes Skript auf dem Server.
PRELUDE = """export B="$HOME/testumgebung"
export ANDROID_HOME="$B/android-sdk" ANDROID_SDK_ROOT="$B/android-sdk" ANDROID_USER_HOME="$B/android"
export ANDROID_AVD_HOME="$B/avd" GRADLE_USER_HOME="$B/gradle"
export PATH="$ANDROID_HOME/cmdline-tools/latest/bin:$ANDROID_HOME/platform-tools:$ANDROID_HOME/emulator:$PATH"
for j in /usr/lib/jvm/java-21-openjdk-* /usr/lib/jvm/java-17-openjdk-*; do
  if [ -x "$j/bin/javac" ]; then export JAVA_HOME="$j" PATH="$j/bin:$PATH"; break; fi
done
"""


def _check(pattern, value, label):
    value = str(value)
    if not pattern.fullmatch(value):
        raise Fehler(f"Ungültige Angabe für {label}: {value[:80]!r}")
    return value


def _port(port):
    if not str(port).isdigit() or not 0 < int(port) < 65536:
        raise Fehler(f"Ungültiger Port: {port}")
    return int(port)


def _int(value, label, low=0, high=20000):
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise Fehler(f"{label}: bitte eine Zahl angeben") from None
    if not low <= number <= high:
        raise Fehler(f"{label}: erlaubt sind {low} bis {high}")
    return number


def _copy_command(host, user, port):
    ssh.public_key()  # erzeugt den Schlüssel beim ersten Mal
    pub = str(ssh.key_file()) + ".pub"
    return shlex.join(["ssh-copy-id", "-i", pub, "-p", str(port), f"{user}@{host}"])


def scan(host, port=22, user=None):
    """Hostschlüssel zum Bestätigen und der Befehl, mit dem der Nutzer den Schlüssel des Plugins freigibt."""
    host, port = _check(config.HOST, host, "Adresse"), _port(port)
    user = _check(USER, user, "Benutzer") if user else "BENUTZER"
    hostkey, fp = ssh.scan_hostkey(host, port)
    return dict(hostkey=hostkey, fingerabdruck=fp, befehl=_copy_command(host, user, port))


def add_external(env, name, host, user, hostkey, port=22):
    """Trägt einen vorhandenen Rechner ein. Der Nutzer hat den Hostschlüssel vorher bestätigt."""
    name = _check(core.NAME, name, "Name")
    host, user, port = _check(config.HOST, host, "Adresse"), _check(USER, user, "Benutzer"), _port(port)
    hostkey = _check(HOSTKEY, " ".join(str(hostkey).split()[:2]), "Hostschlüssel")
    if env.registry.get(name, "buildserver"):
        raise Fehler(f"Ein Buildserver namens {name} ist schon eingetragen.")
    r = ssh.Ssh(host, user, hostkey, port).run("cat /etc/os-release; echo MASCHINE=$(uname -m)", timeout=30)
    if r.rc:
        raise Fehler(f"Anmeldung an {user}@{host} fehlgeschlagen: {r.err.strip()[-300:]}\n"
                     f"Schlüssel freigeben mit: {_copy_command(host, user, port)}")
    info = dict(x.split("=", 1) for x in r.out.splitlines() if "=" in x)
    family = f"{info.get('ID', '')} {info.get('ID_LIKE', '')}".replace('"', "").split()
    if not {"ubuntu", "debian"} & set(family) or info.get("MASCHINE") != "x86_64":
        raise Fehler(f"{host} ist kein Ubuntu oder Debian auf x86_64 (gefunden: {info.get('ID', '?')}, "
                     f"{info.get('MASCHINE', '?')}).")
    entry = dict(art="extern", host=host, user=user, port=port, hostkey=hostkey, erstellt=time.time())
    env.registry.put(name, entry, "buildserver")
    return dict(name=name, **entry)


def remove(env, name):
    """Nimmt den Buildserver nur aus der Liste. Eine VM wird nie gelöscht."""
    e = env.registry.get(name, "buildserver")
    if not e:
        raise Fehler(f"Kein Buildserver namens {name} eingetragen.")
    out = dict(name=name, admin_befehl=None, hinweis=None)
    if e["art"] == "vm":
        if e.get("server") != env.registry.server:
            raise Fehler(f"{name} gehört zum Proxmox-Server {e.get('server')}. Bitte in einem Projekt entfernen, "
                         "das diesen Server nutzt.")
        vmid = str(e["vmid"])
        machine = env.registry.get(vmid)
        if machine and machine.get("art") == "bau" and machine.get("name") == e["vm_name"]:
            if machine.get("aufbau"):  # der Eintrag bleibt, damit die halbfertige VM noch gelöscht werden kann
                out["hinweis"] = f"{e['vm_name']} ist halbfertig und kann über Löschen oder Aufräumen entfernt werden."
            else:
                env.registry.remove(vmid)
        if not out["hinweis"]:
            tool = "pct" if e.get("typ") == "lxc" else "qm"
            out["admin_befehl"] = f"{tool} set {vmid} --protection 0 && {tool} destroy {vmid}"
    env.registry.remove(name, "buildserver")
    return out


def resume(env, name, progress=core._still):
    """Setzt einen halbfertigen Buildserver fort. None, wenn unter dem Namen nichts angefangen ist."""
    old = env.registry.get(name, "buildserver")
    if not old:
        return None
    machine = env.registry.get(old.get("vmid")) if old.get("server") == env.registry.server else None
    if old["art"] != "vm" or old.get("server") != env.registry.server:
        raise Fehler(f"Ein Buildserver namens {name} ist schon eingetragen.")
    if machine and env.registry.held(machine["id"]):
        raise Fehler(f"{name} wird gerade schon erstellt. Bitte warten, bis das fertig ist.")
    if machine and machine.get("name") == old["vm_name"] and str(old["vmid"]) in env._pool(core.FEST):
        if not machine.get("aufbau"):
            raise Fehler(f"Der Buildserver {name} ist schon fertig.")
        with env.hold(machine):
            return _finish_vm(env, str(old["vmid"]), name, progress)
    if machine and machine.get("name") == old["vm_name"]:
        env.registry.remove(old["vmid"])
    env.registry.remove(name, "buildserver")
    return None


def create_vm(env, template, name, cores=None, ram=None, disk=None, progress=core._still):
    """Vollklon einer eigenen Linux-Vorlage als dauerhafter Buildserver. Ein Abbruch wird beim nächsten Aufruf mit
    demselben Namen fortgesetzt."""
    name = _check(core.NAME, name, "Name")
    if done := resume(env, name, progress):
        return done
    tid, t = env.entry(template, "vorlage")
    if t["pool"] != core.FEST or t["os"] != "linux" or t.get("aufbau"):
        raise Fehler("Als Buildserver geht nur eine fertige, vom Plugin erstellte Linux-Vorlage.")
    env.verify(tid, t)
    zweck = "android" if t.get("zweck") == "android" else "build"
    size = env._size(zweck, cores, ram, disk)
    base = re.search(r"size=(\d+)G", str(env._config(tid).get("scsi0", "")))
    if base and size["disk"] < int(base[1]):
        raise Fehler(f"Die Festplatte kann nicht kleiner als die der Vorlage sein ({base[1]} GB).")
    stem = name.removeprefix("cb-")
    entry = env.new_entry(env._stem(stem, "cb"), core.FEST, "bau", "linux", zweck=zweck, aufbau="klonen",
                          groesse=size, vorlage=int(tid))
    entry["user"] = t.get("user", core.USER)

    def clone(vmid):
        env.registry.put(name, dict(art="vm", vmid=int(vmid), vm_name=entry["name"], server=env.registry.server,
                                    erstellt=time.time()), "buildserver")
        return env.client.post(env._vm(tid, "/clone"), newid=vmid, name=entry["name"], pool=core.FEST, full=1,
                               storage=env.cfg["disk_storage"], description=core._marker(entry["id"], True))

    with env.hold(entry):
        return _clone_vm(env, entry, clone, name, progress)


def _clone_vm(env, entry, clone, name, progress, text="Vollständige Kopie wird erstellt"):
    progress(f"{entry['name']}: {text}")
    try:
        vmid = str(env._new(clone, entry))
    except Fehler:
        pending = env.registry.get(name, "buildserver")
        if pending and not env.registry.get(pending["vmid"]):
            env.registry.remove(name, "buildserver")
        raise
    return _finish_vm(env, vmid, name, progress)


def _finish_vm(env, vmid, name, progress):
    e = env.registry.get(vmid)
    if e.get("typ") == "lxc":
        from . import container
        return container.finish(env, vmid, name, progress)
    env.verify(vmid, e)
    size = e["groesse"]
    if e["aufbau"] == "klonen":
        progress("Größe wird eingestellt")
        params = env.base_params(e, size["cores"], size["ram"], "host")
        env.client.put(env._vm(vmid, "/config"), onboot=0, protection=0, sshkeys=quote(ssh.public_key(), safe=""), **{k: params[k] for k in ("cores", "memory", "cpu")})
        env.grow(vmid, size["disk"])
        env.registry.update(vmid, aufbau="starten")
    env.power(vmid, "start")
    progress("Erster Start")
    shell = env.ssh(vmid, 900, progress)
    shell.wait(progress=progress)
    shell.run("sudo -n cloud-init status --wait >/dev/null 2>&1", timeout=900)
    env.client.put(env._vm(vmid, "/config"), description=core._marker(e["id"]), protection=1, onboot=0)
    entry = env.registry.update(vmid, aufbau=None, erstellt=time.time())
    progress("Buildserver ist fertig")
    return dict(name=name, art="vm", vmid=int(vmid), vm_name=entry["name"], **size)


def _latest_tools(xml):
    """URL und SHA-1 der aktuellen Kommandozeilenwerkzeuge aus repository2-3.xml."""
    for package in ET.fromstring(xml).iter("remotePackage"):
        if package.get("path") != "cmdline-tools;latest":
            continue
        for archive in package.iter("archive"):
            if archive.findtext("host-os") == "linux":
                url, sha = archive.findtext("complete/url", ""), archive.findtext("complete/checksum", "")
                if re.fullmatch(r"commandlinetools-linux-[0-9]+_latest\.zip", url) and re.fullmatch(r"[0-9a-f]{40}", sha):
                    return ANDROID_REPO + url, sha
    raise Fehler("Die Kommandozeilenwerkzeuge stehen nicht in der Paketliste von Google.")


def _fetch_tools():
    try:
        with urllib.request.urlopen(ANDROID_REPO + "repository2-3.xml", timeout=60) as r:
            return _latest_tools(r.read())
    except (OSError, ET.ParseError) as e:
        raise Fehler(f"Die Paketliste von Google ist nicht erreichbar: {e}") from None


def _input_commands(text):
    """Zerlegt Text in Befehle für „input“ auf dem Gerät. „input text“ kann nur druckbares ASCII."""
    bad = sorted({c for c in text if c not in "\n\t" and not " " <= c <= "~"})
    if bad:
        raise Fehler("Diese Zeichen kann „adb shell input text“ nicht tippen: "
                     + " ".join(f"{c!r} (U+{ord(c):04X})" for c in bad[:20]))
    if len(text) > 2000:
        raise Fehler("Höchstens 2000 Zeichen auf einmal.")
    out = []
    for part in re.split(r"([\n\t])", text):
        if part in ("\n", "\t"):
            out.append(f"input keyevent KEYCODE_{'ENTER' if part == chr(10) else 'TAB'}")
        elif part:
            # „%s“ bedeutet Leerzeichen. Steht es wörtlich im Text, wird zwischen % und s getrennt.
            out += [f"input text {shlex.quote(x.replace(' ', '%s'))}" for x in re.split(r"(?<=%)(?=s)", part)]
    return out


def _simplify_ui(xml):
    start, end = xml.find("<?xml"), xml.rfind(">")
    xml = xml[start:end + 1]
    if start < 0 or "<!DOCTYPE" in xml or "<!ENTITY" in xml:
        raise Fehler("Die Oberfläche konnte nicht gelesen werden.")
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        raise Fehler("Die Oberfläche konnte nicht gelesen werden.") from None
    out = []
    for n in root.iter("node"):
        text, rid, desc = n.get("text", ""), n.get("resource-id", ""), n.get("content-desc", "")
        clickable = n.get("clickable") == "true"
        box = re.fullmatch(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]", n.get("bounds", ""))
        if box and (text or desc or rid or clickable):
            x1, y1, x2, y2 = map(int, box.groups())
            out.append(dict(text=text, id=rid, desc=desc, center=[(x1 + x2) // 2, (y1 + y2) // 2],
                            clickable=clickable))
    return out


def project_slug(project_dir, project_name=None):
    path = Path(project_dir).resolve()
    stem = re.sub(r"[^a-z0-9]+", "-", (project_name or path.name).lower()).strip("-")[:40].strip("-")
    return f"{stem or 'projekt'}-{hashlib.sha256(str(path).encode()).hexdigest()[:8]}"


class Build:
    """Alle Aktionen auf einem Buildserver aus dem Verzeichnis."""

    def __init__(self, env, name):
        self.env, self.name = env, name
        self.entry = env.registry.get(name, "buildserver")
        if not self.entry:
            raise Fehler(f"Kein Buildserver namens {name} eingetragen.")
        self._shell = self._home = None
        self.container = self.entry.get("typ") == "lxc"

    # ---------- Verbindung ----------
    def _machine(self):
        e = self.entry
        if e.get("server") != self.env.registry.server:
            raise Fehler(f"{self.name} gehört zum Proxmox-Server {e.get('server')}, dieses Projekt nutzt einen anderen.")
        vmid = str(e["vmid"])
        m = self.env.registry.get(vmid)
        if not m or m.get("art") != "bau" or m.get("name") != e["vm_name"]:
            raise Fehler(f"Die VM von {self.name} gibt es nicht mehr. Bitte den Buildserver entfernen.")
        if m.get("aufbau"):
            raise Fehler(f"{self.name} ist noch im Aufbau. Erstellen fortsetzen oder die VM löschen.")
        return vmid, m

    def start(self):
        """Schaltet die Buildserver-VM ein (sie startet nicht von selbst mit dem Proxmox-Host)."""
        if self.entry["art"] != "vm":
            raise Fehler(f"{self.name} ist kein Proxmox-Buildserver und muss selbst eingeschaltet werden.")
        self.env.power(self._machine()[0], "start")

    def shell(self):
        if not self._shell:
            e = self.entry
            if e["art"] == "extern":
                self._shell = ssh.Ssh(e["host"], e["user"], e["hostkey"], e["port"])
            else:
                vmid, _ = self._machine()
                if self.env._state(vmid) != "running":
                    raise Fehler(f"{self.name} ist ausgeschaltet. Bitte zuerst starten.")
                self._shell = self.env.ssh(vmid)
        return self._shell

    def _sh(self, script, timeout=60, check=True):
        """Führt ein bash-Skript auf dem Server aus, mit den Android- und Gradle-Variablen."""
        body = f"{PRELUDE}main() {{\n{script}\n}}\nmain </dev/null\n"
        r = self.shell().run("bash -s", input=body, timeout=timeout)
        if check and r.rc:
            raise Fehler(f"Befehl auf {self.name} fehlgeschlagen (Code {r.rc}):\n" + (r.err or r.out).strip()[-1500:])
        return r if not check else r.out

    @property
    def home(self):
        if not self._home:
            home = self._sh('printf %s "$HOME"')
            if not home.startswith("/") or "\n" in home:
                raise Fehler("Das Heimatverzeichnis auf dem Buildserver ist nicht lesbar.")
            self._home = home
        return self._home

    @property
    def base(self):
        return f"{self.home}/testumgebung"

    # ---------- Lange Befehle ----------
    def _job(self, command, cwd, timeout, progress):
        """Läuft losgelöst vom SSH mit Log und Ergebnisdatei. Ein Verbindungsabbruch stoppt nichts."""
        timeout = _int(timeout, "Zeitlimit in Sekunden", 1, 24 * 3600)
        folder = f"{self.base}/logs/{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(3)}"
        d, log = shlex.quote(folder), f"{folder}/log"
        job = (f"echo $$ > {d}/pid\n{PRELUDE}cd {shlex.quote(cwd)} && "
               f"timeout --kill-after=30 {timeout} bash -c {shlex.quote(command)}\n"
               f"echo $? > {d}/rc.tmp; mv {d}/rc.tmp {d}/rc\n")
        self._sh(f"mkdir -p {d}")
        self.shell().ok(f"cat > {shlex.quote(folder + '/job.sh')}", job)
        self._sh(f"setsid nohup bash {d}/job.sh >{d}/log 2>&1 </dev/null &")
        poll = (f"alive=; kill -0 \"$(cat {d}/pid 2>/dev/null)\" 2>/dev/null && alive=1\n"
                f"if [ -f {d}/rc ]; then echo \"rc $(cat {d}/rc)\"\n"
                f"elif [ \"$alive\" ]; then echo laeuft; else echo tot; fi\n"
                f"tail -c 400 {d}/log | tail -n 1")
        start = last_ok = time.monotonic()
        pause, rc, seen = .5, None, ""
        while True:
            try:
                r = self._sh(poll, 30, check=False)
            except Fehler:
                r = None
            now = time.monotonic()
            if r and not r.rc:
                last_ok = now
                state, _, line = r.out.partition("\n")
                if state.startswith("rc "):
                    rc = int(state[3:])
                    break
                if state == "tot" and now - start > 15:
                    rc = -1  # z. B. Neustart des Servers
                    break
                line = line.strip()[:100]
                if line and line != seen:
                    seen = line
                    progress(line)
            if now - last_ok > 300 or now - start > timeout + 120:
                return dict(rc=None, log=f"Keine Verbindung. Der Befehl läuft auf dem Server weiter, Log: {log}",
                            logdatei=log)
            time.sleep(pause)
            pause = min(5, pause * 1.5)
        tail = self._sh(f"tail -n 80 {d}/log | tail -c 12000")
        if rc == 124:
            tail += f"\nAbgebrochen: Zeitlimit von {timeout} Sekunden erreicht."
        return dict(rc=rc, log=tail, logdatei=log)

    # ---------- Zustand ----------
    def check(self):
        out = self._sh("""
. /etc/os-release; echo "os=$PRETTY_NAME"
echo "cores=$(nproc)"
awk '/^MemTotal/{printf "ram=%.1f\\n", $2/1048576}' /proc/meminfo
df -Pk "$HOME" | awk 'NR==2{printf "frei=%.1f\\n", $4/1048576}'
if [ ! -e /dev/kvm ]; then echo kvm=fehlt
elif [ -r /dev/kvm ] && [ -w /dev/kvm ]; then echo kvm=ok; else echo kvm=gesperrt; fi
command -v java >/dev/null && echo "java=$(java -version 2>&1 | grep -v JAVA_TOOL_OPTIONS | head -n1)"
[ -x "$ANDROID_HOME/cmdline-tools/latest/bin/sdkmanager" ] && echo "sdk=$ANDROID_HOME"
command -v sudo >/dev/null && sudo -n true 2>/dev/null && echo sudo=ja
for i in "$ANDROID_HOME"/system-images/*/*/*; do [ -d "$i" ] && echo "image=${i#"$ANDROID_HOME"/system-images/}"; done
for i in "$ANDROID_AVD_HOME"/*.ini; do [ -f "$i" ] && { i=${i##*/}; echo "avd=${i%.ini}"; }; done
if [ -x "$ANDROID_HOME/platform-tools/adb" ]; then
  adb devices 2>/dev/null | awk 'NR>1 && NF>=2{print "geraet="$1" "$2}'
fi
true""", 90)
        info = dict(os="?", cores=None, ram=None, disk_frei=None, kvm="fehlt", java=None, sdk=None, sudo=False,
                    images=[], avds=[], geraete=[], emulatoren=[], hinweise=[])
        for line in out.splitlines():
            key, _, value = line.partition("=")
            if key in ("image", "avd"):
                info[key + "s"].append(value.replace("/", ";"))
            elif key == "geraet":
                serial, _, state = value.partition(" ")
                info["geraete"].append(dict(serial=serial, state=state))
                if serial.startswith("emulator-"):
                    info["emulatoren"].append(serial)
            elif key == "cores":
                info[key] = int(value)
            elif key in ("ram", "frei"):
                info["disk_frei" if key == "frei" else key] = float(value)
            elif key == "sudo":
                info[key] = True
            elif key in info:
                info[key] = value
        notes = info["hinweise"]
        if self.container:
            notes.append("Dieser Buildserver ist ein Container: Kompilieren geht, der Android-Emulator nicht. "
                         "Dafür einen Buildserver als VM erstellen.")
        elif info["kvm"] == "fehlt":
            text = ("/dev/kvm fehlt: Der Android-Emulator kann hier nicht laufen, Kompilieren geht. ")
            if self.entry["art"] == "vm":
                text += ("In der Proxmox-Shell prüfen: cat /sys/module/kvm_intel/parameters/nested (AMD: kvm_amd) "
                         f"muss Y oder 1 sein, und CPU-Typ host: qm set {self.entry['vmid']} --cpu host, danach die VM "
                         "ausschalten und neu starten.")
            else:
                text += "Im BIOS die Virtualisierung (VT-x/AMD-V) einschalten; in einer VM verschachtelte Virtualisierung."
            notes.append(text)
        elif info["kvm"] == "gesperrt":
            notes.append("Kein Zugriff auf /dev/kvm. Ausführen: sudo usermod -aG kvm $USER (danach neu anmelden).")
        if not info["java"]:
            notes.append("Java fehlt. Die Android-Installation richtet es ein.")
        if not info["sdk"]:
            notes.append("Android-SDK fehlt. Installieren über die Android-Einrichtung.")
        if not info["sudo"]:
            notes.append("sudo braucht ein Passwort: Systempakete müssen Sie selbst installieren.")
        if info["disk_frei"] is not None and info["disk_frei"] < 20:
            notes.append(f"Nur noch {info['disk_frei']} GB frei. Aufräumen empfohlen.")
        return info

    def usage(self):
        """Schnelle Auslastung für das Webpanel. Nutzt die gemerkte Adresse statt Proxmox zu fragen."""
        if self.entry["art"] == "vm" and not self._shell:
            _, m = self._machine()
            if not (m.get("ip") and m.get("hostkey")):
                raise Fehler(f"Von {self.name} ist noch keine Adresse bekannt.")
            shell = ssh.Ssh(m["ip"], m.get("user", core.USER), m["hostkey"])  # Hostschlüssel wird geprüft
        else:
            shell = self.shell()
        r = shell.run("head -n1 /proc/stat; sleep 0.5; head -n1 /proc/stat; grep -E '^Mem(Total|Available)' "
                      "/proc/meminfo; df -Pk \"$HOME\" | tail -n1", timeout=3)
        lines = r.out.splitlines()
        if r.rc or len(lines) < 5:
            raise Fehler(f"Auslastung von {self.name} nicht lesbar: {r.err.strip()[-200:]}")
        a, b = ([int(x) for x in line.split()[1:9]] for line in lines[:2])
        total = sum(b) - sum(a)
        idle = b[3] + b[4] - a[3] - a[4]
        mem = {x.split(":")[0]: int(x.split()[1]) for x in lines[2:4]}
        disk = lines[4].split()
        gb = 1024 ** 2
        return dict(cpu=round(100 * (total - idle) / total, 1) if total > 0 else 0.0,
                    ram_used=round((mem["MemTotal"] - mem["MemAvailable"]) / gb, 1),
                    ram_total=round(mem["MemTotal"] / gb, 1),
                    disk_used=round(int(disk[2]) / gb, 1), disk_total=round(int(disk[1]) / gb, 1))

    # ---------- Android ----------
    def install_android(self, accept_licenses, api=None, progress=core._still):
        """Richtet JDK und Android-SDK ein. Mehrfach ausführbar."""
        if accept_licenses is not True:
            raise Fehler("Für das Android-SDK gilt Googles Lizenz. Bitte lesen und bestätigen: " + LIZENZ)
        api = _check(re.compile(r"[3-9]\d(\.\d)?"), api or API, "Android-API")
        if "." not in api and int(api) >= 37:
            api += ".0"  # ab Android 17 heißen die Pakete so
        libs = " ".join([] if self.container else EMU_LIBS)
        missing = self._sh(f"""
have() {{ dpkg-query -W -f='${{Status}}' "$1" 2>/dev/null | grep -q 'ok installed'; }}
# JAVA_HOME setzt das Vorspann-Skript, sobald ein JDK 21 oder 17 da ist.
if [ ! -x "$JAVA_HOME/bin/javac" ]; then
  apt-cache show openjdk-21-jdk-headless >/dev/null 2>&1 && echo openjdk-21-jdk-headless || echo openjdk-17-jdk-headless
fi
command -v curl >/dev/null || echo curl
command -v unzip >/dev/null || echo unzip
for p in {libs}; do
  have "$p" && continue
  have "${{p}}t64" && continue
  if apt-cache show "${{p}}t64" >/dev/null 2>&1; then echo "${{p}}t64"; else echo "$p"; fi
done
true""", 120).split()
        if missing:
            if any(not core.PAKET.fullmatch(p) for p in missing):
                raise Fehler("Unerwartete Paketliste vom Buildserver.")
            packages = " ".join(missing)
            if self._sh("command -v sudo >/dev/null && sudo -n true", check=False).rc:
                return dict(fertig=False, hinweis="sudo braucht ein Passwort. Bitte auf dem Buildserver ausführen und "
                            "die Einrichtung danach erneut starten.",
                            befehle=["sudo apt-get update", f"sudo apt-get install -y {packages}"])
            progress("Systempakete werden installiert")
            r = self._job(f"sudo -n env DEBIAN_FRONTEND=noninteractive sh -c 'apt-get update; apt-get install -y "
                          f"--no-install-recommends {packages}'", self.home, 1800, progress)
            self._done(r, "Installation der Systempakete")
        if self._sh('test -x "$ANDROID_HOME/cmdline-tools/latest/bin/sdkmanager"', check=False).rc:
            progress("Kommandozeilenwerkzeuge von Google werden geladen")
            url, sha = _fetch_tools()
            r = self._job(f"""set -e
mkdir -p "$ANDROID_HOME/cmdline-tools"; t=$(mktemp -d "$ANDROID_HOME/cmdline-tools/.neu.XXXXXX")
trap 'rm -rf "$t"' EXIT
curl -fsSL --retry 3 -o "$t/tools.zip" {shlex.quote(url)}
echo {shlex.quote(sha + "  ")}"$t/tools.zip" | sha1sum -c -
unzip -q "$t/tools.zip" -d "$t"
rm -rf "$ANDROID_HOME/cmdline-tools/latest"; mv "$t/cmdline-tools" "$ANDROID_HOME/cmdline-tools/latest"
""", self.home, 1800, progress)
            self._done(r, "Laden der Kommandozeilenwerkzeuge")
        major = api.split(".")[0]
        wanted = ["platform-tools", "emulator", f"platforms;android-{api}", f"build-tools;{major}.0.0",
                  f"system-images;android-{api};google_apis;x86_64"]
        if self.container:  # ohne KVM nutzlos und zusammen mehrere GB groß
            wanted = [p for p in wanted if p != "emulator" and not p.startswith("system-images")]
        progress("Android-SDK wird installiert. Das dauert einige Minuten.")
        # Neuere Werkzeuge reichen an die „Android CLI“ weiter, die ohne diesen Schalter Nutzungsdaten sendet.
        r = self._job('w="$B/android/ohne-metriken"; mkdir -p "$B/android"; printf \'#!/bin/sh\\nexec "%s" --no-metrics "$@"\\n\' '
                      '"$ANDROID_HOME/cmdline-tools/latest/bin/android" >"$w"; chmod 700 "$w"; export ANDROID_CLI_BIN="$w"; '
                      'yes | sdkmanager --sdk_root="$ANDROID_HOME" --licenses >/dev/null && '
                      f'yes | sdkmanager --sdk_root="$ANDROID_HOME" {shlex.join(wanted)}', self.home, 3600, progress)
        self._done(r, "sdkmanager")
        return dict(fertig=True, api=api, pakete=wanted, sdk=f"{self.base}/android-sdk", befehle=[])

    @staticmethod
    def _done(result, what):
        if result["rc"] != 0:
            raise Fehler(f"{what} fehlgeschlagen (Code {result['rc']}):\n{result['log'][-1500:]}")

    # ---------- Projekte ----------
    def _project(self, slug):
        return f"{self.base}/projekte/{_check(SLUG, slug, 'Projekt')}"

    def sync(self, project_dir, project_name=None):
        """Überträgt das Projekt. Dateien, die lokal entfallen sind, werden auch dort entfernt; Build-Ergebnisse
        und Caches bleiben."""
        source = Path(project_dir).resolve()
        if not source.is_dir():
            raise Fehler(f"{source} ist kein Ordner.")
        slug = project_slug(source, project_name)
        target = self._project(slug)
        q, manifest = shlex.quote(target), shlex.quote(target + ".dateien")
        names = [str(f.relative_to(source)) for f in ssh.project_files(source) if f.name != "local.properties"]
        old = self._sh(f"cat {manifest} 2>/dev/null || true").split("\0")
        stale = [n for n in set(old) - set(names)
                 if n and not n.startswith("/") and ".." not in n.split("/")]
        if stale:
            self._sh(f"cd {q} 2>/dev/null || exit 0\nrm -f -- {shlex.join(stale)}", 300)
        self.shell().put(source, target)
        # local.properties zeigt auf das SDK des eigenen Rechners.
        self._sh(f"rm -f {q}/local.properties")
        self.shell().ok(f"cat > {manifest}", "\0".join(names))
        return dict(slug=slug, pfad=target, dateien=len(names))

    def run(self, slug, command, timeout=3600, progress=core._still):
        """Führt einen Befehl im Projektordner aus und übersteht Verbindungsabbrüche."""
        folder = self._project(slug)
        if self._sh(f"test -d {shlex.quote(folder)}", check=False).rc:
            raise Fehler(f"Das Projekt {slug} liegt nicht auf dem Buildserver. Zuerst übertragen.")
        return self._job(str(command), folder, timeout, progress)

    def artifacts(self, slug):
        q = shlex.quote(self._project(slug))
        out = self._sh(f"cd {q} 2>/dev/null || exit 0\n"
                       "find . -type f \\( -name '*.apk' -o -name '*.aab' \\) -printf '%s\\t%P\\0'", 120)
        found = [x.split("\t", 1) for x in out.split("\0") if "\t" in x]
        return sorted((dict(pfad=p, groesse_mb=round(int(s) / 1024 ** 2, 2)) for s, p in found), key=lambda x: x["pfad"])

    def _inside(self, root, rel):
        """Löst rel unterhalb von root auf dem Server auf. Symlinks dürfen nicht hinausführen."""
        rel = str(rel)
        if not rel or rel.startswith(("/", "-")) or ".." in rel.split("/") or any(c in rel for c in "\0\n\r"):
            raise Fehler(f"Ungültiger Pfad: {rel[:100]!r}")
        r = self._sh(f"root=$(realpath -e -- {shlex.quote(root)}) && p=$(realpath -e -- {shlex.quote(root + '/' + rel)})"
                     " || exit 3\n"
                     'case "$p" in "$root"/*) [ -f "$p" ] && printf %s "$p" || exit 3;; *) exit 4;; esac', check=False)
        if r.rc or not r.out:
            raise Fehler(f"{rel} gibt es dort nicht oder der Pfad führt aus dem Ordner hinaus.")
        return r.out

    def fetch(self, slug, relpath, localdir):
        remote = self._inside(self._project(slug), relpath)
        return str(self.shell().get(remote, Path(localdir) / Path(relpath).name, timeout=900))

    # ---------- Emulator und Geräte ----------
    def _adb(self, serial, *args, timeout=60):
        serial = _check(SERIAL, serial, "Gerät")
        return self._sh(f"adb -s {serial} {shlex.join(map(str, args))}", timeout)

    def _device(self, serial, command, timeout=60):
        """„adb shell“ gibt die Zeile an die Shell des Geräts weiter; command ist dafür schon maskiert."""
        return self._adb(serial, "shell", command, timeout=timeout)

    def devices(self):
        out = self._sh("command -v adb >/dev/null || exit 9\nadb devices -l", check=False)
        if out.rc:
            raise Fehler("adb fehlt auf dem Buildserver. Zuerst die Android-Einrichtung ausführen.")
        found = []
        for line in out.out.splitlines():
            parts = line.split()
            if len(parts) >= 2 and not line.startswith(("List of", "*")):
                extra = dict(p.split(":", 1) for p in parts[2:] if ":" in p)
                found.append(dict(serial=parts[0], state=parts[1], model=extra.get("model", "")))
        return found

    def _no_container(self):
        if self.container:
            raise Fehler(f"{self.name} ist ein Container und kann nur kompilieren. Für den Emulator einen Buildserver "
                         "als VM erstellen oder ein echtes Gerät verwenden.")

    def _require_kvm(self):
        self._no_container()
        if self._sh("test -r /dev/kvm && test -w /dev/kvm", check=False).rc:
            raise Fehler("Ohne Zugriff auf /dev/kvm läuft der Android-Emulator nicht brauchbar. Kompilieren geht "
                         "weiterhin. Abhilfe: verschachtelte Virtualisierung und CPU-Typ host (Proxmox), "
                         "sudo usermod -aG kvm $USER, oder ein echtes Gerät per adb. Details zeigt die Prüfung.")

    def avd_create(self, name, api=None, device="pixel_7"):
        self._no_container()
        name, device = _check(AVD, name, "Emulatorname"), _check(DEVICE, device, "Gerätetyp")
        api = _check(re.compile(r"[3-9]\d(\.\d)?"), api or API, "Android-API")
        if "." not in api and int(api) >= 37:
            api += ".0"
        package = f"system-images;android-{api};google_apis;x86_64"
        if self._sh(f'test -d "$ANDROID_HOME/system-images/android-{api}/google_apis/x86_64"', check=False).rc:
            raise Fehler(f"Das Systemabbild für API {api} fehlt. Zuerst die Android-Einrichtung mit dieser API ausführen.")
        r = self._sh(f'mkdir -p "$ANDROID_AVD_HOME"; [ -e "$ANDROID_AVD_HOME/{name}.ini" ] && exit 7\n'
                     f"echo no | avdmanager create avd -n {name} -k {shlex.quote(package)} -d {shlex.quote(device)}",
                     300, check=False)
        if r.rc == 7:
            raise Fehler(f"Den Emulator {name} gibt es schon.")
        if r.rc:
            raise Fehler("avdmanager fehlgeschlagen:\n" + (r.err or r.out).strip()[-1000:])
        return dict(name=name, api=api, device=device)

    def _running(self):
        """Laufende Emulatoren als {Name: Seriennummer}."""
        out = self._sh("for s in $(adb devices | awk '/^emulator-/{print $1}'); do\n"
                       'echo "$s $(adb -s "$s" emu avd name 2>/dev/null | head -n1 | tr -d \'\\r\')"; done', 60)
        return {p[1]: p[0] for p in (x.split() for x in out.splitlines()) if len(p) == 2}

    def emulator_start(self, name, timeout=300, progress=core._still):
        name = _check(AVD, name, "Emulatorname")
        self._require_kvm()
        if self._sh(f'test -f "$ANDROID_AVD_HOME/{name}.ini" && command -v emulator >/dev/null', check=False).rc:
            raise Fehler(f"Den Emulator {name} gibt es nicht. Zuerst anlegen.")
        running = self._running()
        if name in running:
            return dict(name=name, serial=running[name])
        used = {d["serial"] for d in self.devices()}
        port = next((p for p in range(5554, 5586, 2) if f"emulator-{p}" not in used), None)
        if not port:
            raise Fehler("Es laufen schon zu viele Emulatoren.")
        serial, folder = f"emulator-{port}", f'"$B/logs/emulator-{name}"'
        self._sh(f"d={folder}; mkdir -p \"$d\"\n"
                 f"setsid nohup emulator -avd {name} -port {port} -no-window -no-audio -no-boot-anim -no-snapshot-save -no-metrics "
                 '-gpu swiftshader >"$d/log" 2>&1 </dev/null &\necho $! >"$d/pid"')
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            state = self._sh(f'kill -0 "$(cat {folder}/pid)" 2>/dev/null || {{ echo tot; exit 0; }}\n'
                             f"adb -s {serial} shell getprop sys.boot_completed 2>/dev/null || true", 30).strip()
            if state == "1":
                return dict(name=name, serial=serial)
            if state == "tot":
                break
            progress("Emulator startet")
            time.sleep(3)
        log = self._sh(f"tail -n 20 {folder}/log", check=False).out
        self._sh(f'kill "$(cat {folder}/pid)" 2>/dev/null || true')
        raise Fehler(f"Der Emulator {name} ist nicht gestartet.\n{log[-1500:]}")

    def emulator_stop(self, serial):
        if not str(serial).startswith("emulator-"):
            raise Fehler("Beendet werden nur Emulatoren.")
        self._adb(serial, "emu", "kill")

    def install(self, serial, apk_rel):
        """apk_rel: Pfad unterhalb von ~/testumgebung/projekte, also „<Projekt>/…/app.apk“."""
        if not str(apk_rel).endswith(".apk"):
            raise Fehler("Installiert werden nur .apk-Dateien.")
        apk = self._inside(f"{self.base}/projekte", apk_rel)
        out = self._adb(serial, "install", "-r", "-t", apk, timeout=600)
        if "Success" not in out:
            raise Fehler("Installation fehlgeschlagen: " + out.strip()[-500:])
        return dict(installiert=str(apk_rel))

    def launch(self, serial, package):
        package = _check(PACKAGE, package, "Paketname")
        out = self._device(serial, f"monkey -p {package} -c android.intent.category.LAUNCHER 1 2>&1")
        if "No activities found" in out or "monkey aborted" in out:
            raise Fehler(f"{package} hat keine startbare Oberfläche oder ist nicht installiert.")

    def screenshot(self, serial):
        serial = _check(SERIAL, serial, "Gerät")
        # base64, weil die SSH-Ausgabe als Text gelesen wird
        out = self._sh(f"set -o pipefail; adb -s {serial} exec-out screencap -p | base64 -w0", 60)
        try:
            png = base64.b64decode(out, validate=True)
        except binascii.Error:
            png = b""
        if not png.startswith(b"\x89PNG"):
            raise Fehler("Kein Bildschirmfoto erhalten.")
        return png

    def tap(self, serial, x, y):
        self._device(serial, f"input tap {_int(x, 'x')} {_int(y, 'y')}")

    def swipe(self, serial, x1, y1, x2, y2, ms=300):
        values = [_int(v, "Koordinate") for v in (x1, y1, x2, y2)] + [_int(ms, "Dauer in ms", 1, 60000)]
        self._device(serial, "input swipe " + " ".join(map(str, values)), 90)

    def text(self, serial, text):
        commands = _input_commands(str(text))
        if commands:
            self._device(serial, " && ".join(commands), 180)

    def key(self, serial, key):
        key = str(key).upper().removeprefix("KEYCODE_")
        key = _check(re.compile(r"[A-Z0-9_]{1,40}"), key, "Taste")
        self._device(serial, f"input keyevent {key if key.isdigit() and len(key) > 1 else 'KEYCODE_' + key}")

    def ui(self, serial):
        """Sichtbare Elemente mit Text, Kennung und Mittelpunkt."""
        out = self._device(serial, "uiautomator dump /sdcard/window_dump.xml >/dev/null && "
                           "cat /sdcard/window_dump.xml", 90)
        return _simplify_ui(out)

    def logcat(self, serial, lines=200, package=None):
        lines = _int(lines, "Zeilen", 1, 5000)
        if not package:
            return self._device(serial, f"logcat -d -t {lines}")
        package = _check(PACKAGE, package, "Paketname")
        # Läuft die App nicht (z. B. nach einem Absturz), zählen die Zeilen, die ihren Namen nennen.
        return self._device(serial, f"p=$(pidof -s {package}); if [ -n \"$p\" ]; then logcat -d -t {lines} --pid=$p; "
                            f"else logcat -d | grep -F {package} | tail -n {lines}; fi")

    # ---------- Aufräumen ----------
    def cleanup_list(self, general=False):
        out = self._sh("""
cd "$B" 2>/dev/null || exit 0
item() {
  run=0
  p=$(cat "$1/pid" 2>/dev/null) && [ ! -f "$1/rc" ] && kill -0 "$p" 2>/dev/null && run=1
  case "$1" in avd/*) n=${1#avd/}; ps -eo args= | grep -E -- "-avd ${n%.avd}( |$)" | grep -qv grep && run=1;; esac
  stamp="$1"; [ -e "$1.dateien" ] && stamp="$1.dateien"; [ -e "$1/log" ] && stamp="$1/log"
  printf '%s\\t%s\\t%s\\t%s\\n' "$1" "$(du -sk "$1" 2>/dev/null | cut -f1)" "$(stat -c %Y "$stamp")" "$run"
}
for d in projekte/* logs/* avd/*.avd gradle; do
  [ -d "$d" ] && [ ! -L "$d" ] && item "$d"
done
true""", 600)
        now, items, busy = time.time(), [], False
        groups = dict(projekte="Projektkopie", logs="Build-Log", avd="Emulator", gradle="Gradle-Cache")
        for line in out.splitlines():
            parts = line.split("\t")
            if len(parts) != 4 or not CLEAN_ID.fullmatch(parts[0]):
                continue
            ident, kb, stamp, running = parts
            if running == "1":
                busy = True
                continue
            kind, _, label = ident.partition("/")
            items.append(dict(id=ident, name=label.removesuffix(".avd") or "gradle", gruppe=groups[kind],
                              groesse_gb=round(int(kb or 0) / 1024 ** 2, 3),
                              alter_stunden=round((now - int(stamp)) / 3600, 1),
                              befehl=f"rm -rf ~/testumgebung/{ident}"))
        if busy:  # ein laufender Build oder Emulator braucht den Cache
            items = [x for x in items if x["id"] != "gradle"]
        items.sort(key=lambda x: (x["gruppe"], -x["alter_stunden"]))
        if general:
            found = self._sh("""
command -v docker >/dev/null && echo docker 0
command -v apt-get >/dev/null && echo "apt $(du -sk /var/cache/apt 2>/dev/null | cut -f1)"
command -v journalctl >/dev/null && echo "journal $(du -sk /var/log/journal 2>/dev/null | cut -f1)"
true""", 120)
            for line in found.splitlines():
                kind, _, kb = line.partition(" ")
                ident = f"allgemein:{kind}"
                if ident in GENERAL:
                    title, command = GENERAL[ident]
                    size = round(int(kb) / 1024 ** 2, 3) if kb.isdigit() and kind != "docker" else None
                    items.append(dict(id=ident, name=title, gruppe="Allgemein", groesse_gb=size, alter_stunden=None,
                                      befehl=command))
        return items

    def cleanup(self, ids, progress=core._still):
        """Löscht genau die übergebenen Einträge, die jetzt noch in der Liste stehen. Vorher muss gefragt worden sein."""
        allowed = {x["id"]: x for x in self.cleanup_list(any(str(i).startswith("allgemein:") for i in ids))}
        out = []
        for i in ids:
            item = allowed.get(i)
            try:
                if not item:
                    raise Fehler("steht nicht mehr zur Auswahl")
                progress(f"{item['name']} wird aufgeräumt")
                if i in GENERAL:
                    r = self._sh("sudo -n " + GENERAL[i][1].removeprefix("sudo "), 900, check=False)
                    if r.rc:
                        raise Fehler(f"nicht möglich, bitte selbst ausführen: {GENERAL[i][1]}\n{r.err.strip()[-300:]}")
                else:
                    self._delete(i)
                out.append(dict(id=i, name=item["name"], ok=True))
            except Fehler as err:
                out.append(dict(id=i, name=item["name"] if item else str(i), ok=False, fehler=str(err)))
        return out

    def _delete(self, ident):
        """Der Ordner muss auch nach dem Auflösen aller Symlinks an seinem Platz unterhalb von testumgebung liegen."""
        kind, _, label = ident.partition("/")
        extra = {"projekte": f"{ident}.dateien", "avd": ident.removesuffix(".avd") + ".ini"}.get(kind)
        self._sh(f"""
B=$(realpath -e -- "$B") || exit 3
t={shlex.quote(ident)}
parent=$(realpath -e -- "$B/{kind if label else '.'}") || exit 3
[ "$parent" = "{'$B/' + kind if label else '$B'}" ] || {{ echo "Symlink im Pfad" >&2; exit 4; }}
[ -d "$B/$t" ] && [ ! -L "$B/$t" ] || exit 3
rm -rf --one-file-system -- "$B/$t"
{f'rm -f -- "$B/"{shlex.quote(extra)}' if extra else ''}""", 900)

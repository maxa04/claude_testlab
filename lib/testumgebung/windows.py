"""Windows-11-Vorlage: unbeaufsichtigte Installation, Einrichtung in der VM, Sysprep.

Kennwort: Die automatische Anmeldung braucht eines. Je Vorlage wird es zufällig erzeugt, nie protokolliert und
nirgends lokal gespeichert. Es steht aber im Klartext im Antwort-ISO auf dem Server-Speicher, in der VM
(C:\\testumgebung\\klon.xml bis zum ersten Start eines Klons) und in der Registry (Winlogon). Es schützt nur eine
Wegwerf-Testmaschine, die per SSH ausschließlich mit Schlüssel erreichbar ist."""
import hashlib
import re
import secrets
import time
from urllib.parse import quote
from xml.sax.saxutils import escape

from . import ssh
from .config import Fehler

LABEL = "TUANTWORT"
DIR = r"C:\testumgebung"
# Von Microsoft veröffentlichte Installationsschlüssel (GVLK). Sie wählen nur die Edition und aktivieren nichts:
# https://learn.microsoft.com/windows-server/get-started/kms-client-activation-keys
EDITIONS = {
    "Windows 11 Pro": "W269N-WFGWX-YVC9B-4J6C9-T83GX",
    "Windows 11 Pro N": "MH37W-N47XK-V7XM9-C7227-GCQG9",
    "Windows 11 Pro for Workstations": "NRG8B-VKK3Q-CXVCJ-9G2XF-6Q84J",
    "Windows 11 Pro Education": "6TP4R-GNPTD-KYYHQ-7B7DP-J447Y",
    "Windows 11 Education": "NW6C2-QMPVW-D7KKK-3GKT6-VCFB2",
    "Windows 11 Enterprise": "NPPR9-FWDCX-D2C8J-H872K-2YT43",
}
INSTALL_TIMEOUT, STALL, SYSPREP_TIMEOUT, BOOT_KEYS = 90 * 60, 30 * 60, 40 * 60, 30
DRIVES = ("ide0", "ide2", "sata0")  # VirtIO, Windows, Antworten


def _still(_text):
    pass


# ---------- ISOs ----------
def _isos(env):
    """Alle ISO-Dateien auf allen Speichern, die der Account sehen darf."""
    out = []
    for s in env.client.get(f"/nodes/{env.node}/storage"):
        if "iso" in str(s.get("content", "")).split(","):
            try:
                out += [v["volid"] for v in
                        env.client.get(f"/nodes/{env.node}/storage/{s['storage']}/content", content="iso")]
            except Fehler:
                pass
    return sorted(out)


def _file(volid):
    return volid.split("/")[-1].lower()


def list_isos(env):
    """Zur Auswahl stehende ISOs: {"windows": [...], "virtio": [...]} mit Volume-IDs."""
    found = _isos(env)
    virtio = [v for v in found if _file(v).startswith("virtio-win")]
    rest = [v for v in found if v not in virtio and not _file(v).startswith("testumgebung-")]
    return dict(windows=[v for v in rest if "win" in _file(v)] or rest, virtio=virtio)


def _check_isos(env, iso, virtio_iso):
    choice, found = list_isos(env), _isos(env)
    for volid, kind, label in ((iso, "windows", "Windows-ISO"), (virtio_iso, "virtio", "VirtIO-ISO (virtio-win*.iso)")):
        fits = str(volid).lower().endswith(".iso") and \
            (_file(volid).startswith("virtio-win") == (kind == "virtio")) and not _file(volid).startswith("testumgebung-")
        if volid not in found or not fits:
            raise Fehler(f"{volid} ist kein nutzbares {label} auf dem Server. Zur Auswahl: "
                         f"{', '.join(choice[kind]) or 'nichts. Bitte zuerst in Proxmox hochladen'}")


# ---------- Vorlage erstellen ----------
def create_template(env, name, iso, virtio_iso, cores=None, ram=None, disk=None, language="de-DE",
                    edition="Windows 11 Pro", progress=_still):
    """Erstellt eine Windows-11-Vorlage aus ISOs, die schon auf dem Server liegen."""
    if edition not in EDITIONS:
        raise Fehler(f"Edition {edition!r} geht nicht. Möglich: {', '.join(EDITIONS)}")
    if not re.fullmatch(r"[a-z]{2,3}-[A-Z]{2}", language):
        raise Fehler("Sprache bitte wie de-DE oder en-US angeben. Sie muss zur Sprache des ISOs passen.")
    _check_isos(env, iso, virtio_iso)
    size = env._size("windows-ui", cores, ram, disk)
    name = env._stem(name, "cv")
    entry = env.new_entry(name, "claude-fest", "vorlage", "windows", zweck="windows-ui", aufbau="erstellen",
                          groesse=size, desktop=True, edition=edition, sprache=language)
    with env.hold(entry):
        return _create(env, entry, size, iso, virtio_iso, progress)


def _create(env, entry, size, iso, virtio_iso, progress):
    language, edition = entry["sprache"], entry["edition"]
    files = answer_files(entry, ssh.public_key(), "Tu1!" + secrets.token_urlsafe(12), language, edition)
    progress("Antwort-ISO wird gebaut und hochgeladen")
    answer = env.make_iso(files, LABEL, progress)
    store = env.cfg["disk_storage"]
    fmt = ",format=qcow2" if env._storage(store).get("type") in ("dir", "nfs", "cifs", "cephfs") else ""
    params = {**env.base_params(entry, size["cores"], size["ram"]),
              "ostype": "win11", "bios": "ovmf", "machine": "q35",
              "efidisk0": f"{store}:1,efitype=4m,pre-enrolled-keys=1{fmt}",
              "tpmstate0": f"{store}:1,version=v2.0",
              "scsi0": f"{store}:{size['disk']},discard=on,ssd=1,iothread=1{fmt}",
              "ide0": f"{virtio_iso},media=cdrom", "ide2": f"{iso},media=cdrom", "sata0": f"{answer},media=cdrom",
              # Platte zuerst: Solange sie leer ist, startet die CD, danach das installierte Windows.
              "boot": "order=scsi0;ide2"}
    progress("VM wird erstellt")
    vmid = env._new(lambda i: env.client.post(f"/nodes/{env.node}/qemu", vmid=i, **{**params, "name": entry["name"]}), entry)
    return finish(env, vmid, progress)


def finish(env, vmid, progress=_still):
    """Führt eine Windows-VM im Aufbau zu Ende. Setzt nach einem Abbruch beim gemerkten Schritt fort."""
    vmid, e = env.entry(vmid, "vorlage")
    if not e.get("aufbau"):
        raise Fehler(f"{e['name']} ist schon fertig.")
    env.verify(vmid, e)
    stage = e["aufbau"]
    if stage in ("erstellen", "installieren"):
        state = env._state(vmid)
        # „erstellen“: Der Tastendruck wurde noch nicht gesendet, also neu starten.
        if stage == "erstellen" and state == "running":
            env.power(vmid, "stop")
            state = "stopped"
        if state != "running":
            env.power(vmid, "start")
            _press_boot_key(env, vmid, progress)
        env.registry.update(vmid, aufbau="installieren")
        _await_install(env, vmid, e["name"], progress)
        env.ssh(vmid, 900, progress).wait(600, progress)
        stage = env.registry.update(vmid, aufbau="verallgemeinern")["aufbau"]
    if stage in ("verallgemeinern", "sysprep"):
        _generalize(env, vmid, e["name"], stage, progress)
    return env._probe_and_list(vmid, progress)


def _press_boot_key(env, vmid, progress):
    """„Press any key to boot from CD“: in den ersten Sekunden wiederholt Enter senden."""
    progress("Windows-Setup wird von der CD gestartet")
    end, problem, sent = time.monotonic() + BOOT_KEYS, None, False
    while time.monotonic() < end:
        try:
            with env.console(vmid) as c:
                while time.monotonic() < end:
                    c.key("enter")
                    sent = True
                    time.sleep(1)
        except Fehler as err:
            problem = err
            time.sleep(1)
    if not sent:
        raise Fehler(f"Die Konsole nimmt keine Tasten an: {problem} Danach einfach fortsetzen.")


def _guest_file(env, vmid, path):
    """Datei über den Guest Agent lesen; None, solange Agent oder Datei fehlen."""
    try:
        return str(env._agent(vmid, "file-read", file=path).get("content", "")).lstrip("\ufeff\xef\xbb\xbf").strip()
    except Fehler as e:
        if getattr(e, "status", 0) == 403:
            raise
        return None


def _screen(env, vmid):
    try:
        with env.console(vmid) as c:
            return hashlib.sha256(c.screenshot()[0]).digest()
    except Fehler:
        return None


def _await_install(env, vmid, name, progress):
    hint = (f"Bitte die Konsole von {name} in Proxmox ansehen. Hängt sie bei „Press any key“ oder im UEFI-Menü: "
            "VM stoppen und fortsetzen. Sonst genügt Fortsetzen, sobald Windows weiterläuft.")
    start = changed = looked = time.monotonic()
    screen = None
    while True:
        result = _guest_file(env, vmid, DIR + r"\ergebnis.txt")
        if result:
            if result.startswith("ok"):
                return
            raise Fehler(f"Die Einrichtung in Windows ist fehlgeschlagen:\n{result[-1500:]}\nNach Beheben der Ursache "
                         f"in der VM als Administrator ausführen: powershell -ExecutionPolicy Bypass -File "
                         f"{DIR}\\setup.ps1 und danach fortsetzen.")
        stage = _guest_file(env, vmid, DIR + r"\stand.txt")
        now = time.monotonic()
        minutes = int((now - start) / 60)
        progress(f"Windows wird {'eingerichtet: ' + stage if stage else 'installiert'} ({minutes} min)")
        if stage:
            changed = now
        elif now - looked >= 60:
            looked, seen = now, _screen(env, vmid)
            if seen != screen:
                screen, changed = seen, now
        if env._state(vmid) == "stopped":
            raise Fehler(f"{name} wurde während der Installation ausgeschaltet. Fortsetzen startet sie wieder.")
        if now - changed > STALL:
            raise Fehler(f"Seit {STALL // 60} Minuten ändert sich am Bildschirm nichts. {hint}")
        if now - start > INSTALL_TIMEOUT:
            raise Fehler(f"Windows ist nach {INSTALL_TIMEOUT // 60} Minuten noch nicht fertig. {hint}")
        time.sleep(15)


def _generalize(env, vmid, name, stage, progress):
    if stage == "verallgemeinern":
        if env._state(vmid) != "running":
            env.power(vmid, "start")
        shell = env.ssh(vmid, 900, progress)
        shell.wait(600, progress)
        progress("Sysprep wird gestartet")
        shell.ok(rf"del /q {DIR}\sysprep.txt 2>nul & schtasks /run /tn tu-sysprep")
        env.registry.update(vmid, aufbau="sysprep")
    start = time.monotonic()
    while env._state(vmid) != "stopped":
        result = _guest_file(env, vmid, DIR + r"\sysprep.txt")
        waited = time.monotonic() - start
        if result and result.startswith("fehler") or not result and waited > 600:
            # Das Skript erzeugt nach einem Fehler neue SSH-Hostschlüssel.
            env.registry.update(vmid, aufbau="verallgemeinern", hostkey=None)
            why = result or "Die Aufgabe ist nicht gestartet. Ist der Benutzer tester angemeldet?"
            raise Fehler(f"Sysprep in {name} ist fehlgeschlagen:\n{why[-1500:]}\nUrsache in der VM beheben und fortsetzen.")
        if waited > SYSPREP_TIMEOUT:
            raise Fehler(f"{name} fährt nach Sysprep nicht herunter. Bitte die Konsole ansehen und dann fortsetzen.")
        progress("Sysprep läuft, danach schaltet sich Windows aus")
        time.sleep(10)
    _detach(env, vmid, progress)
    if env.cfg.get("isolate"):
        env._isolate(vmid)
    env._to_template(vmid, progress)


def _detach(env, vmid, progress):
    """Entfernt die CD-Laufwerke und, wenn erlaubt, das Antwort-ISO mit dem Kennwort vom Speicher."""
    progress("Installationsmedien werden entfernt")
    current = env._config(vmid)
    answer = str(current.get("sata0", "")).split(",")[0]
    changes = dict(boot="order=scsi0")
    if drives := [d for d in DRIVES if d in current]:
        changes["delete"] = ",".join(drives)
    env.client.put(env._vm(vmid, "/config"), **changes)
    if _file(answer).startswith("testumgebung-"):
        try:
            env.client.wait(env.client.delete(
                f"/nodes/{env.node}/storage/{answer.split(':')[0]}/content/{quote(answer, safe='')}"))
        except Fehler:
            progress(f"Antwort-ISO bleibt liegen, nur der Administrator kann es löschen: pvesm free {answer}")


# ---------- Programme starten ----------
def launch(shell, command):
    """Startet command (cmd-Syntax) in der sichtbaren Sitzung des angemeldeten Benutzers. Gibt die Logdatei zurück."""
    if shell.run(rf"cmd /c if exist {DIR}\tu-start.ps1 (exit 0) else (exit 1)").rc:
        raise Fehler("Programme sichtbar starten geht nur mit Windows-Vorlagen, die das Plugin erstellt hat. "
                     "Bei dieser Vorlage bitte über die Konsole bedienen (bildschirm).")
    out = shell.ok(rf"powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -File {DIR}\tu-start.ps1",
                   command, timeout=120).strip()
    if not out:
        raise Fehler("Der Starthelfer in der VM hat keine Logdatei genannt.")
    return out.splitlines()[-1].strip()


# ---------- Antwortdateien ----------
def _component(name, body):
    return (f'<component name="{name}" processorArchitecture="amd64" publicKeyToken="31bf3856ad364e35" '
            f'language="neutral" versionScope="nonSxS">{body}</component>')


def _unattend(passes):
    body = "".join(f'<settings pass="{name}">{"".join(parts)}</settings>\n' for name, parts in passes.items())
    return ('<?xml version="1.0" encoding="utf-8"?>\n<unattend xmlns="urn:schemas-microsoft-com:unattend" '
            'xmlns:wcm="http://schemas.microsoft.com/WMIConfig/2002/State">\n' + body + "</unattend>\n")


def _locale(language, pe=False):
    values = (f"<InputLocale>0407:00000407</InputLocale><SystemLocale>{language}</SystemLocale>"
              f"<UILanguage>{language}</UILanguage><UserLocale>{language}</UserLocale>")
    if pe:
        return _component("Microsoft-Windows-International-Core-WinPE",
                          f"<SetupUILanguage><UILanguage>{language}</UILanguage></SetupUILanguage>{values}")
    return _component("Microsoft-Windows-International-Core", values)


def _no_bitlocker():
    """Die automatische Geräteverschlüsselung würde Sysprep scheitern lassen."""
    return _component("Microsoft-Windows-SecureStartup-FilterDriver",
                      "<PreventDeviceEncryption>true</PreventDeviceEncryption>")


def _oobe(password, command):
    pw = f"<Value>{escape(password)}</Value><PlainText>true</PlainText>"
    return _component("Microsoft-Windows-Shell-Setup", (
        "<OOBE><HideEULAPage>true</HideEULAPage><HideOnlineAccountScreens>true</HideOnlineAccountScreens>"
        "<HideOEMRegistrationScreen>true</HideOEMRegistrationScreen>"
        "<HideWirelessSetupInOOBE>true</HideWirelessSetupInOOBE><ProtectYourPC>3</ProtectYourPC></OOBE>"
        '<UserAccounts><LocalAccounts><LocalAccount wcm:action="add"><Name>tester</Name><DisplayName>tester'
        f"</DisplayName><Group>Administrators</Group><Password>{pw}</Password></LocalAccount></LocalAccounts>"
        f"</UserAccounts><AutoLogon><Enabled>true</Enabled><Username>tester</Username><Password>{pw}</Password>"
        "<LogonCount>999999</LogonCount></AutoLogon><TimeZone>W. Europe Standard Time</TimeZone>"
        '<FirstLogonCommands><SynchronousCommand wcm:action="add"><Order>1</Order>'
        f"<CommandLine>{escape(command)}</CommandLine></SynchronousCommand></FirstLogonCommands>"))


def _autounattend(password, language, edition):
    paths = [rf"{d}:\{folder}\w11\amd64" for d in "DEFGHIJKLMNOPQRSTUVWXYZ"
             for folder in ("vioscsi", "viostor", "NetKVM", "Balloon")]
    drivers = "".join(f'<PathAndCredentials wcm:action="add" wcm:keyValue="{i}"><Path>{p}</Path></PathAndCredentials>'
                      for i, p in enumerate(paths, 1))
    create = "".join(f'<CreatePartition wcm:action="add"><Order>{i}</Order><Type>{t}</Type>{s}</CreatePartition>'
                     for i, t, s in ((1, "EFI", "<Size>300</Size>"), (2, "MSR", "<Size>16</Size>"),
                                     (3, "Primary", "<Extend>true</Extend>")))
    modify = "".join(f'<ModifyPartition wcm:action="add"><Order>{i}</Order><PartitionID>{n}</PartitionID>{v}'
                     "</ModifyPartition>" for i, n, v in (
                         (1, 1, "<Format>FAT32</Format><Label>System</Label>"),
                         (2, 3, "<Format>NTFS</Format><Label>Windows</Label><Letter>C</Letter>")))
    setup = (
        f'<DiskConfiguration><Disk wcm:action="add"><DiskID>0</DiskID><WillWipeDisk>true</WillWipeDisk>'
        f"<CreatePartitions>{create}</CreatePartitions><ModifyPartitions>{modify}</ModifyPartitions></Disk>"
        "</DiskConfiguration><ImageInstall><OSImage><InstallFrom><MetaData wcm:action=\"add\"><Key>/IMAGE/NAME</Key>"
        f"<Value>{escape(edition)}</Value></MetaData></InstallFrom><InstallTo><DiskID>0</DiskID>"
        "<PartitionID>3</PartitionID></InstallTo></OSImage></ImageInstall><UserData><ProductKey>"
        f"<Key>{EDITIONS[edition]}</Key><WillShowUI>OnError</WillShowUI></ProductKey><AcceptEula>true</AcceptEula>"
        "</UserData>")
    command = ('powershell -NoProfile -ExecutionPolicy Bypass -Command "'
               f"$d=(Get-Volume -FileSystemLabel {LABEL}).DriveLetter; New-Item -ItemType Directory -Force {DIR}|Out-Null; "
               f"Copy-Item ($d+':\\*') {DIR} -Recurse -Force; & {DIR}\\setup.ps1\"")
    return _unattend({
        "windowsPE": [_locale(language, pe=True),
                      _component("Microsoft-Windows-PnpCustomizationsWinPE", f"<DriverPaths>{drivers}</DriverPaths>"),
                      _component("Microsoft-Windows-Setup", setup)],
        "specialize": [_no_bitlocker()],
        "oobeSystem": [_locale(language), _no_bitlocker(), _oobe(password, command)]})


def _clone_unattend(password, language):
    command = rf"powershell -NoProfile -ExecutionPolicy Bypass -File {DIR}\klon.ps1"
    return _unattend({
        "specialize": [_component("Microsoft-Windows-Shell-Setup", "<ComputerName>*</ComputerName>"), _no_bitlocker()],
        "oobeSystem": [_locale(language), _no_bitlocker(), _oobe(password, command)]})


def answer_files(entry, public_key, password, language="de-DE", edition="Windows 11 Pro"):
    """Inhalt des Antwort-ISOs. Enthält das Kennwort, siehe Modulbeschreibung."""
    if edition not in EDITIONS:
        raise Fehler(f"Edition {edition!r} geht nicht. Möglich: {', '.join(EDITIONS)}")
    key = " ".join(public_key.split()).replace("'", "''")
    return {
        "autounattend.xml": _autounattend(password, language, edition),
        "klon.xml": _clone_unattend(password, language),
        "setup.ps1": SETUP.replace("@@KEY@@", key).replace("@@ID@@", entry["id"]),
        "klon.ps1": KLON,
        "aufgaben.ps1": AUFGABEN,
        "anmeldung.ps1": ANMELDUNG,
        "sysprep.ps1": SYSPREP,
        "tu-start.ps1": TU_START,
    }


# ---------- Skripte in der VM (Windows PowerShell 5.1, deshalb nur ASCII) ----------
AUFGABEN = r"""# Geplante Aufgaben fuer den sichtbaren Desktop des angemeldeten Benutzers.
function Aufgabe($name, $skript, $level, $trigger) {
    $p = @{
        TaskName  = $name
        Action    = New-ScheduledTaskAction -Execute 'conhost.exe' -Argument "--headless powershell.exe -NoProfile -ExecutionPolicy Bypass -File C:\testumgebung\$skript"
        Principal = New-ScheduledTaskPrincipal -UserId "$env:COMPUTERNAME\tester" -LogonType Interactive -RunLevel $level
        Settings  = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero)
        Force     = $true
    }
    if ($trigger) { $p.Trigger = $trigger }
    Register-ScheduledTask @p | Out-Null
}
Aufgabe 'tu-anmeldung' 'anmeldung.ps1' 'Limited' (New-ScheduledTaskTrigger -AtLogOn -User "$env:COMPUTERNAME\tester")
"""

SETUP = r"""# Einrichtung der Windows-Vorlage @@ID@@. Darf mehrfach laufen.
$ErrorActionPreference = 'Stop'
$tu = 'C:\testumgebung'
Remove-Item "$tu\ergebnis.txt" -Force -ErrorAction SilentlyContinue
Start-Transcript "$tu\setup.log" -Append | Out-Null

function Stand($text) { Set-Content "$tu\stand.txt" $text -Encoding ascii; Write-Host $text }
function Reg($key, $name, $value, $type = 'REG_DWORD') { reg.exe add $key /v $name /t $type /d $value /f | Out-Null }
function Msi($file) {
    $p = Start-Process msiexec.exe -ArgumentList "/i `"$file`" /qn /norestart" -Wait -PassThru
    if ($p.ExitCode -notin 0, 3010) { throw "Installation fehlgeschlagen ($($p.ExitCode)): $file" }
}

try {
    Stand 'VirtIO-Treiber und Guest Agent'
    $cd = Get-PSDrive -PSProvider FileSystem | Where-Object { Test-Path "$($_.Root)virtio-win-gt-x64.msi" } | Select-Object -First 1
    if (-not $cd) { throw 'Die VirtIO-CD wurde nicht gefunden.' }
    Msi "$($cd.Root)guest-agent\qemu-ga-x86_64.msi"
    Start-Service QEMU-GA -ErrorAction SilentlyContinue
    Msi "$($cd.Root)virtio-win-gt-x64.msi"

    Stand 'Grundeinstellungen'
    Remove-Item "$tu\autounattend.xml", 'C:\Windows\Panther\unattend.xml' -Force -ErrorAction SilentlyContinue
    # Ohne Zaehler bleibt die automatische Anmeldung dauerhaft bestehen
    Remove-ItemProperty 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon' AutoLogonCount -ErrorAction SilentlyContinue
    Set-LocalUser tester -PasswordNeverExpires $true
    net.exe accounts /maxpwage:unlimited | Out-Null
    Reg 'HKLM\SYSTEM\CurrentControlSet\Control\BitLocker' PreventDeviceEncryption 1
    # Keine Sperre, kein Ruhezustand
    foreach ($a in 'monitor-timeout-ac', 'monitor-timeout-dc', 'standby-timeout-ac', 'standby-timeout-dc') { powercfg.exe /change $a 0 }
    powercfg.exe /hibernate off
    Reg 'HKLM\SOFTWARE\Policies\Microsoft\Windows\Personalization' NoLockScreen 1
    Reg 'HKLM\SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System' InactivityTimeoutSecs 0
    Reg 'HKLM\SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System' DisableLockWorkstation 1
    # Keine Begruessungsbildschirme, Werbung und Updates mitten im Test
    Reg 'HKLM\SOFTWARE\Policies\Microsoft\Windows\OOBE' DisablePrivacyExperience 1
    Reg 'HKLM\SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System' EnableFirstLogonAnimation 0
    Reg 'HKLM\SOFTWARE\Policies\Microsoft\Windows\CloudContent' DisableWindowsConsumerFeatures 1
    Reg 'HKLM\SOFTWARE\Policies\Microsoft\Windows\CloudContent' DisableSoftLanding 1
    Reg 'HKLM\SOFTWARE\Policies\Microsoft\Edge' HideFirstRunExperience 1
    Reg 'HKLM\SOFTWARE\Policies\Microsoft\WindowsStore' AutoDownload 2
    Reg 'HKLM\SOFTWARE\Policies\Microsoft\Windows\WindowsUpdate\AU' NoAutoUpdate 1
    # Reservierter Speicher blockiert Sysprep, solange Updates anstehen
    Reg 'HKLM\SOFTWARE\Microsoft\Windows\CurrentVersion\ReserveManager' ShippedWithReserves 0

    Stand 'Warten auf das Netzwerk'
    foreach ($i in 1..60) {
        if (Test-NetConnection www.microsoft.com -Port 443 -InformationLevel Quiet -WarningAction SilentlyContinue) { break }
        Start-Sleep 5
    }

    Stand 'OpenSSH Server'
    if (-not (Get-Service sshd -ErrorAction SilentlyContinue)) {
        try { Add-WindowsCapability -Online -Name 'OpenSSH.Server~~~~0.0.1.0' | Out-Null }
        catch { Write-Host "Windows-Funktion nicht installierbar: $_" }
    }
    if (-not (Get-Service sshd -ErrorAction SilentlyContinue)) {
        Stand 'OpenSSH Server von GitHub'
        try {
            [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
            $rel = Invoke-RestMethod 'https://api.github.com/repos/PowerShell/Win32-OpenSSH/releases/latest' -UseBasicParsing
            $url = @($rel.assets | Where-Object name -like 'OpenSSH-Win64-*.msi')[0].browser_download_url
            Invoke-WebRequest $url -OutFile "$tu\openssh.msi" -UseBasicParsing
            $sig = Get-AuthenticodeSignature "$tu\openssh.msi"
            if ($sig.Status -ne 'Valid' -or $sig.SignerCertificate.Subject -notmatch 'O=Microsoft') { throw 'Signatur ungueltig' }
            Msi "$tu\openssh.msi"
        } catch { Write-Host "Download fehlgeschlagen: $_" }
    }
    if (-not (Get-Service sshd -ErrorAction SilentlyContinue)) {
        throw 'KEIN-OPENSSH: OpenSSH Server konnte nicht installiert werden. Die VM braucht dafuer Internetzugang.'
    }
    Set-Service sshd -StartupType Automatic
    Start-Service sshd
    $ssh = 'C:\ProgramData\ssh'
    Set-Content "$ssh\administrators_authorized_keys" '@@KEY@@' -Encoding ascii
    icacls.exe "$ssh\administrators_authorized_keys" /inheritance:r /grant '*S-1-5-32-544:F' /grant '*S-1-5-18:F' | Out-Null
    (Get-Content "$ssh\sshd_config") -replace '^#?PasswordAuthentication .*', 'PasswordAuthentication no' | Set-Content "$ssh\sshd_config" -Encoding ascii
    Restart-Service sshd
    if (-not (Get-NetFirewallRule -Name 'OpenSSH-Server-In-TCP' -ErrorAction SilentlyContinue)) {
        New-NetFirewallRule -Name 'OpenSSH-Server-In-TCP' -DisplayName 'OpenSSH Server (sshd)' -Direction Inbound -Protocol TCP -LocalPort 22 -Action Allow | Out-Null
    }
    Set-NetFirewallRule -Name 'OpenSSH-Server-In-TCP' -Enabled True -Profile Any

    Stand 'Aufgaben einrichten'
    . "$tu\aufgaben.ps1"
    Aufgabe 'tu-sysprep' 'sysprep.ps1' 'Highest' $null
    New-Item -ItemType Directory -Force "$tu\logs" | Out-Null
    Start-ScheduledTask 'tu-anmeldung'

    Stand 'fertig'
    Set-Content "$tu\ergebnis.txt" 'ok' -Encoding ascii
} catch {
    $text = "fehler: $($_.Exception.Message)"
    Stop-Transcript | Out-Null
    Set-Content "$tu\ergebnis.txt" (@($text) + @(Get-Content "$tu\setup.log" -Tail 15)) -Encoding ascii
    exit 1
}
Stop-Transcript | Out-Null
"""

ANMELDUNG = r"""# Laeuft bei jeder Anmeldung: Aufloesung 1280x800, soweit die Grafikkarte sie kann.
Add-Type @'
using System;
using System.Runtime.InteropServices;
public static class Bildschirm {
    [StructLayout(LayoutKind.Sequential)]
    public struct DEVMODE {
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 32)] public string dmDeviceName;
        public short dmSpecVersion, dmDriverVersion, dmSize, dmDriverExtra;
        public int dmFields, dmPositionX, dmPositionY, dmDisplayOrientation, dmDisplayFixedOutput;
        public short dmColor, dmDuplex, dmYResolution, dmTTOption, dmCollate;
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 32)] public string dmFormName;
        public short dmLogPixels;
        public int dmBitsPerPel, dmPelsWidth, dmPelsHeight, dmDisplayFlags, dmDisplayFrequency;
        public int dmICMMethod, dmICMIntent, dmMediaType, dmDitherType, dmReserved1, dmReserved2, dmPanningWidth, dmPanningHeight;
    }
    [DllImport("user32.dll", CharSet = CharSet.Ansi)] static extern bool EnumDisplaySettings(string name, int mode, ref DEVMODE dm);
    [DllImport("user32.dll", CharSet = CharSet.Ansi)] static extern int ChangeDisplaySettings(ref DEVMODE dm, int flags);
    public static int Setzen(int breite, int hoehe) {
        DEVMODE dm = new DEVMODE();
        dm.dmSize = (short)Marshal.SizeOf(typeof(DEVMODE));
        if (!EnumDisplaySettings(null, -1, ref dm)) return -1;
        dm.dmPelsWidth = breite;
        dm.dmPelsHeight = hoehe;
        dm.dmFields = 0x80000 | 0x100000;
        return ChangeDisplaySettings(ref dm, 1);
    }
}
'@
[Bildschirm]::Setzen(1280, 800) | Out-Null
"""

SYSPREP = r"""# Verallgemeinert die Vorlage und schaltet sie aus. Laeuft als Aufgabe tu-sysprep.
$ErrorActionPreference = 'Stop'
$tu = 'C:\testumgebung'
$sp = 'C:\Windows\System32\Sysprep'
function Ergebnis($text) { Set-Content "$tu\sysprep.txt" $text -Encoding ascii }

try {
    Ergebnis 'laeuft'
    Start-Sleep 5
    foreach ($v in @(Get-BitLockerVolume -ErrorAction SilentlyContinue | Where-Object VolumeStatus -ne 'FullyDecrypted')) {
        Disable-BitLocker -MountPoint $v.MountPoint | Out-Null
        while ((Get-BitLockerVolume -MountPoint $v.MountPoint).VolumeStatus -ne 'FullyDecrypted') { Start-Sleep 10 }
    }
    dism.exe /Online /Set-ReservedStorageState /State:Disabled | Out-Null
    # Apps, die nur fuer einen Benutzer installiert sind, lassen Sysprep scheitern.
    $bereit = @(Get-AppxProvisionedPackage -Online | ForEach-Object DisplayName)
    Get-AppxPackage -AllUsers |
        Where-Object { -not $_.IsFramework -and -not $_.NonRemovable -and $_.SignatureKind -eq 'Store' -and $bereit -notcontains $_.Name } |
        ForEach-Object { try { Remove-AppxPackage -Package $_.PackageFullName -AllUsers } catch { Write-Host $_ } }

    # Jeder Klon bekommt eigene SSH-Hostschluessel. sshd bleibt aus, bis klon.ps1 fertig ist: Erst dann gilt
    # der Klon als bereit, und ein Snapshot entsteht nicht mitten in der Ersteinrichtung.
    Stop-Service sshd -Force
    Set-Service sshd -StartupType Disabled
    Remove-Item C:\ProgramData\ssh\ssh_host_* -Force -ErrorAction SilentlyContinue
    Remove-Item C:\Windows\Panther\unattend.xml, C:\Windows\Panther\Unattend, "$tu\setup.log", "$tu\openssh.msi" -Recurse -Force -ErrorAction SilentlyContinue

    foreach ($versuch in 1..6) {
        Remove-Item "$sp\Sysprep_succeeded.tag" -Force -ErrorAction SilentlyContinue
        Start-Process "$sp\sysprep.exe" -ArgumentList "/generalize /oobe /shutdown /mode:vm /quiet /unattend:$tu\klon.xml" -Wait
        foreach ($i in 1..30) {
            if (Test-Path "$sp\Sysprep_succeeded.tag") { exit 0 }
            Start-Sleep 2
        }
        # Stoerendes App-Paket aus dem Protokoll entfernen und noch einmal versuchen
        $treffer = Select-String "$sp\Panther\setupact.log" -Pattern 'SYSPRP Package (\S+) was installed for a user' | Select-Object -Last 1
        if (-not $treffer) { break }
        Remove-AppxPackage -Package $treffer.Matches[0].Groups[1].Value -AllUsers
    }
    throw (@('Sysprep meldet einen Fehler.') + @(Get-Content "$sp\Panther\setuperr.log" -Tail 8) -join "`r`n")
} catch {
    Set-Service sshd -StartupType Automatic -ErrorAction SilentlyContinue
    Start-Service sshd -ErrorAction SilentlyContinue
    Ergebnis "fehler: $($_.Exception.Message)"
    exit 1
}
"""

KLON = r"""# Erster Start eines Klons.
$tu = 'C:\testumgebung'
Remove-ItemProperty 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon' AutoLogonCount -ErrorAction SilentlyContinue
Remove-Item "$tu\klon.xml", "$tu\sysprep.txt", C:\Windows\Panther\unattend.xml -Force -ErrorAction SilentlyContinue
Set-LocalUser tester -PasswordNeverExpires $true
Unregister-ScheduledTask -TaskName tu-sysprep -Confirm:$false -ErrorAction SilentlyContinue
# Nach Sysprep hat der Benutzer eine neue Kennung, deshalb die Aufgabe neu anlegen.
. "$tu\aufgaben.ps1"
Start-ScheduledTask 'tu-anmeldung'
# Zuletzt SSH: neue Hostschluessel anlegen und starten.
if (-not (Test-Path C:\ProgramData\ssh\ssh_host_ed25519_key)) {
    $gen = (Get-Command ssh-keygen.exe -ErrorAction SilentlyContinue).Source
    if (-not $gen) { $gen = 'C:\Program Files\OpenSSH\ssh-keygen.exe' }
    & $gen -A
}
Set-Service sshd -StartupType Automatic
Restart-Service sshd
Set-NetFirewallRule -Name 'OpenSSH-Server-In-TCP' -Enabled True -Profile Any
"""

# Der Befehl kommt über die Standardeingabe (UTF-8), damit Anführungszeichen unterwegs nichts verändern.
TU_START = r"""# Startet einen cmd-Befehl auf dem sichtbaren Desktop und gibt die Logdatei aus.
$ErrorActionPreference = 'Stop'
$utf8 = New-Object Text.UTF8Encoding $false
$befehl = (New-Object IO.StreamReader([Console]::OpenStandardInput(), $utf8)).ReadToEnd().Trim()
if (-not $befehl) { [Console]::Error.WriteLine('Kein Befehl angegeben.'); exit 1 }
# Direkt nach dem Start ist der Desktop vielleicht noch nicht da.
foreach ($i in 1..60) { if (Get-Process explorer -ErrorAction SilentlyContinue) { break }; Start-Sleep 1 }
if (-not (Get-Process explorer -ErrorAction SilentlyContinue)) { [Console]::Error.WriteLine('Am Bildschirm ist noch niemand angemeldet.'); exit 1 }
$dir = 'C:\testumgebung\logs'
New-Item -ItemType Directory -Force $dir | Out-Null
$name = 'tu-start-' + (Get-Date -Format 'yyyyMMdd-HHmmss') + '-' + $PID
$bat = "$dir\$name.cmd"
$log = "$dir\$name.log"
$zeilen = @('@echo off', 'chcp 65001 >nul', 'cd /d "%USERPROFILE%\testumgebung\projekt" 2>nul || cd /d "%USERPROFILE%"') + ($befehl -split "`r?`n")
[IO.File]::WriteAllText($bat, (($zeilen -join "`r`n") + "`r`n"), $utf8)
[IO.File]::WriteAllText($log, '')
Get-ScheduledTask -TaskName 'tu-start-*' -ErrorAction SilentlyContinue | Where-Object State -eq 'Ready' | Unregister-ScheduledTask -Confirm:$false
$p = @{
    TaskName  = $name
    Action    = New-ScheduledTaskAction -Execute 'conhost.exe' -Argument "--headless cmd.exe /d /c $bat >$log 2>&1"
    Principal = New-ScheduledTaskPrincipal -UserId "$env:COMPUTERNAME\$env:USERNAME" -LogonType Interactive -RunLevel Limited
    Settings  = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero)
}
Register-ScheduledTask @p | Out-Null
Start-ScheduledTask $name
Write-Output $log
"""

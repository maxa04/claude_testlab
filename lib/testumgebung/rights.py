"""Rechte des Proxmox-Accounts: Soll-Liste, Befehle für den Administrator, Abgleich."""
import textwrap

TEST_POOL, FEST_POOL = "claude-test", "claude-fest"
_BASIS = ["Pool.Audit", "VM.Allocate", "VM.Audit", "VM.PowerMgmt", "VM.Console", "VM.Snapshot",
          "VM.Snapshot.Rollback", "VM.Config.Cloudinit", "VM.Config.Options"]
_FEST = ["VM.Clone", "VM.Config.Disk", "VM.Config.CDROM", "VM.Config.CPU", "VM.Config.Memory",
         "VM.Config.Network", "VM.Config.HWType"]
_AGENT = {8: ["VM.Monitor"], 9: ["VM.GuestAgent.Audit", "VM.GuestAgent.FileRead"]}
_SPEICHER = ["Datastore.AllocateSpace", "Datastore.AllocateTemplate", "Datastore.Audit"]
ROLES = ("TestumgebungTest", "TestumgebungFest", "TestumgebungSpeicher", "TestumgebungNetz", "TestumgebungNode")


def _agent(major):
    return _AGENT[8 if major <= 8 else 9]


def required(cfg, major, node):
    test = _BASIS + _agent(major)
    paths = {f"/pool/{TEST_POOL}": test, f"/pool/{FEST_POOL}": test + _FEST,
             f"/storage/{cfg['disk_storage']}": _SPEICHER, f"/storage/{cfg['image_storage']}": _SPEICHER,
             f"/sdn/zones/localnetwork/{cfg['bridge']}": ["SDN.Use"]}
    if cfg.get("node_audit"):
        paths[f"/nodes/{node}"] = ["Sys.Audit"]
    return paths


# Die Skripte werden aus einem Chat kopiert: kurze Zeilen, kein Heredoc, eine Klammer um alles.
# Die Klammer hält die Shell des Nutzers offen, wenn ein Befehl scheitert.
_START = ["(", "set -eE", "trap 'echo ABBRUCH: Bitte die Meldung oben zeigen.' ERR"]

INFO_SCRIPT = """(
echo "== Version und Node"
pveversion; hostname -s
echo "== Speicher fuer Festplatten"
pvesm status --content images
echo "== Speicher fuer ISOs"
pvesm status --content iso
echo "== Netzwerk"
ls /sys/class/net | grep -E '^vmbr|^br'
echo "== Fingerabdruck"
cd /etc/pve/local
c=pve-ssl.pem
if [ -e pveproxy-ssl.pem ]; then c=pveproxy-ssl.pem; fi
openssl x509 -noout -fingerprint -sha256 -in $c
)
"""


def _parts(name, privs):
    lines = textwrap.wrap(" ".join(privs), 48, break_long_words=False, break_on_hyphens=False)
    return [f'{name}="{lines[0]}"', *(f'{name}="${name} {x}"' for x in lines[1:])]


def create_script(cfg):
    """Mehrfach ausführbar. Prüft Version, Speicher und Netzwerk, bevor es etwas ändert."""
    user, bridge = cfg["user"], cfg["bridge"]
    storages = dict.fromkeys((cfg["disk_storage"], cfg["image_storage"]))
    out = [
        *_START,
        "V=$(pveversion | sed -n 's|^pve-manager/\\([0-9]*\\).*|\\1|p')",
        'if [ "${V:-0}" -lt 8 ]; then',
        '  echo "ABBRUCH: Proxmox 8 oder 9 noetig."; exit 1',
        "fi",
        *(f"pvesm status --storage {s} >/dev/null" for s in storages),
        f"if [ ! -e /sys/class/net/{bridge} ]; then",
        f'  echo "ABBRUCH: {bridge} gibt es hier nicht."; exit 1',
        "fi",
        f'A="{" ".join(_AGENT[9])}"',
        f'if [ "$V" -eq 8 ]; then A="{_AGENT[8][0]}"; fi',
        "gibt() {",
        '  pveum "$1" list --output-format json \\',
        '    | grep "\\"$2\\"" >/dev/null',
        "}",
        "rolle() {",
        '  if gibt role "$1"; then m=modify; else m=add; fi',
        '  pveum role $m "$1" --privs "$2"',
        "}",
        "pool() {",
        '  if gibt pool "$1"; then return 0; fi',
        '  pveum pool add "$1" --comment "$2"',
        "}",
        "recht() {",
        f"  pveum acl modify \"$1\" --roles \"$2\" \\",
        f"    --users {user}",
        "}",
        *_parts("B", _BASIS), *_parts("F", _FEST), *_parts("S", _SPEICHER),
        'rolle TestumgebungTest "$B $A"',
        'rolle TestumgebungFest "$B $F $A"',
        'rolle TestumgebungSpeicher "$S"',
        'rolle TestumgebungNetz "SDN.Use"',
        f'pool {TEST_POOL} "Wegwerf-Testmaschinen von Claude Code"',
        f'pool {FEST_POOL} "Vorlagen und Buildserver"',
        f"if ! gibt user {user}; then",
        f"  pveum user add {user} \\",
        '    --comment "Claude Code Testumgebung"',
        "fi",
        f"recht /pool/{TEST_POOL} TestumgebungTest",
        f"recht /pool/{FEST_POOL} TestumgebungFest",
        *(f"recht /storage/{s} TestumgebungSpeicher" for s in storages),
        f"recht /sdn/zones/localnetwork/{bridge} TestumgebungNetz",
    ]
    if cfg.get("node_audit"):
        out += ['rolle TestumgebungNode "Sys.Audit"',
                f'recht "/nodes/{cfg.get("node") or "$(hostname -s)"}" TestumgebungNode']
    return "\n".join(out + ['echo "Fertig: Account und Rechte sind angelegt."', ")", ""])


def revoke_script(cfg):
    """Nimmt dem Account alles. Pools und VMs bleiben, damit nichts verloren geht."""
    return "\n".join([*_START, f"pveum user delete {cfg['user']}", f"for r in {' '.join(ROLES[:3])} \\",
                      f"  {' '.join(ROLES[3:])}; do", "  pveum role delete $r 2>/dev/null || true", "done",
                      'echo "Fertig: Der Zugriff ist entzogen."', ")", ""])


def image_script(cfg, release="noble"):
    """Nur Proxmox 8: legt die Rohfassung einer Linux-Vorlage an. Alles danach macht der Account selbst."""
    file = f"{release}-server-cloudimg-amd64.img"
    return "\n".join([
        *_START, "cd /var/tmp",
        f"U=https://cloud-images.ubuntu.com/{release}/current",
        f"F={file}", "wget -q --show-progress -O $F $U/$F",
        "wget -qO- $U/SHA256SUMS | grep \" \\*$F\\$\" \\", "  | sha256sum -c -",
        "I=$(pvesh get /cluster/nextid)",
        "D=import-from=/var/tmp/$F,discard=on,ssd=1", f"qm create $I --name cv-rohfassung --pool {FEST_POOL} \\",
        "  --scsihw virtio-scsi-single --memory 2048 \\", f"  --scsi0 {cfg['disk_storage']}:0,$D,iothread=1",
        "rm -f $F", 'echo "Fertig: Rohfassung ist VM $I"', ")", ""])


def share_template_script(cfg, vmid):
    """Gibt eine eigene Vorlage des Nutzers zum Klonen frei."""
    return f"pveum acl modify /vms/{int(vmid)} \\\n  --users {cfg['user']} --roles PVETemplateUser\n"


def cleanup_command(cfg, path):
    """Befehl für ein Recht, das von einer früheren Auswahl übrig ist."""
    for prefix, role in (("/storage/", ROLES[2]), ("/sdn/zones/localnetwork/", ROLES[3]), ("/nodes/", ROLES[4])):
        if path.startswith(prefix):
            return f"pveum acl delete {path} --users {cfg['user']} --roles {role}"
    return None


def compare(cfg, major, actual, pool_vmids, node):
    """Gibt (fehlende, überflüssige) Rechte als Listen von (Pfad, Rechte) zurück."""
    need = required(cfg, major, node)
    missing = [(p, m) for p, privs in need.items() if (m := [x for x in privs if x not in actual.get(p, {})])]
    extra = []
    for path, privs in sorted(actual.items()):
        if path in need:
            allowed = set(need[path])
        elif path.startswith("/vms/"):
            # Eigene Vorlagen des Nutzers dürfen angesehen und geklont werden.
            allowed = {"VM.Clone", "VM.Audit"}
            if path.removeprefix("/vms/") in {str(v) for v in pool_vmids}:
                allowed |= set(need[f"/pool/{FEST_POOL}"])
        else:
            allowed = set()
        if over := sorted(set(privs) - allowed):
            extra.append((path, over))
    return missing, extra

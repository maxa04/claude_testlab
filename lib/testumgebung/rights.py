"""Rechte des Proxmox-Accounts: Soll-Liste, Befehle für den Administrator, Abgleich."""

TEST_POOL, FEST_POOL = "claude-test", "claude-fest"
_BASIS = ["Pool.Audit", "VM.Allocate", "VM.Audit", "VM.PowerMgmt", "VM.Console", "VM.Snapshot",
          "VM.Snapshot.Rollback", "VM.Config.Cloudinit"]
_FEST = ["VM.Clone", "VM.Config.Disk", "VM.Config.CDROM", "VM.Config.CPU", "VM.Config.Memory",
         "VM.Config.Network", "VM.Config.HWType", "VM.Config.Options"]
_AGENT = {8: ["VM.Monitor"], 9: ["VM.GuestAgent.Audit", "VM.GuestAgent.FileRead"]}
_SPEICHER = ["Datastore.AllocateSpace", "Datastore.AllocateTemplate", "Datastore.Audit"]
ROLES = ("TestumgebungTest", "TestumgebungFest", "TestumgebungSpeicher", "TestumgebungNetz", "TestumgebungNode")


def _agent(major):
    return _AGENT[8 if major <= 8 else 9]


def required(cfg, major, node="pve"):
    test = _BASIS + _agent(major)
    paths = {f"/pool/{TEST_POOL}": test, f"/pool/{FEST_POOL}": test + _FEST,
             f"/storage/{cfg['disk_storage']}": _SPEICHER, f"/storage/{cfg['image_storage']}": _SPEICHER,
             f"/sdn/zones/localnetwork/{cfg['bridge']}": ["SDN.Use"]}
    if cfg.get("node_audit"):
        paths[f"/nodes/{node}"] = ["Sys.Audit"]
    return paths


def admin_script(cfg):
    """Mehrfach ausführbar. Die Version erkennt das Skript auf dem Server selbst."""
    user = cfg["user"]
    storages = dict.fromkeys((cfg["disk_storage"], cfg["image_storage"]))
    lines = [
        "bash -e <<'TESTUMGEBUNG'",
        f'AGENT="{" ".join(_AGENT[9])}"',
        f"if pveversion | grep -q 'pve-manager/[1-8]\\.'; then AGENT=\"{_AGENT[8][0]}\"; fi",
        'rolle() { pveum role add "$1" --privs "$2" 2>/dev/null || pveum role modify "$1" --privs "$2"; }',
        'pool() { pveum pool add "$1" --comment "$2" 2>/dev/null || pveum pool modify "$1" --comment "$2"; }',
        'recht() { pveum acl modify "$1" --users "$2" --roles "$3"; }',
        "",
        f'rolle TestumgebungTest "{" ".join(_BASIS)} $AGENT"',
        f'rolle TestumgebungFest "{" ".join(_BASIS + _FEST)} $AGENT"',
        f'rolle TestumgebungSpeicher "{" ".join(_SPEICHER)}"',
        'rolle TestumgebungNetz "SDN.Use"',
        f'pool {TEST_POOL} "Wegwerf-Testmaschinen von Claude Code"',
        f'pool {FEST_POOL} "Vorlagen und Buildserver von Claude Code"',
        f'pveum user add {user} --comment "Claude Code Testumgebung" 2>/dev/null || pveum user modify {user} --enable 1',
        f"recht /pool/{TEST_POOL} {user} TestumgebungTest",
        f"recht /pool/{FEST_POOL} {user} TestumgebungFest",
        *(f"recht /storage/{s} {user} TestumgebungSpeicher" for s in storages),
        f"recht /sdn/zones/localnetwork/{cfg['bridge']} {user} TestumgebungNetz",
    ]
    if cfg.get("node_audit"):
        lines += ['rolle TestumgebungNode "Sys.Audit"', f'recht "/nodes/$(hostname)" {user} TestumgebungNode']
    return "\n".join(lines + ["echo 'Fertig: Account und Rechte sind angelegt.'", "TESTUMGEBUNG", ""])


def revoke_script(cfg):
    """Nimmt dem Account alles. Pools und VMs bleiben, damit nichts verloren geht."""
    return "\n".join([f"pveum user delete {cfg['user']}", *(f"pveum role delete {r} 2>/dev/null" for r in ROLES), ""])


def compare(cfg, major, actual, pool_vmids, node="pve"):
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

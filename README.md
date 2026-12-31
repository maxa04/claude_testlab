# claude_testlab

Claude-Code-Plugin `testumgebung`, das eine Testumgebung auf einem vorhandenen Proxmox-Server einrichtet.

**Stand 0.1.0:** nur das geführte Setup. Test-VMs, UI-Tests, Cleanup und Webpanel sind geplant.

## Installation

Benötigt: Ubuntu, Python 3.10+, Proxmox 8 oder 9. Empfohlen: `sudo apt install libsecret-tools`.

In Claude Code eingeben:

```
/plugin install testumgebung --marketplace maxa04/claude_testlab
```

Danach `/testumgebung:setup` starten.

Zum Entwickeln aus einem Klon heraus:

```bash
claude --plugin-dir .
```

## Was das Setup tut

1. Voraussetzungen prüfen
2. Fragen, ob Claude auf Proxmox zugreifen darf
3. Server finden und Zertifikat bestätigen
4. Speicher und Netzwerk wählen
5. Befehle zeigen, die du in Proxmox ausführst: eigener Account mit begrenzten Rechten
6. Passwort im Terminal hinterlegen, Verbindung und Rechte testen
7. Für alle deine Projekte oder nur dieses speichern

## Sicherheit

- Das Passwort wird nur im Terminal eingegeben und liegt im Schlüsselbund, ohne Schlüsselbund nur bis zur Abmeldung im Arbeitsspeicher.
- root wird nie verwendet. Der Account darf VMs nur in den Pools `claude-test` und `claude-fest` anlegen und ändern.
- Speicherrechte gelten in Proxmox für den ganzen gewählten Speicher. Ein eigener Testspeicher ist sicherer.

Einstellungen: `~/.config/testumgebung/config.json` oder `.testumgebung/config.json` im Projekt.

## Tests

```bash
pytest
```

## Dokumente

- [Konzept](docs/superpowers/specs/2026-12-31-testumgebung-plugin-design.md)
- [Umsetzungsplan Setup](docs/superpowers/plans/2026-12-31-testumgebung-setup.md)

<div align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset=".github/logo-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset=".github/logo-light.svg">
    <img alt="claude_testlab" src=".github/logo-light.svg" width="440">
  </picture>
</div>

<div align="center">

[![Version][version-shield]][version-url]
[![Claude Code Plugin][claude-shield]][claude-url]
[![Proxmox VE 8 und 9][proxmox-shield]][proxmox-url]
[![Ubuntu][ubuntu-shield]][ubuntu-url]

</div>

<div align="center">
  <a href="#schnellstart">Schnellstart</a> &middot;
  <a href="#ablauf-des-setups">Ablauf</a> &middot;
  <a href="#sicherheit">Sicherheit</a> &middot;
  <a href="#stand-und-ausblick">Stand</a> &middot;
  <a href="https://github.com/maxa04/claude_testlab/issues">Problem melden</a>
</div>

> Gib Claude Code einen eigenen, begrenzten Bereich auf deinem Proxmox-Server, statt ihm deinen root-Zugang zu überlassen.

---

> [!IMPORTANT]
> **Frühe Version:** Bisher gibt es nur das geführte Setup. Test-VMs und UI-Tests sind geplant, aber noch nicht enthalten. Das Setup ist mit einem nachgebildeten Proxmox getestet, noch nicht an einem echten Server.

## Warum

Claude Code soll Software auf echten Maschinen ausprobieren, nicht auf deinem Rechner und schon gar nicht neben deinen laufenden VMs. Ein Proxmox-Server ist dafür ideal. Mühsam ist der sichere Zugang: eigener Account, passende Rechte, Speicher, Netzwerk, Zertifikat, Passwort.

Wenn du Proxmox betreibst und Claude Code unter Ubuntu nutzt, führt dich dieses Plugin Schritt für Schritt durch genau diesen Teil.

## Was du bekommst

- **Zugriff mit klarer Grenze:** Claude bekommt einen eigenen Account und zwei eigene Bereiche. Deine übrigen VMs bleiben außen vor.
- **Prüfung in beide Richtungen:** Der Verbindungstest meldet fehlende Rechte und auch solche, die zu viel sind.
- **Auswählen statt abtippen:** Ein Skript, das nur liest, zeigt dir Speicher, Netzwerke und Version deines Servers.
- **Fertige Befehle für Proxmox:** Du siehst sie vorher und führst sie selbst aus. Bei einem Fehler brechen sie mit der Ursache ab.
- **Kein Passwort im Chat:** Du gibst es verdeckt im Terminal ein, es landet im Schlüsselbund.
- **Jederzeit umkehrbar:** Du kannst das Setup unterbrechen, ändern und den Zugriff wieder entziehen.

## Schnellstart

In Claude Code nacheinander eingeben:

```text
/plugin install testumgebung --marketplace maxa04/claude_testlab
```

```text
/testumgebung:setup
```

Als Erstes fragt das Setup: **„Darf Claude auf deinen Proxmox-Server zugreifen?“** Bis du zustimmst, passiert auf dem Server nichts.

## Voraussetzungen

| Was | Wofür |
|---|---|
| Ubuntu mit Python 3.10 oder neuer | Rechner, auf dem Claude Code läuft |
| Proxmox VE 8 oder 9 | Server, vom Rechner aus erreichbar |
| root-Zugang zur Proxmox-Shell | nur für dich, zum Anlegen des Accounts |
| `libsecret-tools`, empfohlen | Passwort dauerhaft im Schlüsselbund |
| `wl-clipboard` oder `xclip`, empfohlen | Skripte direkt in die Zwischenablage |

Die empfohlenen Pakete installierst du so:

```bash
sudo apt install libsecret-tools wl-clipboard xclip
```

## Ablauf des Setups

| Schritt | Was passiert | Wo |
|---|---|---|
| 1 | Voraussetzungen prüfen | Claude Code |
| 2 | Zugriff auf Proxmox erlauben oder ablehnen | Claude Code |
| 3 | Server und Zertifikat erkennen | Proxmox-Shell, nur lesend |
| 4 | Speicher und Netzwerk auswählen | Claude Code |
| 5 | Account und Rechte anlegen | Proxmox-Shell |
| 6 | Passwort hinterlegen, Verbindung testen | dein Terminal |
| 7 | Für alle Projekte oder nur dieses speichern | Claude Code |

## Verwendung

Du startest immer mit `/testumgebung:setup`. Ist schon etwas eingerichtet, bietet es dir an:

- **Testen:** Verbindung, Rechte, Speicher und Netzwerk erneut prüfen.
- **Ändern:** zum Beispiel einen anderen Speicher wählen.
- **Zugriff entziehen:** Account und Rechte in Proxmox entfernen, Passwort und Einstellungen auf deinem Rechner löschen. VMs bleiben erhalten.

**Nicht geeignet** ist das Plugin, wenn du Proxmox erst installieren willst, Windows oder macOS als Rechner nutzt oder einen Cloud-Anbieter statt eines eigenen Servers hast.

## Sicherheit

- **root bleibt bei dir.** Claude fragt nie nach dem root-Passwort und führt die Administrator-Befehle nicht selbst aus.
- **Der Account ist begrenzt.** VMs darf er nur in den Pools `claude-test` und `claude-fest` anlegen und ändern.
- **Speicherrechte gelten weiter.** Proxmox vergibt sie immer für den ganzen gewählten Speicher. Ein eigener Speicher für Tests ist deshalb sicherer.
- **Das Zertifikat wird zuerst geprüft.** Passt es nicht, wird kein Passwort gesendet.
- **Einstellungen liegen nur bei dir,** unter `~/.config/testumgebung/`. Ein fremdes Repo kann dem Plugin keinen anderen Server unterschieben.
- **Ohne Schlüsselbund** bleibt das Passwort nur bis zur Abmeldung im Arbeitsspeicher.

Claude Code läuft mit deinen Benutzerrechten. Das Plugin gibt das Passwort nie aus, kann es aber nicht vor deinem eigenen Benutzerkonto verbergen.

## Stand und Ausblick

- [x] Geführtes Setup mit Proxmox-Zugriff
- [ ] Prototyp: VM-Oberfläche über die Proxmox-Konsole bedienen
- [ ] Linux-VMs erstellen, mit Empfehlungen für CPU, RAM und Festplatte
- [ ] Verwalten, Zurücksetzen und Aufräumen
- [ ] UI-Tests unter Linux, danach Windows
- [ ] Webpanel für Auslastung und Pflege
- [ ] Ubuntu-Buildserver für Android

Das [Konzept](docs/superpowers/specs/2026-12-31-testumgebung-plugin-design.md) beschreibt, wie die geplanten Teile funktionieren sollen und welche Grenzen sie haben. Der [Umsetzungsplan](docs/superpowers/plans/2026-12-31-testumgebung-setup.md) zeigt den Aufbau des Setups.

## Mitmachen

Fehler und Ideen gern als [Issue](https://github.com/maxa04/claude_testlab/issues), bitte ohne Passwörter und Serveradressen. Aus einem Klon startest du das Plugin und die Tests so (`pytest` und `openssl` nötig):

```bash
claude --plugin-dir .
```

```bash
pytest
```

## Lizenz

Noch nicht festgelegt.

---

Unabhängiges Projekt, nicht von Anthropic oder Proxmox. Crafted with [Readme Craft](https://github.com/motiful/readme-craft)

[version-shield]: https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fraw.githubusercontent.com%2Fmaxa04%2Fclaude_testlab%2Fmain%2F.claude-plugin%2Fplugin.json&query=%24.version&label=Version&color=2b9ab8
[version-url]: .claude-plugin/plugin.json
[claude-shield]: https://img.shields.io/badge/Claude_Code-Plugin-2b9ab8
[claude-url]: https://code.claude.com/docs/en/plugins
[proxmox-shield]: https://img.shields.io/badge/Proxmox_VE-8_%7C_9-2b9ab8
[proxmox-url]: https://www.proxmox.com/en/proxmox-virtual-environment/overview
[ubuntu-shield]: https://img.shields.io/badge/Rechner-Ubuntu-2b9ab8
[ubuntu-url]: https://ubuntu.com

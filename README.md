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
  <a href="#stand">Stand</a> &middot;
  <a href="https://github.com/maxa04/claude_testlab/issues">Problem melden</a>
</div>

> Gib Claude Code einen eigenen, begrenzten Bereich auf deinem Proxmox-Server: Test-VMs erstellen, Oberflächen bedienen, Android-Apps bauen und danach wieder aufräumen.

---

<picture>
  <source media="(prefers-color-scheme: dark)" srcset=".github/panel-dark.png">
  <source media="(prefers-color-scheme: light)" srcset=".github/panel-light.png">
  <img alt="Webpanel mit Auslastung des Servers, Testmaschinen und Buildservern" src=".github/panel-light.png">
</picture>

<p align="center"><sub>Das Webpanel, hier mit Beispieldaten</sub></p>

> [!NOTE]
> **Version 1.0:** Alle geplanten Teile sind enthalten. An echter Hardware sind noch nicht alle erprobt, vor allem Windows und der Android-Emulator. Was genau geprüft ist, steht unter [Stand](#stand).

## Warum

Claude Code soll Software auf echten Maschinen ausprobieren, nicht auf deinem Rechner und schon gar nicht neben deinen laufenden VMs. Ein Proxmox-Server ist dafür ideal. Mühsam sind der sichere Zugang, das Aufsetzen der VMs und das Aufräumen danach.

Wenn du Proxmox betreibst und Claude Code unter Ubuntu nutzt, nimmt dir dieses Plugin genau das ab.

## Was du bekommst

- **UI-Tests unter Linux und Windows:** Claude sieht den Bildschirm der VM, bedient Maus und Tastatur und schreibt einen Bericht mit Bildern.
- **Zugriff mit klarer Grenze:** Claude bekommt einen eigenen Account und zwei eigene Bereiche. Deine übrigen VMs bleiben außen vor.
- **VMs, die sich selbst einrichten:** Aus einer Vorlage entstehen Testmaschinen, die du jederzeit auf den Anfang zurücksetzen kannst.
- **Empfehlungen statt Raten:** Für jeden Testzweck schlägt das Plugin CPU, RAM und Festplatte vor, passend zu dem, was dein Server frei hat.
- **Android bauen und testen:** Ein Ubuntu-Buildserver kompiliert deine App und startet sie im Emulator. Willst du nur bauen, reicht ein sparsamer Container ohne Emulator.
- **Aufräumen ohne Risiko:** Du siehst zuerst eine Liste und wählst aus. Gelöscht wird nur, was das Plugin nachweislich selbst erstellt hat.
- **Webpanel:** Auslastung, Maschinen, Buildserver, Berichte und Aufräumen im Browser.
- **Kein Passwort im Chat:** Du gibst es verdeckt im Terminal ein, es landet im Schlüsselbund.

## Schnellstart

In Claude Code nacheinander eingeben:

```text
/plugin install testumgebung --marketplace maxa04/claude_testlab
```

```text
/testumgebung:setup
```

Als Erstes fragt das Setup: **„Darf Claude auf deinen Proxmox-Server zugreifen?“** Bis du zustimmst, passiert auf dem Server nichts. Danach erstellst du mit `/testumgebung:create` deine erste Vorlage und startest daraus Testmaschinen.

## Voraussetzungen

| Was | Wofür |
|---|---|
| Ubuntu mit Python 3.10 oder neuer | Rechner, auf dem Claude Code läuft |
| Proxmox VE 8 oder 9 | Server, vom Rechner aus erreichbar |
| root-Zugang zur Proxmox-Shell | nur für dich, zum Anlegen des Accounts |
| `ssh` und `xorriso` | VMs einrichten und Projekte übertragen |
| `libsecret-tools`, empfohlen | Passwort dauerhaft im Schlüsselbund |
| ISOs von Windows 11 und VirtIO | nur für Windows, auf dem Server abgelegt |
| `wl-clipboard` oder `xclip`, empfohlen | Skripte direkt in die Zwischenablage |

Alles zusammen installierst du so:

```bash
sudo apt install openssh-client xorriso libsecret-tools wl-clipboard xclip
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

Du kannst die Befehle eingeben oder einfach sagen, was du willst, zum Beispiel „teste meine App auf einer Linux-VM“.

| Befehl | Was er macht |
|---|---|
| `/testumgebung:setup` | Zugriff einrichten, prüfen, ändern oder entziehen |
| `/testumgebung:create` | Vorlage, Testmaschine oder Buildserver erstellen |
| `/testumgebung:test` | Projekt aufspielen, Oberfläche bedienen, Bericht schreiben |
| `/testumgebung:android` | App bauen und im Emulator testen |
| `/testumgebung:start` | Testmaschine starten oder neu aus einer Vorlage erstellen |
| `/testumgebung:reset` | Testmaschine auf den Anfang zurücksetzen |
| `/testumgebung:status` | Maschinen, Auslastung und Hinweise zeigen |
| `/testumgebung:manage` | Server, Vorlagen und Buildserver hinzufügen, ändern, entfernen |
| `/testumgebung:cleanup` | Abgelaufenes und Reste auswählen und löschen |
| `/testumgebung:panel` | Webpanel im Browser öffnen |

### Empfohlene Größen

| Zweck | Kerne | RAM | Festplatte | Mindestens |
|---|---|---|---|---|
| Skripte und Dienste | 2 | 4 GB | 30 GB | 1 / 2 GB / 10 GB |
| UI-Test Linux | 4 | 8 GB | 40 GB | 2 / 4 GB / 25 GB |
| UI-Test Windows 11 | 4 | 8 GB | 80 GB | 2 / 4 GB / 64 GB |
| Kompilieren | 6 | 12 GB | 80 GB | 2 / 4 GB / 40 GB |
| Android mit einem Emulator | 8 | 24 GB | 150 GB | 4 / 16 GB / 80 GB |

20 % von RAM und Speicher bleiben immer frei. Standardmäßig laufen höchstens drei Testmaschinen gleichzeitig, nach 24 Stunden gelten sie als abgelaufen. Von allein löscht das Plugin nichts.

**Nicht geeignet** ist das Plugin, wenn du Proxmox erst installieren willst, Windows oder macOS als Rechner nutzt oder einen Cloud-Anbieter statt eines eigenen Servers hast.

## Sicherheit

- **root bleibt bei dir.** Claude fragt nie nach dem root-Passwort und führt die Administrator-Befehle nicht selbst aus.
- **Der Account ist begrenzt.** VMs darf er nur in den Pools `claude-test` und `claude-fest` anlegen und ändern.
- **Löschen fragt immer.** Vor jedem Löschen prüft das Plugin Bereich, Name und Kennzeichen der VM. Fertige Vorlagen und Buildserver löscht es nie.
- **Testmaschinen sind abgeschottet,** wenn die Firewall deines Rechenzentrums in Proxmox eingeschaltet ist: Internet ja, dein privates Netz nein. Hat dein Netz öffentliche IPv6-Adressen, sind diese nicht gesperrt.
- **Das Webpanel** ist nur auf deinem Rechner erreichbar und öffnet sich über einen Link, der einmal gilt.
- **Speicherrechte gelten weiter.** Proxmox vergibt sie immer für den ganzen gewählten Speicher. Ein eigener Speicher für Tests ist deshalb sicherer.
- **Das Zertifikat wird zuerst geprüft.** Passt es nicht, wird kein Passwort gesendet.
- **Einstellungen liegen nur bei dir,** unter `~/.config/testumgebung/`. Ein fremdes Repo kann dem Plugin keinen anderen Server unterschieben.
- **Ohne Schlüsselbund** bleibt das Passwort nur bis zur Abmeldung im Arbeitsspeicher.

Claude Code läuft mit deinen Benutzerrechten. Das Plugin gibt das Passwort nie aus, kann es aber nicht vor deinem eigenen Benutzerkonto verbergen.

## Stand

| Teil | Geprüft |
|---|---|
| Setup, Rechte, Verbindungstest | an einem echten Proxmox VE 9.3 |
| Vorlagen, Klone, Zurücksetzen, Löschregeln, Aufräumen | an einem echten Proxmox VE 9.3 mit einer leeren Mini-VM |
| Abschottung vom privaten Netz | an einem echten Proxmox VE 9.3 gemessen: lokales Netz zu, Internet offen |
| Bildschirm, Maus und Tastatur | Bild an Proxmox VE 9.3, Eingaben an einer echten QEMU-VM |
| Einrichtung von Ubuntu mit Desktop, Programm öffnen | in einer echten Ubuntu-VM, außerhalb von Proxmox |
| Buildserver als Container | an einem echten Proxmox VE 9.3 erstellt, eingerichtet, Befehl ausgeführt |
| Buildserver, Android-SDK und App-Build | auf einem echten Ubuntu |
| Webpanel | Bedienung im Browser mit Beispieldaten, Messwerte an Proxmox VE 9.3 |
| **Windows-Vorlagen** | nur nachgebildet, noch keine echte Installation |
| **Android-Emulator** | nur nachgebildet, dafür ist Hardware mit KVM nötig |
| **Proxmox VE 8** | nur nachgebildet |

Klappt etwas auf deinem Server nicht, hilft ein [Issue](https://github.com/maxa04/claude_testlab/issues) mit der Fehlermeldung.

Das [Konzept](docs/superpowers/specs/2026-12-31-testumgebung-plugin-design.md) beschreibt Aufbau und Grenzen im Detail.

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

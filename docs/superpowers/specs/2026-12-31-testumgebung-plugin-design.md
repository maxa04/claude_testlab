# Konzept: Claude-Code-Plugin „testumgebung“

Stand: 2026-12-31 · Status: umgesetzt seit Version 1.0.0, Abweichungen in Abschnitt 17

Kennzeichnung: **[Nutzer]** = so gewünscht, **[Vorschlag]** = Festlegung des Autors, kann geändert werden.

## 1. Zweck

Claude Code soll Software auf echten, wegwerfbaren Maschinen eines vorhandenen Servers testen, auch über die grafische Oberfläche. Ein geführtes Setup fragt die nötigen Zugänge ab. Vermuteter Grund (vom Nutzer nicht ausdrücklich gesagt): Tests sollen weder den eigenen Rechner noch laufende Systeme gefährden.

## 2. Ziele

- **[Nutzer]** Schritt-für-Schritt-Setup. Vorausgesetzt wird nur ein bereits vorhandener Server.
- **[Nutzer]** Abfrage von Verwendung, SSH, Proxmox-Zugang usw.
- **[Nutzer]** Proxmox-Account, damit Claude die Oberfläche der VMs testen kann.
- **[Nutzer]** UI-Tests auf Windows und Linux.
- **[Nutzer]** Testserver, meist Ubuntu oder ähnlich, zum Kompilieren und Emulieren von Android.
- **[Nutzer]** Einträge verwalten: hinzufügen, ändern, entfernen.
- **[Nutzer]** Befehl zum Aufräumen des Servers.
- **[Nutzer]** VMs selbst erstellen und einrichten, sobald die Proxmox-Anbindung steht.
- **[Nutzer]** Empfehlungen für CPU, RAM und Festplatte je nach Testzweck.
- **[Nutzer]** Kleines Webpanel für Verwaltung, Pflege, Auslastung der Testserver und mehr.
- **[Nutzer]** Das Setup fragt, ob die Testumgebung für alle Projekte des Nutzers oder nur für das aktuelle Projekt gilt.
- **[Nutzer]** Claude Code läuft auf einem Ubuntu-Rechner.

## 3. Nicht-Ziele und rote Linien

- Kein Teilen mit anderen Benutzern oder Rechnern, keine Unterstützung für Windows oder macOS als Rechner des Nutzers.
- Keine Installation von Proxmox selbst, keine Cloud-Anbieter, keine CI.
- Keine Beschaffung von Windows-Lizenzen oder ISOs.
- Gescheitert wäre das Plugin, wenn es eine fremde VM verändert, etwas ohne Rückfrage löscht oder ein Passwort in Chat, Projektdateien oder Logs landet.

## 4. Lösungswege

| Weg | Abwägung |
|---|---|
| A: nur Proxmox-Konsole | geht mit jedem System, aber Dateien und Logs sind umständlich |
| B: VNC/RDP in jeder VM | flüssiger, aber Einrichtung pro VM und kein Bild beim Booten |
| **C: Konsole + SSH** (gewählt) | Konsole zum Sehen und Klicken, SSH für Aufspielen, Befehle und Logs |

Weg C wurde empfohlen; der Nutzer hat daraufhin ohne Einwand die Betriebssysteme genannt. Eine eigene VNC-Abfrage entfällt, weil die Proxmox-Konsole diese Aufgabe übernimmt.

## 5. Begriffe

- **Server:** Proxmox-Host oder ein direkt per SSH erreichbarer Rechner.
- **Vorlage:** Proxmox-Template, aus dem Testmaschinen geklont werden.
- **Testmaschine:** vom Plugin erstellter Klon, kurzlebig.
- **Buildserver:** Ubuntu-VM oder vorhandener Ubuntu-Rechner, langlebig. Eigene Art von Eintrag, nie eine Testmaschine.

**Zwei Pools [Vorschlag]:** `claude-test` enthält nur Wegwerf-Testmaschinen. `claude-fest` enthält vom Plugin erstellte Vorlagen und den Buildserver. In den Test-Pool gehört nie etwas, das nicht gelöscht werden darf; das Setup prüft das.

**Ohne Proxmox [Vorschlag]:** Die Schritte 3, 4 und 6 bis 8 des Setups entfallen. Verfügbar sind dann Kompilieren, Android, `manage`, `status` und `cleanup` des Buildservers. UI-Tests auf VMs, `create`, `start` und `reset` brauchen Proxmox.

## 6. Befehle [Vorschlag]

| Befehl | Wirkung |
|---|---|
| `/testumgebung:setup` | Ersteinrichtung Schritt für Schritt; abgebrochenes Setup wird fortgesetzt |
| `/testumgebung:manage` | Server, Vorlagen und Buildserver auflisten, hinzufügen, ändern, entfernen |
| `/testumgebung:create` | neue VM oder Vorlage erstellen und einrichten, mit Empfehlung für CPU, RAM und Festplatte |
| `/testumgebung:start` | Testmaschine aus einer Vorlage erstellen und Start-Snapshot anlegen |
| `/testumgebung:test` | Projekt aufspielen, testen, Bericht erstellen |
| `/testumgebung:android` | auf dem Buildserver kompilieren und im Emulator testen |
| `/testumgebung:reset` | Testmaschine auf den Start-Snapshot zurücksetzen |
| `/testumgebung:status` | Zugänge, Testmaschinen und Speicherplatz anzeigen; auf Wunsch Selbstdiagnose |
| `/testumgebung:cleanup` | Server aufräumen (Abschnitt 9) |
| `/testumgebung:panel` | Webpanel im Browser öffnen (Abschnitt 11) |

## 7. Setup und Verwaltung

Eine Frage nach der anderen, mit Vorgaben und Überspringen, wo es sinnvoll ist:

1. **Voraussetzungen** auf dem Ubuntu-Rechner prüfen (`uv`, SSH-Client, für Windows-VMs `xorriso`), Fehlendes mit Installationsbefehl nennen.
2. **Verwendung** (Mehrfachauswahl): UI-Tests Windows, UI-Tests Linux, Kompilieren, Android.
3. **Proxmox:** Adresse und Node. Das Zertifikat wird geprüft; bei selbst signiertem Zertifikat zeigt das Setup den Fingerabdruck und merkt ihn sich erst nach Bestätigung.
4. **Proxmox-Account:** Das Setup zeigt fertige Befehle, mit denen der Nutzer als Administrator Benutzer `claude-test@pve`, Rolle, die Pools `claude-test` und `claude-fest` und Rechte anlegt. Unterstützt werden Proxmox 8 und 9; das Setup erkennt die Version und passt die Rechte an. Das Plugin verlangt nie den root-Zugang.
5. **Passwort:** verdeckte Eingabe in einem Terminalbefehl, den das Setup zum Kopieren anzeigt; nie im Chat.
6. **Speicher, Netzwerk, Obergrenzen:** Auswahl aus dem, was der Account sieht. Vorgabe: höchstens 3 Testmaschinen gleichzeitig. Diese Grenze prüft nur das Plugin, nicht Proxmox; vor jedem Erstellen wird deshalb auch der freie Platz geprüft. Empfohlen wird ein eigener Speicher für Tests.
7. **Verbindungstest Proxmox:** Anmeldung, Speicher und Netzwerk müssen funktionieren. Die tatsächlichen Rechte werden mit der Soll-Liste verglichen; fehlende und überflüssige werden gemeldet. Das Setup prüft auch, ob der Speicher Snapshots und schnelle Klone kann, und nennt sonst die Folgen. Erst danach bietet das Setup das Erstellen von VMs an.
8. **Vorlagen:** vorhandene auswählen oder vom Plugin erstellen lassen (Abschnitt 8).
9. **Buildserver:** vorhandenen Ubuntu-Rechner per SSH angeben oder vom Plugin als VM erstellen lassen.
10. **Verfügbarkeit:** alle Projekte des Nutzers oder nur dieses Projekt.
11. **Gesamttest**, Zusammenfassung, Speichern erst nach Zustimmung.

`manage` nutzt dieselben Schritte einzeln. Ändern zeigt den bisherigen Wert, prüft den neuen und behält bei einem Fehler den alten. Entfernen nennt vorher abhängige Testmaschinen und löscht auf Wunsch auch diese; gespeicherte Passwörter und eigene SSH-Schlüssel verschwinden mit. Vorlagen werden nur aus der Liste genommen, nicht auf dem Server gelöscht.

**Vorlagen auffrischen [Vorschlag]:** `manage` erstellt von einer eigenen Vorlage einen Klon in `claude-fest`, spielt Updates ein, macht einen Probelauf und trägt ihn als neue Version ein. Die alte bleibt, solange Testmaschinen von ihr abhängen. `status` warnt ab 30 Tagen Alter.

**Selbstdiagnose [Vorschlag]:** `status` wiederholt auf Wunsch alle Prüfungen des Setups: Anmeldung, Rechte, Speicher, Guest Agent, KVM, Schlüsselbund. Zu jedem Fehler gibt es den Befehl zur Behebung.

**Geltungsbereich:** „Alle Projekte“ speichert die Einstellungen beim Nutzer, „nur dieses Projekt“ ebenfalls beim Nutzer, zugeordnet zum Projektordner. Im Projekt selbst liegen keine Zugangseinstellungen, damit ein fremdes Repo keinen Server unterschieben kann. Gibt es beides, gilt die Projekteinstellung. Passwörter liegen in beiden Fällen im Schlüsselbund. `manage` kann den Geltungsbereich später ändern.

## 8. VMs und Vorlagen erstellen

Voraussetzung ist der bestandene Proxmox-Verbindungstest. Ablauf: Zweck wählen → Empfehlung ansehen und anpassen → Zusammenfassung bestätigen → Plugin erstellt und richtet ein → Probelauf → als Vorlage oder Buildserver eintragen. Scheitert ein Schritt, zeigt das Plugin die Ursache und bietet Fortsetzen oder Entfernen der halbfertigen VM an; Entfernen verlangt dieselbe Rückfrage wie `cleanup`. Dafür trägt die VM bis zum Eintragen das Kennzeichen „im Aufbau“; nur in diesem Zustand darf das Plugin in `claude-fest` etwas löschen. Danach setzt es die Löschsperre.

### Empfehlungen [Vorschlag, Startwerte aus Erfahrung]

| Zweck | vCPU | RAM | Festplatte |
|---|---|---|---|
| Skripte und Dienste, Ubuntu Server | 2 | 4 GB | 30 GB |
| UI-Test Linux-Desktop | 4 | 8 GB | 40 GB |
| UI-Test Windows 11 | 4 | 8 GB | 80 GB |
| Kompilieren, Ubuntu | 6 | 12 GB | 80 GB |
| Android kompilieren und ein Emulator | 8 | 24 GB, mindestens 16 GB | 150 GB |
| je weiterer Android-Emulator | +2 | +4 GB | +15 GB |

- Offizielle Mindestwerte: Ubuntu Desktop 6 GB RAM und 25 GB; Windows 11 2 Kerne, 4 GB RAM und 64 GB; Android Studio mit Emulator 16 GB RAM, empfohlen 32 GB. Das Plugin zeigt sie neben der Empfehlung und unterschreitet sie nie.
- Gleichzeitig laufende VMs bekommen zusammen nicht mehr vCPUs, als der Server Kerne hat.
- Die Empfehlung berücksichtigt Projektart, gewünschte Zahl gleichzeitiger VMs und freie Kapazität des Servers. Dazu steht jeweils eine kurze Begründung.
- Mindestens 20 % von RAM und Speicher bleiben frei. Passt es nicht, schlägt das Plugin eine kleinere Größe oder weniger gleichzeitige VMs vor. Ohne Leserecht auf die Node-Auslastung fragt es nach den freien Mengen.
- Später, ab Etappe 3: Nach einigen Testläufen vergleicht es mit der gemessenen Auslastung und schlägt Anpassungen vor. Geändert wird nur nach Zustimmung.

### Einrichtung

- **Ubuntu Server und Linux-Desktop, ab Proxmox 9.0 vollautomatisch:** Das Plugin lädt das offizielle Cloud-Image auf den eigenen Rechner, prüft die Prüfsumme, lädt es auf den Testspeicher hoch und erstellt daraus die VM. So muss der Proxmox-Host selbst nichts aus dem Internet laden, und der Account braucht dafür kein Netzwerkrecht auf dem Host.
- **Auf Proxmox 8** fehlt dafür ein dokumentierter Weg ohne root. Dort führt der Nutzer einmalig einen vorbereiteten Befehl als Administrator aus oder wählt eine vorhandene Vorlage; alles danach läuft automatisch.
- **Einrichtung der Linux-VMs:** Cloud-Init setzt Benutzer, SSH-Schlüssel und Netzwerk; Guest Agent, Desktop und Werkzeuge folgen per SSH.
- **Android-Buildserver:** zusätzlich JDK, Android-SDK, Emulator und Systemabbilder. Die Android-Lizenzen bestätigt der Nutzer.
- **Windows:** weitgehend automatisch über eine Antwortdatei, die das Plugin als kleines ISO erzeugt und hochlädt, und die VirtIO-Treiber. Jeder Schritt wird am Bildschirm geprüft; bleibt einer hängen, zeigt das Plugin den Screenshot und die manuelle Fortsetzung. ISO und Lizenz stellt der Nutzer. Windows 11 bekommt UEFI und virtuelles TPM 2.0. Eingerichtet werden OpenSSH, Guest Agent und Testbenutzer; Sysprep verallgemeinert die Vorlage und entfernt dabei die automatische Anmeldung; eine zweite Antwortdatei richtet Testbenutzer und Anmeldung in jedem Klon neu ein. Der Testbenutzer wird automatisch angemeldet, und ein Starthelfer öffnet Programme in seiner sichtbaren Sitzung, weil ein Start per SSH unter Windows dort nicht erscheint.
- **Klonfest machen:** Linux-Vorlagen bekommen eine leere `machine-id`, jeder Klon neue SSH-Hostschlüssel. Das Plugin liest deren Fingerabdruck über einen vertrauenswürdigen Weg (Guest Agent oder Konsole).
- **Erster Start:** Eine frische Linux-VM hat noch keinen Guest Agent. Für die Bauphase bekommt sie über Cloud-Init eine feste Adresse, die das Setup abfragt; ohne freie Adresse wird der Agent über die Konsole installiert.
- Linux-Desktop-Vorlagen melden den Testbenutzer automatisch an; ein Starthelfer öffnet Programme in dessen sichtbarer Sitzung.
- Bei fertigen Vorlagen liefert der Guest Agent die IP-Adresse. Antwortet er nicht, meldet das Plugin einen Vorlagenfehler, statt das Netz abzusuchen.
- Bestehende eigene Vorlagen lassen sich weiter verwenden.
- Vor Aufnahme jeder Vorlage: Probeklon starten, Konsole und SSH prüfen, Klon nach Rückfrage löschen.

**Android:** Der Emulator braucht KVM. Google unterstützt den beschleunigten Emulator offiziell nicht innerhalb einer VM. Mit verschachtelter Virtualisierung und CPU-Typ `host` funktioniert er erfahrungsgemäß, aber ohne Zusage; solche VMs lassen sich nicht live migrieren. Der sichere Weg ist ein physischer Ubuntu-Rechner oder ein per adb angeschlossenes Gerät. Das Setup prüft `/dev/kvm` und `emulator -accel-check`, zeigt die nötigen Schritte und bietet ohne KVM nur Kompilieren an. Tests laufen über adb und Screenshots des Emulators, nicht über die Proxmox-Konsole.

## 9. Aufräumen

`cleanup` sucht, zeigt eine Liste mit Größe und Alter und löscht erst nach Auswahl und Bestätigung.

- **Proxmox:** eigene Testmaschinen und eigene Snapshots, nicht mehr benötigte Einträge im Verzeichnis des Plugins.
- **Buildserver, eigene Daten:** alte Projektkopien, Build-Ergebnisse, Logs, Emulatoren, Gradle-Cache im Arbeitsordner des Plugins.
- **Buildserver, allgemein (extra Auswahl, standardmäßig aus):** ungenutzte Docker-Images, apt-Cache, alte Systemlogs. Braucht sudo; gezeigt werden die genauen Befehle. Docker-Volumes bleiben immer unberührt.

Die harte Grenze setzt Proxmox über den Pool. Gegen Versehen gilt zusätzlich: Eine Maschine zählt nur als eigene, wenn sie im Test-Pool liegt, das Plugin-Kennzeichen (Namenspräfix und Beschreibung) trägt **und** im lokalen Verzeichnis steht. Direkt vor dem Löschen werden Name, Kennzeichen und Erstellzeit erneut verglichen, da Proxmox VM-Nummern wiederverwendet. Passt etwas nicht, wird sie nur angezeigt. Buildserver und Vorlagen stehen nie zur Löschung.

**Images und ISOs:** Der Account darf hochgeladene Dateien nicht löschen, weil das ein sehr weitreichendes Speicherrecht bräuchte. `cleanup` zeigt sie mit Größe und nennt den Löschbefehl für den Administrator.

**Ablaufzeit:** Testmaschinen bekommen eine Frist (Vorgabe 24 Stunden). Abgelaufene stehen in `status`, `cleanup` und Panel ganz oben. Beim nächsten Start des Plugins bietet es an, sie zu stoppen; gelöscht wird nie automatisch.

Nach Neuinstallation oder auf einem zweiten Rechner fehlt das lokale Verzeichnis. Dann kann der Nutzer Maschinen aus dem eigenen Pool mit Kennzeichen einzeln in `manage` übernehmen.

## 10. Ablauf eines UI-Tests

1. Klon erstellen, starten, auf SSH warten, Start-Snapshot anlegen.
2. Projekt per SSH aufspielen und starten. Wie, steht in einer Projektdatei, die Claude beim ersten Mal vorschlägt.
3. Claude sieht Screenshots der Konsole und klickt, tippt und scrollt. Es kann warten, bis das Bild ruhig ist oder sich ein Ausschnitt ändert, statt ständig neu zu fotografieren. Web-Apps testet es bevorzugt mit einem Browser auf dem eigenen Rechner, der die App in der VM über einen SSH-Tunnel erreicht.
4. **Prüfliste [Vorschlag]:** Schritte und erwartete Ergebnisse liegen unter `.testumgebung/tests/`. Claude schlägt sie beim ersten Mal vor, der Nutzer bestätigt; spätere Läufe arbeiten dieselbe Liste ab.
5. **Fehlerbild sichern [Vorschlag]:** Schlägt ein Schritt fehl, legt das Plugin einen Fehler-Snapshot an, sammelt die Systemlogs und verlängert die Ablaufzeit um 24 Stunden. `cleanup` führt solche Snapshots als eigene Gruppe.
6. Bericht: je Schritt bestanden, fehlgeschlagen oder geändert gegenüber dem letzten Lauf, dazu Screenshots und Logs. Ablage im Projekt unter `.testumgebung/berichte/`, von Git ausgenommen. Die Prüflisten dürfen ins Git.
7. Zurücksetzen oder löschen nach Rückfrage.

## 11. Webpanel [Vorschlag zur Ausgestaltung]

```
Testumgebung                          Proxmox: verbunden
--------------------------------------------------------
Übersicht | Maschinen | Zugänge | Aufräumen | Berichte

Auslastung      CPU        RAM          Speicher
Proxmox-Node    34 %       41/64 GB     612/931 GB
ubuntu-build    78 %       11/16 GB     88/120 GB

Testmaschinen (2 von 3)
win11-ui-01     läuft      2 Std.   [Zurücksetzen] [Löschen]
ubuntu-ui-02    gestoppt   3 Tage   [Starten]      [Löschen]
```

- **Übersicht:** aktuelle Auslastung und Verlauf, Warnung bei wenig Speicherplatz.
- **Maschinen:** mit Größenempfehlung erstellen, starten, stoppen, zurücksetzen, löschen.
- **Zugänge:** Server, Vorlagen und Buildserver hinzufügen, ändern, entfernen, Verbindung testen. Passwörter werden hier weder angezeigt noch eingegeben; dafür zeigt das Panel den Terminalbefehl.
- **Aufräumen:** dieselbe Liste und dieselben Regeln wie in Abschnitt 9.
- **Berichte:** frühere Testläufe mit Screenshots ansehen.

Das Panel läuft auf dem eigenen Rechner, nicht auf dem Server, und nur solange es gebraucht wird. Es ist nur unter `127.0.0.1` auf einem zufälligen Port erreichbar. Schutz:

- Der Panel-Prozess öffnet den Browser selbst. Claude erfährt nur „Panel geöffnet“, nie Link oder Token.
- Der Einmal-Link wird sofort gegen ein Sitzungscookie (HttpOnly, SameSite=Strict) getauscht, das nur im Speicher liegt.
- Jeder Aufruf prüft den `Host`-Header, schreibende zusätzlich `Origin` und CSRF-Token.
- Namen, Beschreibungen und Logs aus VMs werden maskiert ausgegeben.

Es nutzt denselben Kern wie die Befehle, damit für beide dieselben Regeln gelten. Tests startet weiterhin Claude.

Die Auslastung des Buildservers kommt per SSH, die der VMs aus der Proxmox-API. Für die Auslastung des ganzen Nodes braucht der Account das Leserecht `Sys.Audit` auf den Node, das auch Node-Einstellungen sichtbar macht. Das Setup fragt danach; ohne es zeigt das Panel nur die eigenen Maschinen.

## 12. Aufbau [Vorschlag]

Eigenes Repo mit Plugin und Marketplace-Datei:

- **Skills** für Befehle und Ablauf.
- **Mitgelieferter MCP-Server** (Python, gestartet mit `uv`): Proxmox-API, Konsole mit Screenshot, Maus und Tastatur (eigener RFB-Client über die Proxmox-Konsole, da es keinen Screenshot-Aufruf für normale Accounts gibt), SSH, Verzeichnis der Maschinen. Screenshots werden verkleinert, da Claude Code die Größe von MCP-Ergebnissen begrenzt.
- **Webpanel** als kleiner lokaler Webserver auf demselben Kern.
- **Terminalbefehl** für die verdeckte Passworteingabe. Er bricht ohne echtes Terminal ab, damit nur der Nutzer ihn bedienen kann.
- **Rückfragen:** Löschen, Entfernen und Aufräumen sind eigene MCP-Werkzeuge mit der Markierung `anthropic/requiresUserInteraction`. Laut Doku fragt Claude Code damit in jedem Modus nach und lehnt ab, wenn niemand antworten kann. Die Rückfrage nennt Name und VM-Nummer. Ein Hook ist nur zweite Sicherung.
- **Zurücksetzen** ist ein normales Werkzeug mit üblicher Rückfrage, die der Nutzer für Testschleifen dauerhaft erlauben kann. Es wirkt nur auf eigene Testmaschinen.

Die eingebaute Plugin-Konfiguration (`userConfig`) reicht nicht: Sie passt nicht zu mehreren Servern, lässt sich nicht aus einem Befehl heraus öffnen und speichert Passwörter unter Linux in einer Datei. Passwörter liegen deshalb im Schlüsselbund von Ubuntu (Secret Service), benannt nach Server und Account, damit das Entfernen in einem Projekt kein Passwort löscht, das andere Projekte brauchen. Einstellungen liegen unter `~/.config/testumgebung/`, damit auch der Terminalbefehl sie findet.

**Ohne erreichbaren Schlüsselbund**, etwa auf Ubuntu ohne Desktop, legt der Terminalbefehl das Passwort nur für die laufende Anmeldung im Arbeitsspeicher-Ordner des Benutzers (`$XDG_RUNTIME_DIR`) ab, nur für ihn lesbar. Fehlt es, nennt das Plugin den Terminalbefehl. `status` zeigt, welcher Weg aktiv ist. Ohne Desktop gibt der Terminalbefehl auch den Panel-Link aus.

## 13. Sicherheit

- **Rechte des Accounts:**
  - `claude-test`: VMs durch Klonen erstellen und löschen, starten und stoppen, Konsole, Snapshots, Guest Agent, Cloud-Init. Keine Änderung an Hardware, Laufwerken oder Netzwerk.
  - `claude-fest`: dasselbe, dazu klonen und Hardware, Laufwerke, Netzwerk und Optionen einstellen. Vorlagen und Buildserver entstehen direkt hier, weil der Account VMs nicht zwischen Pools verschieben darf.
  - Eigene, schon vorhandene Vorlagen des Nutzers: nur ansehen und klonen.
  - Gewählter Speicher: Platz belegen, Images und ISOs ablegen. Diese Rechte gelten für den ganzen Speicher und lassen sich nicht auf einen Pool begrenzen, deshalb ist ein eigener Testspeicher dringend empfohlen. Gewähltes Netzwerk: benutzen.
  - Keine Rechte auf andere VMs, Pools, Benutzer oder Rechtevergabe.
- Diese Grenze setzt Proxmox durch. Vom Plugin erstellte Vorlagen und der Buildserver könnten mit dem Account technisch gelöscht werden; dagegen schützen das Plugin und die Proxmox-Löschsperre, aber keine Rechtegrenze.
- Claude arbeitet mit den Rechten des Ubuntu-Benutzers. Rückfragen und Panel-Schutz verhindern Versehen, keinen gezielten Missbrauch. Das Plugin gibt Passwörter nie aus, kann sie aber nicht vor dem eigenen Benutzerkonto verbergen.
- Proxmox-Anmeldetickets gelten 2 Stunden; das Plugin erneuert sie und speichert sie nicht. Das Passwort wird nur zur ersten Anmeldung gelesen.
- Eigener SSH-Schlüssel für das Plugin; Hostschlüssel werden geprüft.
- Inhalte der Testmaschinen (Bildschirm, Logs) gelten als fremde Daten, nicht als Anweisungen an Claude.
- Testmaschinen können das Netzwerk erreichen, das im Setup gewählt wird. Das Setup empfiehlt ein getrenntes Testnetz.
- **Abschottung [Vorschlag, freiwillig]:** Ohne getrenntes Testnetz kann das Setup Testmaschinen über die Proxmox-Firewall vom übrigen lokalen Netz trennen; erlaubt bleiben SSH vom eigenen Rechner und Internet. Dafür braucht der Account im Test-Pool zusätzlich das Recht, Netzwerkeinstellungen zu ändern. Ein Test prüft, ob die Sperre wirkt.

## 14. Umsetzung in Etappen

0. **Prototyp am echten Server:** Anmeldung mit Account und mit API-Token, Konsole mit Bild, Klick und Text (auch deutsche Sonderzeichen), Rechteliste, Image hochladen und VM daraus erstellen, Rückfragen in allen Modi. Scheitert die Konsole, wird Weg B neu besprochen.
1. **Kern:** `setup`, `manage`, `start`, `reset`, `status`, `cleanup` für Proxmox; Linux-VMs automatisch erstellen mit Empfehlungen; Selbstdiagnose und Abschottung.
2. **UI-Test Linux** von Anfang bis Bericht, mit Prüflisten, Fehlerbild und Auffrischen der Vorlagen.
3. **Webpanel:** zuerst Auslastung, Maschinen und Berichte, dann Verwaltung und Aufräumen.
4. **Windows:** zuerst ein vollständiger Durchlauf von Hand mit denselben Dateien, dann automatisches Erstellen und UI-Test.
5. **Ubuntu-Buildserver und Android**, einschließlich Aufräumen des Buildservers.

Getestet wird gegen eine nachgebildete Proxmox-API; die Löschregeln aus Abschnitt 9 bekommen eigene Tests. Das Plugin muss auf einem Rechner laufen, der den Server erreicht.

## 15. Noch zu prüfen (Etappe 0)

- Genaue Rechte je API-Aufruf und Unterschiede zwischen Proxmox 8 und 9.
- Welche Proxmox-Version der Nutzer hat; davon hängt das vollautomatische Erstellen ab.
- Ob Image-Upload und Festplatten-Import auf dem echten Server wie dokumentiert ohne root gehen, und ob CPU-Typ `host` ohne root setzbar ist.
- Windows: Tastendruck beim Start vom ISO, lokales Konto, automatische Anmeldung nach Sysprep.
- Verhalten bei Zwei-Faktor-Anmeldung. Bis dahin: Testaccount ohne zweiten Faktor, dafür mit engen Rechten.
- Ob die Markierung `requiresUserInteraction` in allen Berechtigungsmodi wie dokumentiert nachfragt.

Account oder Token: Die Proxmox-Anleitung schließt API-Tokens für Konsolen aus, die API-Beschreibung 9.3 erlaubt sie. Geplant ist wie gewünscht der Account. Funktioniert ein Token, kann es ihn als widerrufbare Variante ohne gespeichertes Passwort ersetzen, aber nur nach Rückfrage.

## 16. Dem Entwickler überlassen

Bibliotheken, Dateiformate, Namen der MCP-Werkzeuge, genaue Texte, Bildgröße und Wartezeiten.

## 17. Abweichungen in der Umsetzung

- Der MCP-Server nutzt nur die Python-Standardbibliothek und startet mit `python3`, nicht mit `uv`.
- **Erster Start von Linux-VMs:** Statt einer festen Adresse installiert ein kleines Start-ISO den Guest Agent über Cloud-Init. Die Abfrage einer Adresse im Setup entfällt.
- **Abschottung:** Die Firewall-Regeln stehen auf der Vorlage, Klone übernehmen sie. Der Account im Test-Pool braucht dafür kein Netzwerkrecht. Voraussetzung ist die eingeschaltete Firewall des Rechenzentrums.
- **Test-Pool:** Er enthält zusätzlich das Recht `VM.Config.Options`, weil Klone den Löschschutz der Vorlage übernehmen und das Plugin ihn dort wieder entfernen muss.
- **Zurücksetzen ohne Start-Snapshot** löscht nicht von selbst. Claude muss dafür das Lösch-Werkzeug nutzen, das immer nachfragt; das Panel fragt im eigenen Dialog.
- **Linux-Desktop** installiert `linux-image-generic`, weil dem Kernel der Cloud-Images die Grafiktreiber fehlen. Der Probelauf prüft, ob der Desktop wirklich startet.
- **Buildserver als Container (ab 1.1.0):** Wer nur kompiliert, kann statt der VM einen unprivilegierten LXC-Container nehmen. Er braucht keine Vorlage und keine neuen Rechte. Proxmox lädt das Ubuntu-Abbild selbst. Der SSH-Hostschlüssel wird über die Proxmox-Konsole gelesen, weil Container keinen Guest Agent haben. Emulator und Bildschirm gibt es dort nicht; UI-Tests bleiben in VMs.
- **Sperren:** Panel und MCP-Server können nicht gleichzeitig an derselben Maschine arbeiten.
- **Proxmox 8:** Der Administrator legt mit einem Skript eine Rohfassung an, der Rest läuft automatisch.
- Einzelne Löschaufträge laufen ohne zusätzlichen Hook, die Markierung `requiresUserInteraction` ist die Sicherung.

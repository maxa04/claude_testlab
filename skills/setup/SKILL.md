---
name: setup
description: Führt Schritt für Schritt durch die Einrichtung der Testumgebung. Fragt, ob Zugriff auf Proxmox gewährt wird, und zeigt bei Ja, wie Account, Rechte und Passwort eingerichtet werden. Verwenden, wenn der Nutzer die Testumgebung oder den Proxmox-Zugriff einrichten, ändern oder entziehen will.
---

# Geführtes Setup

Programm: `"${CLAUDE_PLUGIN_ROOT}/bin/testumgebung"`, unten kurz `TU`. In Befehlen immer den vollen Pfad in Anführungszeichen einsetzen.

## Regeln

- In der Sprache des Nutzers, kurz und ohne Fachjargon. Immer nur ein Schritt pro Nachricht, mit Fortschritt („Schritt 3 von 7“).
- Auswahlfragen mit AskUserQuestion stellen, Empfehlung zuerst.
- **Nie nach einem Passwort fragen.** Schickt der Nutzer eines im Chat: nicht verwenden, nicht wiederholen, zum Ändern raten.
- Nie das root-Passwort verlangen und die Administrator-Befehle nie selbst ausführen, auch nicht per SSH. Das macht der Nutzer.
- `TU password` nie selbst ausführen. Der Befehl gehört ins Terminal des Nutzers.
- Ausgaben von Werkzeugen sieht der Nutzer nicht zuverlässig: Befehle, Fingerabdruck und Fehler immer in die eigene Nachricht schreiben.
- Meldet das Programm einen Fehler, ihn erklären und denselben Schritt wiederholen. Nichts überspringen, nichts beschönigen.

## Schritt 1: Voraussetzungen

`TU doctor` und `TU show` ausführen. Fehlendes mit Installationsbefehl nennen. `herkunft` sagt, was schon da ist:
- `Entwurf`: Ein Setup wurde unterbrochen. Fragen, ob es fortgesetzt werden soll, dann beim ersten offenen Schritt weitermachen.
- `Nutzer` oder `Projekt`: schon eingerichtet. Fragen: testen (`TU check`), ändern (betroffener Schritt) oder Zugriff entziehen (letzter Abschnitt).

## Schritt 2: Zugriff auf Proxmox

Fragen: **„Darf Claude auf deinen Proxmox-Server zugreifen?“** Vorher in zwei Sätzen erklären: Claude bekommt einen eigenen Account, der nur in zwei eigenen Bereichen (`claude-test`, `claude-fest`) arbeiten darf. An deine übrigen VMs und an root kommt er nicht.

- **Ja, einrichten:** `TU set proxmox=ja`, weiter mit Schritt 3.
- **Erst mehr erfahren:** erklären, was der Account darf (Test-VMs erstellen, starten, bedienen, löschen; im gewählten Speicher Platz belegen und Images ablegen; das gewählte Netzwerk benutzen) und was nicht (andere VMs, Benutzer, Rechte, Einstellungen des Servers). Ehrlich dazusagen: Die Speicherrechte gelten für den ganzen gewählten Speicher, ein eigener Testspeicher ist deshalb sicherer. Dann erneut fragen.
- **Nein:** `TU set proxmox=nein`. Erklären, dass Test-VMs und UI-Tests dann nicht möglich sind und der Zugriff später mit `/testumgebung:setup` nachgeholt werden kann. Weiter mit Schritt 7.

## Schritt 3: Server finden

Nach der Adresse fragen: die, die im Browser für Proxmox geöffnet wird, z. B. `https://192.168.1.10:8006`. Dann `TU probe ADRESSE`.

- `trusted: true`: `TU set host=ADRESSE`.
- `trusted: false`: bei Proxmox üblich, das Zertifikat ist selbst erstellt. Den Fingerabdruck zeigen und vergleichen lassen: in Proxmox links den Server (Node) anklicken, dann **System → Zertifikate**, das verwendete Zertifikat öffnen (`pveproxy-ssl.pem`, falls vorhanden, sonst `pve-ssl.pem`). Erst wenn der Nutzer bestätigt, dass er übereinstimmt: `TU set host=ADRESSE fingerprint=WERT`. Stimmt er nicht: abbrechen und warnen, dass dort ein anderer Server antworten könnte.

## Schritt 4: Speicher und Netzwerk

Nacheinander fragen und zeigen, wo es steht (Proxmox: **Rechenzentrum → Storage**, beim Node **System → Netzwerk**):
1. Speicher für VM-Festplatten, oft `local-lvm`. Ein eigener Speicher für Tests ist sicherer.
2. Speicher für Images und ISOs, oft `local`.
3. Netzwerk-Bridge, oft `vmbr0`. Ein getrenntes Testnetz ist sicherer.
4. Darf der Account die Auslastung des ganzen Servers lesen? Hilft später bei Größenempfehlungen und Webpanel, zeigt aber auch Einstellungen des Servers. Lesen ja, ändern nein.

`TU set disk_storage=… image_storage=… bridge=… node_audit=ja|nein`

## Schritt 5: Account in Proxmox anlegen

`TU admin-script` ausführen und die Ausgabe **vollständig und unverändert** als Codeblock zeigen. Anleitung dazu:

1. In Proxmox als `root` anmelden, links den Server anklicken, dann **Shell** öffnen.
2. Den Block einfügen und Enter drücken. Am Ende steht „Fertig: Account und Rechte sind angelegt.“
3. **Danach einzeln** diesen Befehl ausführen und ein neues, nur hierfür verwendetes Passwort vergeben (der Accountname steht in `TU show` unter `user`):

```bash
pveum passwd claude-test@pve
```

Kurz sagen, was der Block tut: Rollen, zwei Pools, einen Account und dessen Rechte anlegen; bestehende VMs bleiben unverändert. Er darf mehrfach laufen. Dann auf die Rückmeldung des Nutzers warten. Bei einer Fehlermeldung deren Text zeigen lassen.

## Schritt 6: Passwort hinterlegen und testen

Diesen Befehl mit vollem Pfad zum Kopieren zeigen. Der Nutzer führt ihn in einem **eigenen Terminalfenster** auf diesem Rechner aus, nicht im Chat und nicht mit `!`:

```bash
"${CLAUDE_PLUGIN_ROOT}/bin/testumgebung" password
```

Dazusagen: Die Eingabe bleibt unsichtbar, das Passwort wird sofort geprüft und im Schlüsselbund gespeichert. Nach der Rückmeldung `TU check` ausführen und das Ergebnis zusammenfassen:
- Es fehlen Rechte: Schritt 5 wiederholen.
- Zu viele Rechte: genau nennen, wo sie in Proxmox stehen (**Rechenzentrum → Berechtigungen**), und entfernen lassen.
- Speicher oder Bridge falsch: Schritt 4, danach Schritt 5 erneut, weil sich die Rechte ändern.
- `Import` nicht erlaubt: Hinweis weitergeben, ist kein Fehler.

## Schritt 7: Geltungsbereich und Speichern

Fragen: **Alle meine Projekte** oder **Nur dieses Projekt**. Eine Zusammenfassung zeigen (Adresse, Account, Speicher, Bridge, Geltungsbereich; bei „Nein“ in Schritt 2 nur dies) und Zustimmung holen. Dann `TU save --scope user` oder `TU save --scope project`. Das Programm testet vorher noch einmal.

Zum Schluss sagen, was eingerichtet ist und dass diese Version bisher nur das Setup enthält: Test-VMs erstellen, UI-Tests und Webpanel folgen.

## Zugriff entziehen

`TU admin-script --revoke` zeigen; der Nutzer führt es in der Proxmox-Shell aus. Dazusagen: Der Account und seine Rechte verschwinden, Pools und VMs bleiben. Nach der Rückmeldung `TU forget` (löscht das gespeicherte Passwort), dann `TU set proxmox=nein` und `TU save` mit dem bisherigen Geltungsbereich.

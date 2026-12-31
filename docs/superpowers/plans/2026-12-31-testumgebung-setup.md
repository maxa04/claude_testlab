# Geführtes Setup mit Proxmox-Zugriff: Umsetzungsplan

> **For agentic workers:** REQUIRED SUB-SKILL: superpowers:executing-plans.

**Goal:** `/testumgebung:setup` fragt, ob Proxmox-Zugriff gewährt wird, und führt bei Ja durch die Einrichtung bis zum bestandenen Verbindungstest.

**Architecture:** Ein Skill führt das Gespräch. Ein Python-Programm prüft Eingaben, erzeugt die Befehle für den Administrator, speichert das Passwort und testet Verbindung und Rechte.

**Tech Stack:** Python 3.10+ nur mit Standardbibliothek, `secret-tool`, pytest.

**Spec:** `docs/superpowers/specs/2026-12-31-testumgebung-plugin-design.md` (Abschnitte 7, 12, 13)

## Global Constraints

- Ubuntu als Rechner; Proxmox 8 und 9.
- Passwort nie als Argument, Ausgabe, Log oder Projektdatei; Eingabe nur mit echtem Terminal.
- Nie root; Account in der Realm `pve`, Pools `claude-test` und `claude-fest`.
- Selbst signierte Zertifikate nur nach bestätigtem Fingerabdruck; Prüfung vor dem Senden des Passworts.

## Review Focus

- Shell-Zeichen in Namen: ablehnen, da die Befehle als root laufen.
- Zertifikat wechselt nach der Bestätigung: abbrechen, ohne Passwort zu senden.
- Account mit zu vielen Rechten: deutlich melden.
- Zwei-Faktor am Account: verständliche Meldung.
- Adresse aus dem Browser kopiert (`https://…:8006/#v1`): annehmen.

## Tasks

- [x] **1. Einstellungen** `lib/testumgebung/config.py`: `parse_host(str) -> (host, port)`, `validate(key, value)`, Entwurf, Speichern je Nutzer oder Projekt (mit `.gitignore`).
- [x] **2. Rechte** `rights.py`: `admin_script(cfg)`, `revoke_script(cfg)`, `compare(cfg, version, actual, members) -> (missing, extra)`.
- [x] **3. Proxmox** `proxmox.py`: `probe(host, port)`, `Client.login()`, `Client.get(path)`.
- [x] **4. Passwort** `secret.py`: Schlüsselbund, sonst `$XDG_RUNTIME_DIR`.
- [x] **5. Programm** `cli.py`: `doctor probe set show discard script password check save forget`.
- [x] **6. Skill und Readme**, `claude plugin validate`.

Jede Aufgabe: Test zuerst. Der Test läuft gegen einen nachgebildeten Proxmox-Server mit TLS.

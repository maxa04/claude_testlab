---
name: panel
description: "Öffnet das Webpanel der Testumgebung im Browser: Auslastung, Maschinen, Zugänge, Aufräumen, Berichte. Verwenden, wenn der Nutzer das Panel, eine Übersicht im Browser oder Diagramme zur Auslastung sehen will."
---

# Webpanel öffnen

Diesen Befehl ausführen:

```bash
"${CLAUDE_PLUGIN_ROOT}/scripts/testumgebung" --project "${CLAUDE_PROJECT_DIR}" panel --detach
```

Bei „Panel geöffnet“ dem Nutzer sagen: Es läuft nur auf diesem Rechner und beendet sich nach 30 Minuten ohne Nutzung oder über **Panel beenden**. Der Link ist nur einmal gültig und wird deshalb nicht genannt; zum erneuten Öffnen den Befehl wiederholen.

Ohne Desktop den Befehl ohne `--detach` zeigen. Der Nutzer führt ihn im eigenen Terminal aus und bekommt dort den Link.

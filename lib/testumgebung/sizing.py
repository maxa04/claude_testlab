"""Empfehlungen für CPU, RAM und Festplatte je Testzweck."""
from .config import Fehler

# Startwerte aus Erfahrung; min = offizielle Mindestwerte der Hersteller, soweit es sie gibt.
ZWECKE = {
    "dienst": dict(titel="Skripte und Dienste, Ubuntu Server", cores=2, ram=4, disk=30, min=(1, 2, 10),
                   grund="Reicht für Kommandozeile, Webserver und kleine Datenbanken."),
    "linux-ui": dict(titel="UI-Test Linux-Desktop", cores=4, ram=8, disk=40, min=(2, 4, 25),
                     grund="Schlanker Desktop plus Browser oder eigene App laufen flüssig."),
    "windows-ui": dict(titel="UI-Test Windows 11", cores=4, ram=8, disk=80, min=(2, 4, 64),
                       grund="Microsoft verlangt 2 Kerne, 4 GB RAM und 64 GB. Mit dem Minimum ist Windows sehr träge."),
    "build": dict(titel="Kompilieren, Ubuntu", cores=6, ram=12, disk=80, min=(2, 4, 40),
                  grund="Compiler nutzen viele Kerne; Quellcode und Zwischenstände brauchen Platz."),
    "container": dict(titel="Nur kompilieren, sparsamer Container", cores=4, ram=8, disk=50, min=(2, 4, 25),
                      grund="Belegt RAM und Platz nur bei Bedarf. Für den Android-Emulator ist eine VM nötig."),
    "android": dict(titel="Android kompilieren und ein Emulator", cores=8, ram=24, disk=150, min=(4, 16, 80),
                    grund="Google nennt 16 GB RAM als Minimum für Android Studio mit Emulator und empfiehlt 32 GB."),
}
JE_EMULATOR = (2, 4, 15)
RESERVE = .2


def recommend(zweck, capacity=None, parallel=1, emulators=1):
    """capacity: cores, ram_free, ram_total, disk_free, disk_total in GB; Unbekanntes fehlt oder ist None."""
    if zweck not in ZWECKE:
        raise Fehler(f"Unbekannter Zweck: {zweck}. Möglich: {', '.join(ZWECKE)}")
    z, more = ZWECKE[zweck], max(0, emulators - 1) if zweck == "android" else 0
    want = [a + more * b for a, b in zip((z["cores"], z["ram"], z["disk"]), JE_EMULATOR)]
    low = [a + more * b for a, b in zip(z["min"], JE_EMULATOR)]
    got, notes, fits, c = list(want), [], True, capacity or {}
    limits = (c.get("cores"), _usable(c.get("ram_free"), c.get("ram_total")),
              _usable(c.get("disk_free"), c.get("disk_total")))
    for i, (label, unit) in enumerate((("CPU-Kerne", ""), ("RAM", " GB"), ("Speicherplatz", " GB"))):
        if limits[i] is None:
            notes.append(f"{label}: freie Menge unbekannt, bitte selbst prüfen.")
            continue
        # Verknüpfte Klone teilen sich die Platte der Vorlage, deshalb zählt der Platz nur einmal.
        share = int(limits[i] // (parallel if i < 2 else 1))
        if share < want[i]:
            got[i] = max(low[i], share)
            if share < low[i]:
                fits = False
                notes.append(f"{label}: nötig sind mindestens {low[i]}{unit} je Maschine, verfügbar sind {share}{unit}."
                             + (" Weniger Maschinen gleichzeitig nutzen." if parallel > 1 else ""))
            else:
                notes.append(f"{label}: auf {got[i]}{unit} verkleinert, mehr ist nicht frei.")
    return dict(zweck=zweck, titel=z["titel"], cores=got[0], ram=got[1], disk=got[2], grund=z["grund"],
                minimum=dict(cores=low[0], ram=low[1], disk=low[2]), passt=fits, hinweise=notes)


def _usable(free, total):
    """20 % bleiben immer frei."""
    return None if free is None or total is None else max(0, free - RESERVE * total)


def check_size(zweck, cores, ram, disk):
    low = ZWECKE[zweck]["min"]
    for label, value, minimum in zip(("cores", "ram", "disk"), (cores, ram, disk), low):
        if type(value) is not int or value < minimum:
            raise Fehler(f"{label}: für „{ZWECKE[zweck]['titel']}“ mindestens {minimum}")
    if cores > 128 or ram > 1024 or disk > 8192:
        raise Fehler("Die Größe ist unrealistisch hoch.")

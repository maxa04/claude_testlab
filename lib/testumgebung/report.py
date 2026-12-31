"""Testberichte im Projekt: bericht.json für Vergleich und Panel, bericht.md zum Lesen."""
import json
import re
import shutil
import time
from pathlib import Path

from .config import Fehler
from .core import cache_dir

ERGEBNISSE = ("bestanden", "fehlgeschlagen", "uebersprungen")


def folder(project):
    return Path(project) / ".testumgebung" / "berichte"


def keep_image(png):
    """Legt einen Screenshot ab und gibt seinen Namen zurück. Die letzten 200 bleiben erhalten."""
    images = cache_dir() / "bilder"
    images.mkdir(exist_ok=True)
    name = f"{time.time_ns()}.png"
    (images / name).write_bytes(png)
    for old in sorted(images.glob("*.png"))[:-200]:
        old.unlink(missing_ok=True)
    return name


def _last(project, titel):
    for path in sorted(folder(project).glob("*/bericht.json"), reverse=True):
        try:
            data = json.loads(path.read_text())
            if data.get("titel") == titel:
                return {s["id"]: s["ergebnis"] for s in data["schritte"]}
        except (ValueError, KeyError, TypeError, OSError):
            continue
    return {}


def save(project, titel, maschine, schritte, logs=""):
    """schritte: [{id, titel, ergebnis, notiz?, bild?}]; bild ist ein Name aus keep_image."""
    if not titel or not schritte:
        raise Fehler("Ein Bericht braucht Titel und Schritte.")
    base = folder(project)
    if base.is_symlink() or base.parent.is_symlink():
        raise Fehler(f"{base} darf keine Verknüpfung sein.")
    before, out, copies = _last(project, titel), [], []
    for i, s in enumerate(schritte, 1):
        if s.get("ergebnis") not in ERGEBNISSE:
            raise Fehler(f"Schritt {i}: Ergebnis muss {', '.join(ERGEBNISSE)} sein")
        step = dict(id=str(s.get("id") or i), titel=str(s.get("titel", "")), ergebnis=s["ergebnis"],
                    notiz=str(s.get("notiz") or ""), bild=None)
        step["geaendert"] = step["id"] in before and before[step["id"]] != step["ergebnis"]
        if image := s.get("bild"):
            source = cache_dir() / "bilder" / str(image)
            if not re.fullmatch(r"\d+\.png", str(image)) or not source.exists():
                raise Fehler(f"Schritt {i}: Bild {image} gibt es nicht")
            step["bild"] = f"{i:02}.png"
            copies.append((source, step["bild"]))
        out.append(step)
    target = base / time.strftime("%Y%m%d-%H%M%S")
    target.mkdir(parents=True)
    ignore = base.parent / ".gitignore"
    if not ignore.exists():
        ignore.write_text("berichte/\n")
    for source, name in copies:
        shutil.copyfile(source, target / name)
    failed = sum(s["ergebnis"] == "fehlgeschlagen" for s in out)
    data = dict(titel=titel, datum=time.strftime("%Y-%m-%d %H:%M"), maschine=maschine, schritte=out,
                ergebnis="fehlgeschlagen" if failed else "bestanden")
    (target / "bericht.json").write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    if logs:
        (target / "logs.txt").write_text(logs)
    lines = [f"# {titel}", "", f"{data['datum']} · {maschine} · {len(out) - failed} von {len(out)} ohne Fehler", "",
             "| Schritt | Ergebnis | Notiz |", "|---|---|---|"]
    clean = lambda t: t.replace("|", "\\|").replace("\n", " ")  # noqa: E731
    lines += [f"| {clean(s['titel'])} | {s['ergebnis']}{' (geändert)' if s['geaendert'] else ''} | {clean(s['notiz'])} |"
              for s in out]
    for s in out:
        if s["bild"]:
            lines += ["", f"## {s['titel']}", "", f"![{clean(s['titel'])}]({s['bild']})"]
    (target / "bericht.md").write_text("\n".join(lines) + "\n")
    return dict(ordner=str(target), ergebnis=data["ergebnis"], fehlgeschlagen=failed,
                geaendert=[s["titel"] for s in out if s["geaendert"]])

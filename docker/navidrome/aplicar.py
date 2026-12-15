"""Aplica en la laptop lo que propuso revisar.py (plan.json).
Corre dentro de un contenedor con las mismas rutas que la papelera:
  /music = /srv/datos/musica   /usuario3 = /srv/datos/usuario3   /usuario2 = /srv/datos/usuario2   /trash = papelera

  python aplicar.py plan.json            -> aplica
  python aplicar.py --deshacer log.json  -> regresa las etiquetas como estaban

* etiquetas: título, artista y álbum (mp3, m4a, flac, ogg, wma)
* repetidas del mismo artista: a la papelera (30 días, se restauran desde la app)
* repetidas de artistas distintos: playlist "Repetidas para revisar" (.m3u)
"""
import json
import os
import shutil
import sys
import time
from datetime import datetime

import mutagen

MAP = {"/srv/datos/musica/": "/music/", "/srv/datos/usuario3/": "/usuario3/", "/srv/datos/usuario2/": "/usuario2/"}
TRASH = "/trash"
SIDE_EXTS = (".lrc", ".txt")


def local(p):
    for host, cont in MAP.items():
        if p.startswith(host):
            return cont + p[len(host):]
    raise ValueError(f"ruta fuera de la música: {p}")


def root_of(p):
    for root in ("/music", "/usuario3", "/usuario2"):
        if p.startswith(root + "/"):
            return root
    raise ValueError(f"ruta fuera de la música: {p}")


def read_tags(f, wma):
    if wma:
        g = lambda k: str(f.tags.get(k, [""])[0]) if f.tags and f.tags.get(k) else ""
        return {"title": g("Title"), "artist": g("Author"), "album": g("WM/AlbumTitle")}
    g = lambda k: (f.tags.get(k) or [""])[0] if f.tags else ""
    return {"title": g("title"), "artist": g("artist"), "album": g("album")}


def write_tags(path, title, artist, album=None, exacto=False):
    """Escribe lo que no esté vacío. exacto=True (para deshacer el álbum) escribe el álbum aunque sea ""."""
    wma = path.lower().endswith(".wma")
    f = mutagen.File(path, easy=not wma)
    if f is None:
        raise ValueError("formato no reconocido")
    if f.tags is None:
        f.add_tags()
    old = read_tags(f, wma)
    if wma:
        if title:
            f.tags["Title"] = [title]
        if artist:
            f.tags["Author"] = [artist]
        if album or (exacto and album is not None):
            f.tags["WM/AlbumTitle"] = [album]
    else:
        if title:
            f.tags["title"] = [title]
        if artist:
            f.tags["artist"] = [artist]
        if album or (exacto and album is not None):
            if album:
                f.tags["album"] = [album]
            elif "album" in f.tags:
                del f.tags["album"]
    f.save()
    return old


def to_trash(path, i, title, artist):
    """Mueve a la papelera y devuelve el nombre del elemento (carpeta) creado."""
    root = root_of(path)
    rel = os.path.relpath(path, root)
    stamp = datetime.now().strftime("%Y-%m-%d_%H%M%S") + f"_{i:04d}"
    dst = os.path.join(TRASH, stamp, rel)
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    shutil.move(path, dst)
    stem = os.path.splitext(path)[0]
    for ext in SIDE_EXTS:
        if os.path.isfile(stem + ext):
            shutil.move(stem + ext, os.path.splitext(dst)[0] + ext)
    with open(os.path.join(TRASH, stamp, ".info.json"), "w", encoding="utf-8") as f:
        json.dump({"user": "revisión", "song_id": "", "file": rel, "root": root, "date": stamp,
                   "title": title, "artist": artist}, f, ensure_ascii=False)
    return stamp


def write_m3u(root, name, paths):
    if not paths:
        return
    out = os.path.join(root, f"{name}.m3u")
    with open(out, "w", encoding="utf-8") as f:
        f.write("#EXTM3U\n")
        for p in paths:
            f.write(os.path.relpath(p, root) + "\n")
    print(f"playlist: {out} ({len(paths)} canciones)")


def apply(plan_file):
    plan = json.load(open(plan_file, encoding="utf-8"))
    log = {"tags": [], "trash": []}
    ok = bad = 0
    for c in plan.get("tags", []):
        p = local(c["path"])
        if not os.path.isfile(p):
            continue
        try:
            old = write_tags(p, c.get("title", ""), c.get("artist", ""), c.get("album") or None)
            log["tags"].append({"path": p, "old": old, "album_cambiado": bool(c.get("album"))})
            ok += 1
        except Exception as e:
            bad += 1
            print(f"  error en {p}: {e}")
    print(f"etiquetas: {ok} arregladas, {bad} con error")

    moved = 0
    for i, d in enumerate(plan.get("trash", [])):
        p = local(d["path"])
        if os.path.isfile(p):
            item = to_trash(p, i, d.get("title", ""), d.get("artist", ""))
            log["trash"].append({"item": item, "path": p})
            moved += 1
    print(f"repetidas a la papelera: {moved}")

    rev = [local(p) for p in plan.get("review", [])]  # vacío = no se toca ningún .m3u
    write_m3u("/music", "Repetidas para revisar", [p for p in rev if p.startswith("/music/")])
    write_m3u("/usuario3", "Repetidas para revisar (Usuario3)", [p for p in rev if p.startswith("/usuario3/")])

    out = os.path.join(TRASH, f"revision-{time.strftime('%Y%m%d-%H%M%S')}.json")
    json.dump(log, open(out, "w", encoding="utf-8"), ensure_ascii=False)
    print(f"\nPara deshacer: python aplicar.py --deshacer {out}")


def undo(log_file):
    log = json.load(open(log_file, encoding="utf-8"))
    n = 0
    for t in log["tags"]:
        if os.path.isfile(t["path"]):
            # el álbum solo se restaura si el plan lo cambió (logs viejos no lo traen)
            album = t["old"].get("album") if t.get("album_cambiado") else None
            write_tags(t["path"], t["old"]["title"], t["old"]["artist"], album, exacto=album is not None)
            n += 1
    print(f"Deshecho: {n} canciones")
    # regresa de la papelera lo que este registro movió (nunca sobrescribe)
    r = f = 0
    for t in log.get("trash", []):
        folder = os.path.join(TRASH, t["item"])
        info = os.path.join(folder, ".info.json")
        if not os.path.isfile(info):
            f += 1
            print(f"  ya no está en la papelera: {t['item']}")
            continue
        d = json.load(open(info, encoding="utf-8"))
        src = os.path.join(folder, d["file"])
        dst = os.path.join(d["root"], d["file"])
        if os.path.exists(dst) or not os.path.isfile(src):
            f += 1
            print(f"  no se restauró (ya existe o falta): {dst}")
            continue
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.move(src, dst)
        stem = os.path.splitext(src)[0]
        for ext in SIDE_EXTS:
            if os.path.isfile(stem + ext) and not os.path.exists(os.path.splitext(dst)[0] + ext):
                shutil.move(stem + ext, os.path.splitext(dst)[0] + ext)
        os.remove(info)
        for dp, _, _ in sorted(os.walk(folder), key=lambda w: -len(w[0])):
            try:
                os.rmdir(dp)  # solo carpetas vacías
            except OSError:
                pass
        r += 1
    if log.get("trash"):
        print(f"Restauradas de la papelera: {r}, no restauradas: {f}")


if __name__ == "__main__":
    if sys.argv[1] == "--deshacer":
        undo(sys.argv[2])
    else:
        apply(sys.argv[1])

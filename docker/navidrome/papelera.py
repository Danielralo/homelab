#!/usr/bin/env python3
"""
RM Music · Servicio de apoyo para Navidrome (papelera, "De los dos", updates)

Servicio pequeño (solo librería estándar de Python) que da a la app RM Music:

  * Papelera: eliminar canciones (solo admin) y restaurarlas.
  * "De los dos": una playlist que TODOS los usuarios pueden editar
    (Navidrome solo deja editar una playlist a su dueño).
  * Actualizaciones: el admin publica el APK y los demás lo descargan.

Papelera:

  * Solo usuarios ADMIN de Navidrome pueden eliminar (se verifica con
    Navidrome usando el mismo token que usa la app).
  * Nada se borra de inmediato: el archivo se mueve a /trash/<fecha>/...
    y se elimina para siempre a los TRASH_DAYS días (30 por defecto).
  * Después de mover el archivo pide a Navidrome que vuelva a escanear.

Endpoints (todos usan los parámetros de autenticación Subsonic u, t, s):
  GET  /health                  -> {"ok": true}
  GET  /can-delete?u&t&s        -> {"admin": true|false}
  POST /delete?u&t&s&id=<song>  -> {"ok": true, "trashed": "..."}
  GET  /trash?u&t&s             -> lista de lo que hay en la papelera
  POST /restore?u&t&s&item=<..> -> regresa un archivo de la papelera
  GET  /together                -> {"songs": [{"id","by","at"}]}  (cualquier usuario)
  POST /together/add?ids=a,b    -> agrega canciones                (cualquier usuario)
  POST /together/remove?id=a    -> quita una canción               (cualquier usuario)
  GET  /app/version             -> {"code": 5, "name": "1.1.0"}    (cualquier usuario)
  GET  /app/apk                 -> el APK más reciente              (cualquier usuario)
  POST /app/upload?code&name    -> sube un APK nuevo (cuerpo = APK) (solo admin)

Variables de entorno:
  NAVIDROME_URL  URL interna de Navidrome (por defecto http://navidrome:4533)
  NAVIDROME_DB   ruta de navidrome.db (por defecto /navidrome-data/navidrome.db)
  MUSIC_DIRS     carpetas de música tal como las ve Navidrome, separadas por
                 comas (por defecto /music). Ej.: /music,/usuario3
  TRASH_DIR      carpeta papelera (por defecto /trash)
  TRASH_DAYS     días antes de borrar para siempre (por defecto 30)
  DATA_DIR       datos de "De los dos" y el APK (por defecto /data)
  PORT           puerto (por defecto 4534)
"""

import json
import os
import shutil
import sqlite3
import sys
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

NAVIDROME_URL = os.environ.get("NAVIDROME_URL", "http://navidrome:4533").rstrip("/")
NAVIDROME_DB = os.environ.get("NAVIDROME_DB", "/navidrome-data/navidrome.db")
MUSIC_DIRS = [os.path.realpath(p.strip())
              for p in os.environ.get("MUSIC_DIRS", os.environ.get("MUSIC_DIR", "/music")).split(",")
              if p.strip()]
TRASH_DIR = os.path.realpath(os.environ.get("TRASH_DIR", "/trash"))
TRASH_DAYS = int(os.environ.get("TRASH_DAYS", "30"))
DATA_DIR = os.path.realpath(os.environ.get("DATA_DIR", "/data"))
PORT = int(os.environ.get("PORT", "4534"))
TOGETHER_FILE = os.path.join(DATA_DIR, "de_los_dos.json")
APP_DIR = os.path.join(DATA_DIR, "app")
MAX_APK = 200 * 1024 * 1024
_lock = threading.Lock()

# archivos que acompañan a la canción y se mueven con ella
SIDE_EXTS = (".lrc", ".txt")


def log(*a):
    print(datetime.now().strftime("%Y-%m-%d %H:%M:%S"), *a, flush=True)


# ---------------------------------------------------------------- Navidrome
def subsonic(method, auth, **params):
    q = {"u": auth["u"], "t": auth["t"], "s": auth["s"],
         "v": "1.16.1", "c": "RMPapelera", "f": "json", **params}
    url = f"{NAVIDROME_URL}/rest/{method}?{urllib.parse.urlencode(q)}"
    with urllib.request.urlopen(url, timeout=15) as r:
        data = json.loads(r.read().decode("utf-8"))
    resp = data.get("subsonic-response", {})
    if resp.get("status") != "ok":
        raise PermissionError(resp.get("error", {}).get("message", "no autorizado"))
    return resp


_auth_cache = {}  # (u, t, s) -> (hasta cuándo, es_admin)


def check_user(auth):
    """None si el token no es válido; si lo es, True/False según sea admin.
    Se recuerda 5 minutos para no preguntarle a Navidrome en cada petición."""
    if not all(auth.get(k) for k in ("u", "t", "s")):
        return None
    key = (auth["u"], auth["t"], auth["s"])
    hit = _auth_cache.get(key)
    if hit and hit[0] > time.time():
        return hit[1]
    try:
        resp = subsonic("getUser", auth, username=auth["u"])
        admin = bool(resp.get("user", {}).get("adminRole"))
    except Exception as e:  # token inválido, Navidrome caído, etc.
        log("auth falló:", e)
        return None
    _auth_cache[key] = (time.time() + 300, admin)
    return admin


def is_admin(auth):
    """El token debe ser válido y el usuario debe ser administrador."""
    return check_user(auth) is True


def song_path(song_id):
    """Ruta real del archivo según la base de datos de Navidrome (solo lectura)."""
    uri = f"file:{NAVIDROME_DB}?mode=ro"
    con = sqlite3.connect(uri, uri=True, timeout=10)
    try:
        try:  # Navidrome con varias bibliotecas: la ruta es relativa a su biblioteca
            row = con.execute(
                "SELECT mf.path, l.path FROM media_file mf "
                "LEFT JOIN library l ON l.id = mf.library_id WHERE mf.id = ?",
                (song_id,)).fetchone()
        except sqlite3.OperationalError:  # versiones viejas: sin tabla library
            r = con.execute("SELECT path FROM media_file WHERE id = ?", (song_id,)).fetchone()
            row = (r[0], None) if r else None
    finally:
        con.close()
    if not row:
        raise FileNotFoundError("Canción no encontrada en Navidrome")
    path, lib = row
    if not os.path.isabs(path):
        path = os.path.join(lib or MUSIC_DIRS[0], path)
    return os.path.realpath(path)


def root_of(path):
    """Biblioteca (carpeta de música) que contiene la ruta, o None."""
    for base in MUSIC_DIRS:
        if inside(path, base):
            return base
    return None


def inside(path, base):
    return os.path.commonpath([path, base]) == base


# ---------------------------------------------------------------- Papelera
def trash_song(song_id, user, title="", artist=""):
    src = song_path(song_id)
    root = root_of(src)
    if root is None:
        raise PermissionError("La ruta está fuera de las carpetas de música")
    if not os.path.isfile(src):
        raise FileNotFoundError("El archivo ya no existe")
    rel = os.path.relpath(src, root)
    stamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
    dst = os.path.join(TRASH_DIR, stamp, rel)
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    shutil.move(src, dst)
    # letras u otros archivos con el mismo nombre
    stem = os.path.splitext(src)[0]
    for ext in SIDE_EXTS:
        if os.path.isfile(stem + ext):
            shutil.move(stem + ext, os.path.splitext(dst)[0] + ext)
    # anota quién y qué, para poder restaurar
    with open(os.path.join(TRASH_DIR, stamp, ".info.json"), "w", encoding="utf-8") as f:
        json.dump({"user": user, "song_id": song_id, "file": rel, "root": root, "date": stamp,
                   "title": title, "artist": artist}, f, ensure_ascii=False)
    log(f"{user} movió a la papelera: {rel}")
    return f"{stamp}/{rel}"


def list_trash():
    out = []
    if not os.path.isdir(TRASH_DIR):
        return out
    for stamp in sorted(os.listdir(TRASH_DIR), reverse=True):
        info = os.path.join(TRASH_DIR, stamp, ".info.json")
        if os.path.isfile(info):
            with open(info, encoding="utf-8") as f:
                d = json.load(f)
            d["item"] = stamp
            age = (time.time() - os.path.getmtime(os.path.join(TRASH_DIR, stamp))) / 86400
            d["days_left"] = max(0, int(TRASH_DAYS - age))
            out.append(d)
    return out


def restore(item):
    folder = os.path.realpath(os.path.join(TRASH_DIR, item))
    if not inside(folder, TRASH_DIR) or folder == TRASH_DIR or not os.path.isdir(folder):
        raise FileNotFoundError("No existe en la papelera")
    with open(os.path.join(folder, ".info.json"), encoding="utf-8") as f:
        info = json.load(f)
    rel = info["file"]
    root = info.get("root") or MUSIC_DIRS[0]
    if root not in MUSIC_DIRS:
        raise PermissionError("Biblioteca desconocida")
    src = os.path.join(folder, rel)
    dst = os.path.realpath(os.path.join(root, rel))
    if not inside(dst, root):
        raise PermissionError("Ruta inválida")
    if os.path.exists(dst):
        raise FileExistsError("Ya existe un archivo con ese nombre")
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    shutil.move(src, dst)
    stem = os.path.splitext(src)[0]
    for ext in SIDE_EXTS:
        if os.path.isfile(stem + ext):
            shutil.move(stem + ext, os.path.splitext(dst)[0] + ext)
    shutil.rmtree(folder, ignore_errors=True)
    log("restaurada:", rel)
    return rel


# ---------------------------------------------------------------- De los dos
def together_load():
    try:
        with open(TOGETHER_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return []


def together_save(songs):
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = TOGETHER_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(songs, f, ensure_ascii=False)
    os.replace(tmp, TOGETHER_FILE)


def together_add(ids, user):
    with _lock:
        songs = together_load()
        have = {s["id"] for s in songs}
        now = datetime.now().strftime("%Y-%m-%d %H:%M")
        new = [i for i in dict.fromkeys(ids) if i and i not in have]
        songs.extend({"id": i, "by": user, "at": now} for i in new)
        together_save(songs)
    if new:
        log(f"{user} agregó {len(new)} a De los dos")
    return len(new)


def together_remove(song_id, user):
    with _lock:
        songs = [s for s in together_load() if s["id"] != song_id]
        together_save(songs)
    log(f"{user} quitó una canción de De los dos")


# ---------------------------------------------------------------- Actualizaciones
def app_version():
    try:
        with open(os.path.join(APP_DIR, "version.json"), encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return {}


def purge_loop():
    """Borra para siempre lo que lleva más de TRASH_DAYS días en la papelera."""
    while True:
        try:
            limit = time.time() - TRASH_DAYS * 86400
            if os.path.isdir(TRASH_DIR):
                for name in os.listdir(TRASH_DIR):
                    p = os.path.join(TRASH_DIR, name)
                    if os.path.isdir(p) and os.path.getmtime(p) < limit:
                        shutil.rmtree(p, ignore_errors=True)
                        log("borrado para siempre:", name)
        except Exception as e:
            log("error limpiando papelera:", e)
        time.sleep(6 * 3600)


def rescan(auth):
    try:
        subsonic("startScan", auth)
    except Exception as e:
        log("no se pudo pedir el escaneo:", e)


# ---------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    server_version = "RMPapelera/1.1"

    def log_message(self, *a):  # silencio: ya registramos lo importante
        pass

    def _send(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_apk(self):
        apk = os.path.join(APP_DIR, "RM-Music.apk")
        if not os.path.isfile(apk):
            return self._send(404, {"error": "Todavía no hay APK publicado"})
        self.send_response(200)
        self.send_header("Content-Type", "application/vnd.android.package-archive")
        self.send_header("Content-Length", str(os.path.getsize(apk)))
        self.end_headers()
        with open(apk, "rb") as f:
            shutil.copyfileobj(f, self.wfile, 256 * 1024)

    def _receive_apk(self, q, user):
        size = int(self.headers.get("Content-Length") or 0)
        code = int(q.get("code") or 0)
        if not 0 < size <= MAX_APK or code <= 0:
            return self._send(400, {"error": "APK o versión inválidos"})
        os.makedirs(APP_DIR, exist_ok=True)
        tmp = os.path.join(APP_DIR, "subiendo.apk")
        left = size
        with open(tmp, "wb") as f:
            while left > 0:
                chunk = self.rfile.read(min(256 * 1024, left))
                if not chunk:
                    break
                f.write(chunk)
                left -= len(chunk)
        if left > 0:
            os.remove(tmp)
            return self._send(400, {"error": "Subida incompleta"})
        with _lock:
            os.replace(tmp, os.path.join(APP_DIR, "RM-Music.apk"))
            with open(os.path.join(APP_DIR, "version.json"), "w", encoding="utf-8") as f:
                json.dump({"code": code, "name": q.get("name", ""), "by": user,
                           "at": datetime.now().strftime("%Y-%m-%d %H:%M")}, f)
        log(f"{user} publicó la versión {q.get('name', '')} ({code})")
        return self._send(200, {"ok": True})

    def _route(self):
        url = urllib.parse.urlparse(self.path)
        q = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
        auth = {k: q.get(k, "") for k in ("u", "t", "s")}
        path = url.path.rstrip("/")

        if path == "/health":
            return self._send(200, {"ok": True})
        role = check_user(auth)
        if path == "/can-delete":
            return self._send(200, {"admin": role is True})
        if role is None:
            return self._send(401, {"error": "Usuario o token inválido"})

        try:
            # ---- cualquier usuario ----
            if path == "/together":
                return self._send(200, {"songs": together_load()})
            if path == "/together/add" and self.command == "POST":
                ids = [i for i in q.get("ids", "").split(",") if i]
                return self._send(200, {"ok": True, "added": together_add(ids, auth["u"])})
            if path == "/together/remove" and self.command == "POST":
                together_remove(q.get("id", ""), auth["u"])
                return self._send(200, {"ok": True})
            if path == "/app/version":
                return self._send(200, app_version())
            if path == "/app/apk":
                return self._send_apk()

            # ---- solo admin ----
            if role is not True:
                return self._send(403, {"error": "Solo un administrador puede hacer esto"})
            if path == "/app/upload" and self.command == "POST":
                return self._receive_apk(q, auth["u"])
            if path == "/delete" and self.command == "POST":
                trashed = trash_song(q.get("id", ""), auth["u"], q.get("title", ""), q.get("artist", ""))
                threading.Thread(target=rescan, args=(auth,), daemon=True).start()
                return self._send(200, {"ok": True, "trashed": trashed})
            if path == "/trash":
                return self._send(200, {"items": list_trash(), "days": TRASH_DAYS})
            if path == "/restore" and self.command == "POST":
                rel = restore(q.get("item", ""))
                threading.Thread(target=rescan, args=(auth,), daemon=True).start()
                return self._send(200, {"ok": True, "restored": rel})
        except (FileNotFoundError, FileExistsError, PermissionError) as e:
            return self._send(400, {"error": str(e)})
        except Exception as e:
            log("error:", e)
            return self._send(500, {"error": "Error en el servidor"})
        return self._send(404, {"error": "No encontrado"})

    do_GET = _route
    do_POST = _route


def main():
    os.makedirs(TRASH_DIR, exist_ok=True)
    os.makedirs(DATA_DIR, exist_ok=True)
    if not os.path.isfile(NAVIDROME_DB):
        log(f"AVISO: no encuentro la base de datos de Navidrome en {NAVIDROME_DB}")
    threading.Thread(target=purge_loop, daemon=True).start()
    log(f"Papelera lista en el puerto {PORT} · música={','.join(MUSIC_DIRS)} · papelera={TRASH_DIR} "
        f"· se borra a los {TRASH_DAYS} días")
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    sys.exit(main())

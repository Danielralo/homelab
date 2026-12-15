#!/usr/bin/env python3
"""
RM Movies · Subida de fotos a Jellyfin

Servicio pequeño (solo librería estándar de Python) para que la app RM Movies
pueda SUBIR fotos y videos del teléfono a la biblioteca de fotos de Jellyfin.

  * Solo el dueño puede subir: el token que manda la app se verifica con
    Jellyfin (/Users/Me). El usuario tiene que ser administrador y, si se
    define OWNER_USER, llamarse exactamente así.
  * El archivo se guarda en PHOTOS_DIR/<SUBFOLDER>/<año-mes>/ y luego se le
    avisa a Jellyfin para que lo agregue al instante.
  * Borrar NO pasa por aquí: la app usa la API de Jellyfin (DELETE /Items),
    que elimina el archivo del disco para siempre.

Endpoints:
  GET  /health                         -> {"ok": true}
  GET  /can-upload   (X-Emby-Token)    -> {"owner": true|false}
  POST /upload?name=<archivo>&date=<ms> (X-Emby-Token, cuerpo = bytes)
                                       -> {"ok": true, "path": "..."}
  POST /to-series   (X-Emby-Token, JSON) mueve capítulos que quedaron en
        películas a SERIES_DIR/<serie>/Season NN/<serie> - SxxEyy.ext
        {"show": "American Horror Story",
         "items": [{"path": "/media/peliculas/x.mkv", "season": 2, "episode": 3}]}
                                       -> {"ok": true, "moved": [...], "errors": [...]}
  GET  /app/version (X-Emby-Token de cualquier usuario) -> {"version": "1.4.0", "build": 7, "size": n}
  GET  /app/apk     (X-Emby-Token de cualquier usuario) -> el APK más nuevo
  GET  /intro?series=<id>&path=<ruta del capítulo> (cualquier usuario)
                                       -> {"seconds": 85|null, "start": 12.3|null, "end": 71.9|null}
       start/end: intro detectada sola comparando el audio de los capítulos
  POST /intro  {"series": id, "seconds": n} (cualquier usuario)
       duración de la intro de una serie, para el botón "Saltar intro"

Variables de entorno:
  JELLYFIN_URL  URL de Jellyfin vista desde este contenedor (http://127.0.0.1:8096)
  PHOTOS_DIR    carpeta de la biblioteca de fotos tal como la ve ESTE contenedor
  JELLYFIN_PHOTOS_DIR  la misma carpeta tal como la ve el contenedor de Jellyfin
  SUBFOLDER     subcarpeta para lo que se sube (por defecto "Desde el telefono")
  OWNER_USER    nombre de tu usuario de Jellyfin (recomendado)
  MAX_MB        tamaño máximo por archivo (por defecto 4096)
  PORT          puerto (por defecto 8097)
  MOVIES_DIR    carpeta de películas (misma ruta que ve Jellyfin), p. ej. /media/peliculas
  SERIES_DIR    carpeta de series   (misma ruta que ve Jellyfin), p. ej. /media/series
  APP_DIR       carpeta con RM-Movies.apk, version.json e intros.json (p. ej. /rmapp)
  AUTO_INTROS   "1" = detectar intros solas (necesita fpcalc / chromaprint)
  INTRO_SCAN_MIN  minutos del inicio de cada capítulo que se analizan (por defecto 12)
  CREDITS_SCAN_MIN  minutos del final que se analizan para hallar los créditos (por defecto 6; necesita ffmpeg)
"""

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

JELLYFIN_URL = os.environ.get("JELLYFIN_URL", "http://127.0.0.1:8096").rstrip("/")
PHOTOS_DIR = os.path.realpath(os.environ.get("PHOTOS_DIR", "/fotos"))
JELLYFIN_PHOTOS_DIR = os.environ.get("JELLYFIN_PHOTOS_DIR", PHOTOS_DIR).rstrip("/")
SUBFOLDER = os.environ.get("SUBFOLDER", "Desde el telefono")
OWNER_USER = os.environ.get("OWNER_USER", "").strip()
MAX_BYTES = int(os.environ.get("MAX_MB", "4096")) * 1024 * 1024
PORT = int(os.environ.get("PORT", "8097"))
MOVIES_DIR = os.path.realpath(os.environ.get("MOVIES_DIR", "/media/peliculas"))
SERIES_DIR = os.path.realpath(os.environ.get("SERIES_DIR", "/media/series"))
# Acomodo automático: capítulos (SxxEyy) que caen en películas se mueven solos a series.
AUTO_SERIES = os.environ.get("AUTO_SERIES", "1") == "1"
AUTO_EVERY = int(os.environ.get("AUTO_EVERY", "60"))          # segundos entre revisiones
AUTO_MIN_AGE = int(os.environ.get("AUTO_MIN_AGE", "120"))     # segundos sin cambiar = descarga terminada
JELLYFIN_API_KEY = os.environ.get("JELLYFIN_API_KEY", "").strip()  # opcional, para avisar al instante
APP_DIR = os.path.realpath(os.environ.get("APP_DIR", "/rmapp"))
_intro_lock = threading.Lock()
AUTO_INTROS = os.environ.get("AUTO_INTROS", "1") == "1"
INTRO_SCAN = int(os.environ.get("INTRO_SCAN_MIN", "12")) * 60
CREDITS_SCAN = int(os.environ.get("CREDITS_SCAN_MIN", "6")) * 60
AUTO_INTROS_FILE = "intros-auto.json"
VIDEO_EXT = {".mkv", ".mp4", ".avi", ".m4v", ".mov", ".ts", ".webm", ".wmv", ".mpg", ".mpeg"}

ALLOWED_EXT = {".jpg", ".jpeg", ".png", ".heic", ".heif", ".webp", ".gif", ".bmp",
               ".mp4", ".mov", ".m4v", ".3gp", ".mkv", ".webm"}


def log(*a):
    print(datetime.now().strftime("%Y-%m-%d %H:%M:%S"), *a, flush=True)


def jf(method, path, token, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(f"{JELLYFIN_URL}{path}", data=data, method=method, headers={
        # Solo el token: Jellyfin lo liga al dispositivo que lo creó (el teléfono);
        # si aquí se mandara otro DeviceId, lo rechaza con 401.
        "Authorization": f'MediaBrowser Token="{token}"',
        "Content-Type": "application/json",
    })
    with urllib.request.urlopen(req, timeout=15) as r:
        raw = r.read()
    return json.loads(raw) if raw else None


def jf_user(token):
    """Usuario de Jellyfin dueño del token (cualquier usuario), o None."""
    if not token or not re.fullmatch(r"[A-Za-z0-9]{16,128}", token):
        return None
    try:
        return jf("GET", "/Users/Me", token)
    except Exception as e:
        log("token rechazado:", e)
        return None


def read_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def is_owner(token):
    """El token debe ser válido, de un administrador y (si se configuró) del dueño."""
    if not token or not re.fullmatch(r"[A-Za-z0-9]{16,128}", token):
        return False
    try:
        me = jf("GET", "/Users/Me", token)
    except Exception as e:
        log("token rechazado:", e)
        return False
    if not (me.get("Policy") or {}).get("IsAdministrator"):
        log("no es admin:", me.get("Name"))
        return False
    if OWNER_USER and me.get("Name") != OWNER_USER:
        log("no es el dueño:", me.get("Name"))
        return False
    return True


def safe_name(name):
    name = os.path.basename(urllib.parse.unquote(name or "")).strip()
    name = re.sub(r"[^\w.\- ()]", "_", name)[:150]
    if not name or name.startswith("."):
        name = datetime.now().strftime("IMG_%Y%m%d_%H%M%S.jpg")
    return name


def unique_path(folder, name):
    base, ext = os.path.splitext(name)
    path, n = os.path.join(folder, name), 1
    while os.path.exists(path):
        path = os.path.join(folder, f"{base} ({n}){ext}")
        n += 1
    return path


def safe_folder(name):
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", (name or "")).strip(" .")
    if name in ("", ".", ".."):
        return ""
    return name[:120]


def move_to_series(show, items):
    """Mueve cada capítulo (y sus subtítulos) a la carpeta de la serie."""
    show = safe_folder(show)
    if not show:
        raise ValueError("falta el nombre de la serie")
    moved, errors, updates = [], [], []
    for it in items:
        src = os.path.realpath(str(it.get("path") or ""))
        try:
            season = int(it.get("season"))
            episode = int(it.get("episode"))
        except (TypeError, ValueError):
            errors.append({"path": src, "error": "falta temporada o capítulo"})
            continue
        if not src.startswith(MOVIES_DIR + os.sep) or not os.path.isfile(src):
            errors.append({"path": src, "error": "no está en la carpeta de películas"})
            continue
        stem, ext = os.path.splitext(src)
        if ext.lower() not in VIDEO_EXT:
            errors.append({"path": src, "error": "no es un video"})
            continue
        folder = os.path.join(SERIES_DIR, show, f"Season {season:02d}")
        os.makedirs(folder, exist_ok=True)
        new_stem = f"{show} - S{season:02d}E{episode:02d}"
        dest = unique_path(folder, new_stem + ext.lower())
        new_stem = os.path.splitext(dest)[0]
        try:
            # subtítulos y otros archivos que acompañan al video (mismo nombre base)
            src_dir, base = os.path.dirname(src), os.path.basename(stem)
            sides = [f for f in os.listdir(src_dir)
                     if f.startswith(base + ".") and os.path.join(src_dir, f) != src]
            os.rename(src, dest)
            updates += [{"Path": src, "UpdateType": "Deleted"}, {"Path": dest, "UpdateType": "Created"}]
            for f in sides:
                suffix = f[len(base):]          # p. ej. ".es-MX.srt"
                os.rename(os.path.join(src_dir, f), new_stem + suffix)
            # si el video estaba en su propia carpeta y quedó vacía, se borra
            if src_dir != MOVIES_DIR and not os.listdir(src_dir):
                os.rmdir(src_dir)
            moved.append({"from": src, "to": dest})
            log("a series:", src, "->", dest)
        except OSError as e:
            errors.append({"path": src, "error": str(e)})
    return moved, errors, updates


EP_RE = re.compile(r"[Ss](\d{1,2})[ ._-]*[Ee](\d{1,3})")
EP_RE2 = re.compile(r"(?<![0-9A-Za-z])(\d{1,2})[xX](\d{2,3})(?!\d)")


def clean_show(text):
    text = re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", text)
    text = re.sub(r"[._]+", " ", text)
    return re.sub(r"\s+", " ", text).strip(" -")


def norm(text):
    return re.sub(r"[^a-z0-9]", "", text.lower())


def norm_show(text):
    """Para comparar nombres de serie sin importar el año: "Revenge of Others (2022)" = "Revenge_of_Others_2022"."""
    return norm(re.sub(r"(?<!\d)(19|20)\d{2}(?!\d)", " ", text))


def guess_episode(path):
    """(serie, temporada, capítulo) a partir del nombre, o None si no es capítulo."""
    name = os.path.basename(path)
    m = EP_RE.search(name) or EP_RE2.search(name)
    if not m:
        return None
    show = clean_show(name[:m.start()])
    if not show:  # "S01E01.mkv" dentro de una carpeta con el nombre de la serie
        parent = os.path.dirname(path)
        if parent != MOVIES_DIR:
            show = clean_show(re.split(r"[Ss]\d{1,2}|[Tt]emporada|[Ss]eason", os.path.basename(parent))[0])
    if not show:
        return None
    # usa el nombre exacto de una serie que ya exista (American_Horror_Story -> American Horror Story),
    # aunque uno traiga el año y el otro no
    try:
        dirs = os.listdir(SERIES_DIR)
        exact = [d for d in dirs if norm(d) == norm(show)]
        loose = [d for d in dirs if norm_show(d) and norm_show(d) == norm_show(show)]
        if exact or loose:
            show = (exact or loose)[0]
    except OSError:
        pass
    return show, int(m.group(1)), int(m.group(2))


def auto_series_loop():
    """Revisa la carpeta de películas y manda los capítulos a su serie."""
    log(f"Acomodo automático de series activo (cada {AUTO_EVERY}s)")
    while True:
        try:
            now = time.time()
            groups = {}
            for root, _dirs, files in os.walk(MOVIES_DIR):
                for f in files:
                    path = os.path.join(root, f)
                    if os.path.splitext(f)[1].lower() not in VIDEO_EXT:
                        continue
                    try:
                        if now - os.path.getmtime(path) < AUTO_MIN_AGE:
                            continue  # todavía se está descargando
                    except OSError:
                        continue
                    if not EP_RE.search(f):
                        continue  # en automático solo nombres claros tipo S02E03
                    g = guess_episode(path)
                    if g:
                        groups.setdefault(g[0], []).append({"path": path, "season": g[1], "episode": g[2]})
            for show, items in groups.items():
                moved, errors, updates = move_to_series(show, items)
                for e in errors:
                    log("no se pudo acomodar:", e)
                if updates and JELLYFIN_API_KEY:
                    try:
                        jf("POST", "/Library/Media/Updated", JELLYFIN_API_KEY, {"Updates": updates})
                    except Exception as e:
                        log("aviso a Jellyfin falló:", e)
        except Exception as e:
            log("error en acomodo automático:", e)
        time.sleep(AUTO_EVERY)


# ---------------------------------------------------------------------
# DETECTOR DE INTROS
# Compara la huella de audio (chromaprint) del inicio de los capítulos de
# una misma temporada: el tramo que suena igual en dos capítulos es la intro.
# Cada temporada se analiza una sola vez (y otra vez solo si llegan capítulos
# nuevos), con prioridad baja para no estorbar a Jellyfin.
# ---------------------------------------------------------------------
FP_STEP = 0.1238          # segundos que representa cada punto de la huella
INTRO_MIN, INTRO_MAX = 15, 150   # una intro dura entre 15 s y 2.5 min
MAX_BITS = 6              # bits distintos permitidos para "suena igual"
MAX_GAP = int(3.5 / FP_STEP)


def fingerprint(path):
    """Huella cruda de los primeros INTRO_SCAN segundos (lista de enteros)."""
    cmd = ["nice", "-n", "19", "fpcalc", "-raw", "-json", "-length", str(INTRO_SCAN), path]
    if not shutil.which("nice"):
        cmd = cmd[3:]
    try:
        out = subprocess.run(cmd, capture_output=True, timeout=300, check=True).stdout
        return json.loads(out).get("fingerprint") or []
    except Exception as e:
        log("no se pudo analizar el audio de", os.path.basename(path), "-", str(e)[:120])
        return []


def media_duration(path):
    try:
        out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                              "-of", "default=nw=1:nk=1", path], capture_output=True, timeout=60, check=True).stdout
        return float(out.strip() or 0)
    except Exception:
        return 0.0


def tail_fingerprint(path):
    """Huella de los últimos CREDITS_SCAN segundos -> (huella, segundo donde empieza)."""
    dur = media_duration(path)
    if dur < CREDITS_SCAN + 60:
        return [], 0.0
    start = dur - CREDITS_SCAN
    tmp = f"/tmp/rm-tail-{os.getpid()}.wav"
    nice = ["nice", "-n", "19"] if shutil.which("nice") else []
    try:
        subprocess.run(nice + ["ffmpeg", "-v", "error", "-y", "-ss", f"{start:.2f}", "-i", path, "-t", str(CREDITS_SCAN),
                               "-vn", "-ac", "1", "-ar", "11025", tmp], capture_output=True, timeout=300, check=True)
        out = subprocess.run(nice + ["fpcalc", "-raw", "-json", "-length", str(CREDITS_SCAN), tmp],
                             capture_output=True, timeout=300, check=True).stdout
        return json.loads(out).get("fingerprint") or [], start
    except Exception as e:
        log("no se pudo analizar el final de", os.path.basename(path), "-", str(e)[:120])
        return [], 0.0
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


def _runs(idx):
    """Agrupa índices consecutivos (tolerando huecos cortos) en tramos."""
    runs, start, prev = [], None, None
    for i in idx:
        if start is None:
            start = prev = i
        elif i - prev <= MAX_GAP:
            prev = i
        else:
            runs.append((start, prev))
            start = prev = i
    if start is not None:
        runs.append((start, prev))
    return runs


def common_segment(a, b, min_len=INTRO_MIN, max_len=INTRO_MAX):
    """Tramo más largo que suena igual en a y b -> ((ini_a, fin_a), (ini_b, fin_b)) en segundos."""
    if not a or not b:
        return None
    where = {}
    for j, v in enumerate(b):
        where.setdefault(v, []).append(j)
    votes = {}
    for i, v in enumerate(a):
        for j in where.get(v, ())[:8]:
            votes[j - i] = votes.get(j - i, 0) + 1
    best = None
    for shift, _ in sorted(votes.items(), key=lambda kv: -kv[1])[:25]:
        lo, hi = max(0, -shift), min(len(a), len(b) - shift)
        same = [i for i in range(lo, hi) if bin(a[i] ^ b[i + shift]).count("1") <= MAX_BITS]
        for s, e in _runs(same):
            dur = (e - s) * FP_STEP
            if min_len <= dur <= max_len and (best is None or dur > best[0]):
                best = (dur, s, e, shift)
    if not best:
        return None
    _, s, e, shift = best
    return ((round(s * FP_STEP, 1), round(e * FP_STEP, 1)),
            (round((s + shift) * FP_STEP, 1), round((e + shift) * FP_STEP, 1)))


def detect_season(files):
    """{ruta: {"start", "end"}} para los capítulos de una temporada."""
    fps, found = {}, {}

    def fp(f):
        if f not in fps:
            fps[f] = fingerprint(f)
        return fps[f]

    for i, f in enumerate(files):
        if f in found:
            continue
        # compara con los capítulos vecinos (hasta 3) hasta encontrar la intro
        others = [files[k] for k in (i + 1, i - 1, i + 2, i - 2, i + 3) if 0 <= k < len(files)]
        for o in others:
            seg = common_segment(fp(f), fp(o))
            if seg:
                found[f] = {"start": seg[0][0], "end": seg[0][1]}
                found.setdefault(o, {"start": seg[1][0], "end": seg[1][1]})
                break
    return found


def detect_credits(files):
    """{ruta: segundo donde empiezan los créditos} comparando el final de capítulos vecinos."""
    fps, found = {}, {}

    def fp(f):
        if f not in fps:
            fps[f] = tail_fingerprint(f)
        return fps[f]

    for i, f in enumerate(files):
        if f in found:
            continue
        others = [files[k] for k in (i + 1, i - 1, i + 2, i - 2) if 0 <= k < len(files)]
        for o in others:
            (a, off_a), (b, off_b) = fp(f), fp(o)
            seg = common_segment(a, b, 15, CREDITS_SCAN)
            if seg:
                found[f] = round(off_a + seg[0][0], 1)
                found.setdefault(o, round(off_b + seg[1][0], 1))
                break
    return found


def auto_intros_loop():
    if not shutil.which("fpcalc"):
        log("detector de intros apagado: falta fpcalc (chromaprint)")
        return
    credits_ok = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))
    log("Detector de intros activo" + (" (y de créditos)" if credits_ok else " (créditos apagados: falta ffmpeg)"))
    time.sleep(90)
    path = os.path.join(APP_DIR, AUTO_INTROS_FILE)
    while True:
        try:
            data = read_json(path, {"seasons": {}, "episodes": {}})
            changed = False
            for show in sorted(os.listdir(SERIES_DIR)):
                show_dir = os.path.join(SERIES_DIR, show)
                if not os.path.isdir(show_dir):
                    continue
                for season in sorted(os.listdir(show_dir)):
                    sdir = os.path.join(show_dir, season)
                    if not os.path.isdir(sdir):
                        continue
                    now = time.time()
                    files = sorted(
                        os.path.join(sdir, f) for f in os.listdir(sdir)
                        if os.path.splitext(f)[1].lower() in VIDEO_EXT
                        and now - os.path.getmtime(os.path.join(sdir, f)) > AUTO_MIN_AGE)
                    if len(files) < 2:
                        continue
                    sig = "|".join(os.path.basename(f) for f in files)
                    data.setdefault("credits", {})
                    data.setdefault("credit_seasons", {})
                    do_intro = data["seasons"].get(sdir) != sig
                    do_credits = credits_ok and data["credit_seasons"].get(sdir) != sig
                    if not do_intro and not do_credits:
                        continue  # ya analizada y sin capítulos nuevos
                    if do_intro:
                        t0 = time.time()
                        found = detect_season(files)
                        data["episodes"].update(found)
                        data["seasons"][sdir] = sig
                        log(f"intros {show} / {season}: {len(found)} de {len(files)} capítulos "
                            f"({int(time.time() - t0)} s)")
                    if do_credits:
                        t0 = time.time()
                        found = detect_credits(files)
                        data["credits"].update(found)
                        data["credit_seasons"][sdir] = sig
                        log(f"créditos {show} / {season}: {len(found)} de {len(files)} capítulos "
                            f"({int(time.time() - t0)} s)")
                    changed = True
                    tmp = path + ".tmp"
                    with open(tmp, "w", encoding="utf-8") as fh:
                        json.dump(data, fh)
                    os.replace(tmp, path)
        except Exception as e:
            log("error en detector de intros:", e)
        time.sleep(600)


class Handler(BaseHTTPRequestHandler):
    server_version = "RMFotos/1.0"

    def log_message(self, *a):
        pass

    def _json(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _token(self):
        return self.headers.get("X-Emby-Token", "")

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if path == "/health":
            return self._json(200, {"ok": True})
        if path == "/can-upload":
            return self._json(200, {"owner": is_owner(self._token())})
        if path in ("/app/version", "/app/apk", "/intro"):
            if not jf_user(self._token()):
                return self._json(401, {"error": "inicia sesión"})
            if path == "/app/version":
                return self._app_version()
            if path == "/app/apk":
                return self._app_apk()
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            series = (q.get("series") or [""])[0]
            ep = (q.get("path") or [""])[0]
            data = read_json(os.path.join(APP_DIR, AUTO_INTROS_FILE), {})
            auto = data.get("episodes", {}).get(ep) or {}
            return self._json(200, {"seconds": read_json(os.path.join(APP_DIR, "intros.json"), {}).get(series),
                                    "start": auto.get("start"), "end": auto.get("end"),
                                    "credits": data.get("credits", {}).get(ep)})
        self._json(404, {"error": "no existe"})

    def _app_version(self):
        info = read_json(os.path.join(APP_DIR, "version.json"), None)
        apk = os.path.join(APP_DIR, "RM-Movies.apk")
        if not info or not os.path.isfile(apk):
            return self._json(200, {"version": None, "build": 0})
        info["size"] = os.path.getsize(apk)
        return self._json(200, info)

    def _app_apk(self):
        apk = os.path.join(APP_DIR, "RM-Movies.apk")
        if not os.path.isfile(apk):
            return self._json(404, {"error": "no hay APK"})
        size = os.path.getsize(apk)
        self.send_response(200)
        self.send_header("Content-Type", "application/vnd.android.package-archive")
        self.send_header("Content-Length", str(size))
        self.end_headers()
        with open(apk, "rb") as f:
            while True:
                chunk = f.read(1024 * 1024)
                if not chunk:
                    break
                self.wfile.write(chunk)

    def _set_intro(self):
        if not jf_user(self._token()):
            return self._json(401, {"error": "inicia sesión"})
        try:
            length = int(self.headers.get("Content-Length", "0"))
            data = json.loads(self.rfile.read(min(length, 4096)) or b"{}")
            series = str(data.get("series", ""))
            seconds = int(data.get("seconds", 0))
        except (ValueError, TypeError):
            return self._json(400, {"error": "datos inválidos"})
        if not re.fullmatch(r"[0-9a-f]{32}", series) or not 0 <= seconds <= 600:
            return self._json(400, {"error": "datos inválidos"})
        path = os.path.join(APP_DIR, "intros.json")
        with _intro_lock:
            intros = read_json(path, {})
            if seconds:
                intros[series] = seconds
            else:
                intros.pop(series, None)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(intros, f)
            os.replace(tmp, path)
        return self._json(200, {"ok": True})

    def do_POST(self):
        u = urllib.parse.urlparse(self.path)
        if u.path == "/to-series":
            return self._to_series()
        if u.path == "/intro":
            return self._set_intro()
        if u.path != "/upload":
            return self._json(404, {"error": "no existe"})
        token = self._token()
        if not is_owner(token):
            return self._json(403, {"error": "solo el dueño puede subir fotos"})
        q = urllib.parse.parse_qs(u.query)
        name = safe_name((q.get("name") or [""])[0])
        if os.path.splitext(name)[1].lower() not in ALLOWED_EXT:
            return self._json(400, {"error": "tipo de archivo no permitido"})
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length <= 0 or length > MAX_BYTES:
            return self._json(413, {"error": "archivo vacío o demasiado grande"})

        # carpeta por año-mes de la foto (o de hoy)
        try:
            when = datetime.fromtimestamp(int((q.get("date") or ["0"])[0]) / 1000)
        except (ValueError, OSError):
            when = datetime.now()
        if when.year < 1990:
            when = datetime.now()
        folder = os.path.join(PHOTOS_DIR, SUBFOLDER, when.strftime("%Y-%m"))
        os.makedirs(folder, exist_ok=True)
        dest = unique_path(folder, name)
        tmp = dest + ".part"
        try:
            left = length
            with open(tmp, "wb") as f:
                while left > 0:
                    chunk = self.rfile.read(min(1024 * 1024, left))
                    if not chunk:
                        raise IOError("conexión cortada")
                    f.write(chunk)
                    left -= len(chunk)
            os.replace(tmp, dest)
            ts = when.timestamp()
            os.utime(dest, (ts, ts))
        except Exception as e:
            try:
                os.remove(tmp)
            except OSError:
                pass
            log("error al guardar:", e)
            return self._json(500, {"error": "no se pudo guardar"})

        # avisar a Jellyfin (con la ruta como la ve Jellyfin)
        rel = os.path.relpath(dest, PHOTOS_DIR)
        jf_path = f"{JELLYFIN_PHOTOS_DIR}/{rel}".replace(os.sep, "/")
        try:
            jf("POST", "/Library/Media/Updated", token,
               {"Updates": [{"Path": jf_path, "UpdateType": "Created"}]})
        except Exception as e:
            log("aviso a Jellyfin falló (se verá en el próximo escaneo):", e)
        log("subida:", rel, f"{length // 1024} KB")
        self._json(200, {"ok": True, "path": rel})


    def _to_series(self):
        token = self._token()
        if not is_owner(token):
            return self._json(403, {"error": "solo el dueño puede organizar"})
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0 or length > 1024 * 1024:
                raise ValueError
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            moved, errors, updates = move_to_series(body.get("show"), body.get("items") or [])
        except ValueError as e:
            return self._json(400, {"error": str(e) or "datos inválidos"})
        if updates:
            try:
                jf("POST", "/Library/Media/Updated", token, {"Updates": updates})
            except Exception as e:
                log("aviso a Jellyfin falló (se verá en el próximo escaneo):", e)
        self._json(200, {"ok": not errors, "moved": moved, "errors": errors})


def main():
    if not os.path.isdir(PHOTOS_DIR):
        log("No existe PHOTOS_DIR:", PHOTOS_DIR)
        sys.exit(1)
    log(f"Subida de fotos lista en el puerto {PORT} -> {PHOTOS_DIR}/{SUBFOLDER}"
        + (f" (dueño: {OWNER_USER})" if OWNER_USER else " (cualquier admin)"))
    if AUTO_SERIES and os.path.isdir(MOVIES_DIR) and os.path.isdir(SERIES_DIR):
        threading.Thread(target=auto_series_loop, daemon=True).start()
    if AUTO_INTROS and os.path.isdir(SERIES_DIR):
        threading.Thread(target=auto_intros_loop, daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""
Bot de Telegram para el servidor casero.
Mándale un link de YouTube / SoundCloud o simplemente un título:
  - Música  -> mismas opciones que el alias bajar-rolas (termina en Navidrome)
  - Video   -> usa `yt-dlp` y lo guarda en Jellyfin (/srv/datos/media/youtube)

Sin dependencias externas: solo Python 3 de la librería estándar.
Configuración por variables de entorno (ver .env).
"""
import html
import json
import logging
import os
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections import deque

# ---------------------------------------------------------------- config
TOKEN = os.environ["BOT_TOKEN"]
ALLOWED = {int(x) for x in os.environ.get("ALLOWED_IDS", "").replace(" ", "").split(",") if x}
YTDLP = os.environ.get("YTDLP") or shutil.which("yt-dlp") or "/usr/local/bin/yt-dlp"
JS_RUNTIME = ["--js-runtimes", os.environ.get("JS_RUNTIME", "node")]
MUSIC_DIR = os.environ.get("MUSIC_DIR", "/srv/datos/musica")
# Música de Usuario2 (/usuario2): vacío = no configurado
USUARIO2_DIR = os.environ.get("USUARIO2_DIR", "").strip()
DESTINOS = {"usuario2": ("Usuario2", "USUARIO2_DIR")}  # dest -> (nombre visible, variable)


def music_args(base):
    """Las mismas opciones que tu alias bajar-rolas, guardando en `base`."""
    return [
        "-x", "--audio-format", "mp3", "--audio-quality", "0",
        "--embed-thumbnail", "--add-metadata", "--windows-filenames",
        "-o", f"{base}/%(artist,uploader)s/%(album,playlist_title|Sencillos)s/%(title)s.%(ext)s",
    ]


MUSIC_ARGS = music_args(MUSIC_DIR)


def music_dir_for(dest):
    """Carpeta de música según el destino. None/"" = la tuya (MUSIC_DIR).
    Lanza ValueError si el destino no existe o no está configurado."""
    if not dest:
        return MUSIC_DIR
    if dest == "usuario2":
        if not USUARIO2_DIR:
            raise ValueError("La música de Usuario2 no está configurada (falta USUARIO2_DIR en .env).")
        if not os.path.isdir(USUARIO2_DIR):
            raise ValueError(f"No existe la carpeta de Usuario2: {USUARIO2_DIR}")
        return USUARIO2_DIR
    raise ValueError(f"Destino desconocido: {dest}")


def dest_label(dest):
    return f" → {DESTINOS[dest][0]}" if dest in DESTINOS else ""
VIDEO_DIR = os.environ.get("VIDEO_DIR", "/srv/datos/media/youtube")
JELLYFIN_URL = os.environ.get("JELLYFIN_URL", "http://127.0.0.1:8096").rstrip("/")
JELLYFIN_KEY = os.environ.get("JELLYFIN_API_KEY", "")
MAX_RESULTS = int(os.environ.get("MAX_RESULTS", "5"))
# MODO=musica -> todo se baja como música salvo que uses /video. MODO=preguntar -> botones.
MODO = os.environ.get("MODO", "musica").strip().lower()
DEFAULT_KIND = "audio" if MODO.startswith("mus") else None
JOB_TIMEOUT = int(os.environ.get("JOB_TIMEOUT", str(3 * 3600)))  # segundos

# H.264 + AAC hasta 1080p (el Roku no reproduce HEVC/VP9 y el Pentium no transcodifica)
VIDEO_FORMAT = os.environ.get(
    "VIDEO_FORMAT",
    "bv*[vcodec^=avc1][height<=1080]+ba[ext=m4a]/b[ext=mp4][vcodec^=avc1]/bv*[height<=1080]+ba/b",
)

API = f"https://api.telegram.org/bot{TOKEN}/"

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("bot-youtube")


# ---------------------------------------------------------------- Telegram
def tg(method, **params):
    data = json.dumps(params).encode()
    req = urllib.request.Request(API + method, data=data, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=70) as r:
            return json.load(r).get("result")
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")
        if "message is not modified" not in body:
            log.warning("Telegram %s: %s", method, body[:300])
    except Exception as e:  # red caída, timeout, etc.
        log.warning("Telegram %s: %s", method, e)
    return None


def send(chat_id, text, buttons=None):
    p = {"chat_id": chat_id, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True}
    if buttons:
        p["reply_markup"] = {"inline_keyboard": buttons}
    return tg("sendMessage", **p)


def edit(chat_id, msg_id, text, buttons=None):
    p = {"chat_id": chat_id, "message_id": msg_id, "text": text,
         "parse_mode": "HTML", "disable_web_page_preview": True}
    p["reply_markup"] = {"inline_keyboard": buttons or []}
    return tg("editMessageText", **p)


def esc(s):
    return html.escape(str(s), quote=False)


# ---------------------------------------------------------------- links
def host_of(url):
    return urllib.parse.urlparse(url).netloc.lower().split(":")[0]


def source_of(url):
    h = host_of(url)
    if h.endswith("soundcloud.com"):
        return "soundcloud"
    if h.endswith("youtube.com") or h == "youtu.be":
        return "youtube"
    return None


def clean_url(url):
    """Quita basura (si=, list= de mixes, index=...) para bajar solo lo que se pidió."""
    p = urllib.parse.urlparse(url)
    h = host_of(url)
    q = urllib.parse.parse_qs(p.query)
    if h == "youtu.be":
        return f"https://www.youtube.com/watch?v={p.path.strip('/')}"
    if h.endswith("youtube.com"):
        if p.path == "/watch" and "v" in q:
            return f"https://www.youtube.com/watch?v={q['v'][0]}"
        if p.path == "/playlist" and "list" in q:
            return f"https://www.youtube.com/playlist?list={q['list'][0]}"
    if h.endswith("soundcloud.com"):
        return urllib.parse.urlunparse(p._replace(query="", fragment=""))
    return url


def is_playlist(url):
    return "/playlist" in url or "/sets/" in url


def first_url(text):
    for word in text.split():
        if word.startswith(("http://", "https://")):
            return word
    return None


# ---------------------------------------------------------------- búsqueda
def search(query):
    out = subprocess.run(
        [YTDLP, *JS_RUNTIME, f"ytsearch{MAX_RESULTS}:{query}", "--flat-playlist", "-J", "--no-warnings"],
        capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL,
    )
    if out.returncode != 0:
        raise RuntimeError(out.stderr.strip().splitlines()[-1] if out.stderr.strip() else "yt-dlp falló")
    data = json.loads(out.stdout)
    res = []
    for e in data.get("entries") or []:
        vid = e.get("id")
        if not vid:
            continue
        res.append({
            "url": f"https://www.youtube.com/watch?v={vid}",
            "title": e.get("title") or vid,
            "channel": e.get("channel") or e.get("uploader") or "",
            "dur": e.get("duration"),
        })
    return res


def fmt_dur(s):
    if not s:
        return "?"
    s = int(s)
    h, m, sec = s // 3600, s % 3600 // 60, s % 60
    return f"{h}:{m:02d}:{sec:02d}" if h else f"{m}:{sec:02d}"


# ---------------------------------------------------------------- estado
pending = {}            # clave corta -> {"url", "title", "results", "t"}
pending_lock = threading.Lock()


def remember(**item):
    key = uuid.uuid4().hex[:10]
    item["t"] = time.time()
    with pending_lock:
        # limpia lo viejo (más de 1 día)
        for k in [k for k, v in pending.items() if time.time() - v["t"] > 86400]:
            del pending[k]
        pending[key] = item
    return key


def recall(key):
    with pending_lock:
        return pending.get(key)


# ---------------------------------------------------------------- cola
waiting = deque()
current = None
cond = threading.Condition()


def enqueue(job):
    with cond:
        waiting.append(job)
        pos = len(waiting) + (1 if current else 0)
        cond.notify()
    return pos


def worker():
    global current
    while True:
        with cond:
            while not waiting:
                cond.wait()
            job = waiting.popleft()
            current = job
        try:
            if job["kind"] == "audio":
                run_music(job)
            else:
                run_video(job)
        except Exception as e:
            log.exception("Trabajo falló")
            job_edit(job, f"❌ Error inesperado:\n<code>{esc(e)}</code>", force=True)
        finally:
            with cond:
                current = None


def job_edit(job, text, force=False):
    now = time.time()
    if force or now - job.get("last_edit", 0) > 6:
        job["last_edit"] = now
        edit(job["chat_id"], job["msg_id"], text)


def run_proc(cmd, on_line):
    """Corre un proceso, pasa cada línea a on_line y regresa (código, últimas líneas)."""
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         stdin=subprocess.DEVNULL, text=True, errors="replace", bufsize=1)
    killer = threading.Timer(JOB_TIMEOUT, p.kill)
    killer.start()
    tail = deque(maxlen=12)
    try:
        for line in p.stdout:
            line = line.strip()
            if not line:
                continue
            tail.append(line)
            on_line(line)
        rc = p.wait()
    finally:
        killer.cancel()
    return rc, list(tail)


def progress_args():
    return ["--newline", "--no-colors", "--progress", "--no-simulate", "--ignore-errors",
            "--progress-template",
            "download:PROG %(progress._percent_str)s · %(progress._speed_str)s · faltan %(progress._eta_str)s",
            "--print", "before_dl:TITULO %(title)s",
            "--print", "after_move:LISTO %(filepath)s"]


def run_music(job):
    url = job["url"]
    pl = is_playlist(url)
    dest = job.get("dest")
    try:
        base = music_dir_for(dest)
    except ValueError as e:
        job_edit(job, f"❌ {esc(e)}", force=True)
        return
    lbl = dest_label(dest)
    cmd = [YTDLP, *JS_RUNTIME, url, "--yes-playlist" if pl else "--no-playlist", *music_args(base), *progress_args()]
    state = {"title": job["title"], "done": [], "prog": ""}
    job_edit(job, f"🎵 Bajando música{lbl}…\n{esc(job['title'])}", force=True)

    def on_line(line):
        if line.startswith("TITULO "):
            state["title"] = line[7:]
        elif line.startswith("LISTO "):
            state["done"].append(line[6:])
        elif line.startswith("PROG "):
            state["prog"] = line[5:]
        else:
            return
        extra = f"\n({len(state['done'])} listas)" if pl else ""
        job_edit(job, f"🎵 Bajando música{lbl}…\n{esc(state['title'])}\n\n{esc(state['prog'])}{extra}")

    rc, tail = run_proc(cmd, on_line)
    done = state["done"]
    if done:
        names = "\n".join("• " + esc(os.path.splitext(os.path.basename(f))[0]) for f in done[:15])
        more = f"\n… y {len(done) - 15} más" if len(done) > 15 else ""
        aviso = "\n⚠️ Algunas fallaron (revisa los logs)." if rc != 0 else ""
        donde = f"la biblioteca «{DESTINOS[dest][0]}» de Navidrome" if dest in DESTINOS else "Navidrome"
        job_edit(job, f"✅ Música lista{lbl} ({len(done)})\n{names}{more}{aviso}\n\n"
                      f"Aparece en {donde} en cuanto escanee.", force=True)
    else:
        errs = [l for l in tail if "ERROR" in l] or tail[-6:]
        job_edit(job, f"❌ No se pudo bajar la música\n{esc(job['title'])}\n\n"
                      f"<pre>{esc(chr(10).join(errs)[-1500:])}</pre>", force=True)


def run_video(job):
    title = esc(job["title"])
    url = job["url"]
    os.makedirs(VIDEO_DIR, exist_ok=True)
    if is_playlist(url):
        out_tpl = f"{VIDEO_DIR}/%(playlist_title)s/%(playlist_index)03d - %(title)s [%(id)s].%(ext)s"
        pl_flag = "--yes-playlist"
    else:
        out_tpl = f"{VIDEO_DIR}/%(uploader)s/%(title)s [%(id)s].%(ext)s"
        pl_flag = "--no-playlist"

    cmd = [
        YTDLP, *JS_RUNTIME, url, pl_flag,
        "-f", VIDEO_FORMAT, "--merge-output-format", "mp4",
        "-o", out_tpl,
        "--embed-metadata", "--no-mtime", "--windows-filenames",
        *progress_args(),
    ]
    state = {"title": job["title"], "done": [], "prog": ""}
    job_edit(job, f"🎬 Bajando video…\n{title}", force=True)

    def on_line(line):
        if line.startswith("TITULO "):
            state["title"] = line[7:]
        elif line.startswith("LISTO "):
            state["done"].append(line[6:])
        elif line.startswith("PROG "):
            state["prog"] = line[5:]
        else:
            return
        extra = f"\n({len(state['done'])} listos)" if is_playlist(url) else ""
        job_edit(job, f"🎬 Bajando video…\n{esc(state['title'])}\n\n{esc(state['prog'])}{extra}")

    rc, tail = run_proc(cmd, on_line)
    done = state["done"]
    if done:
        names = "\n".join("• " + esc(os.path.basename(f)) for f in done[:15])
        more = f"\n… y {len(done) - 15} más" if len(done) > 15 else ""
        aviso = "\n⚠️ Algunos fallaron (revisa los logs)." if rc != 0 else ""
        jf = refresh_jellyfin()
        job_edit(job, f"✅ Video guardado en Jellyfin\n{names}{more}\n📂 {esc(VIDEO_DIR)}{aviso}\n{jf}", force=True)
    else:
        errs = [l for l in tail if "ERROR" in l] or tail[-6:]
        job_edit(job, f"❌ No se pudo bajar el video\n{title}\n\n"
                      f"<pre>{esc(chr(10).join(errs)[-1500:])}</pre>", force=True)


def refresh_jellyfin():
    if not JELLYFIN_KEY:
        return "ℹ️ Sin API key de Jellyfin: se verá en el próximo escaneo."
    req = urllib.request.Request(f"{JELLYFIN_URL}/Library/Refresh", data=b"", method="POST",
                                 headers={"X-Emby-Token": JELLYFIN_KEY})
    try:
        urllib.request.urlopen(req, timeout=15)
        return "🔄 Jellyfin escaneando biblioteca…"
    except Exception as e:
        log.warning("Jellyfin: %s", e)
        return "⚠️ No se pudo avisar a Jellyfin (se verá en el próximo escaneo)."


# ---------------------------------------------------------------- handlers
AYUDA_MUSICA = (
    "Mándame un link de YouTube/SoundCloud o un título (ej. <i>daft punk one more time</i>) "
    "y lo bajo como 🎵 música a Navidrome.\n\n"
    "Para un video en Jellyfin: <code>/video link o título</code>\n"
    "Para la música de Usuario2: <code>/usuario2 link o título</code>\n"
    "/cola → qué se está bajando\n\n"
    "Para una playlist completa manda el link de la playlist (youtube.com/playlist?list=…); "
    "un link de un video que viene de una playlist solo baja ese video."
)

AYUDA = (
    "Mándame:\n"
    "• Un link de YouTube → te pregunto si lo quieres como 🎵 música o 🎬 video\n"
    "• Un link de SoundCloud → se va directo a la música\n"
    "• Un título (ej. <i>daft punk one more time</i>) → busco en YouTube y eliges\n\n"
    "Atajos: <code>/musica link o título</code> · <code>/video link o título</code>\n"
    "Música de Usuario2: <code>/usuario2 link o título</code>\n"
    "/cola → qué se está bajando\n\n"
    "Para una playlist completa manda el link de la playlist (youtube.com/playlist?list=…); "
    "un link de un video que viene de una playlist solo baja ese video."
)


def format_buttons(key):
    return [[{"text": "🎵 Música", "callback_data": f"a:{key}"},
             {"text": "🎬 Video", "callback_data": f"v:{key}"}],
            [{"text": "✖ Cancelar", "callback_data": f"x:{key}"}]]


def start_job(kind, chat_id, msg_id, url, title, dest=None):
    job = {"kind": kind, "chat_id": chat_id, "msg_id": msg_id, "url": url, "title": title, "dest": dest}
    pos = enqueue(job)
    if pos > 1:
        job_edit(job, f"⏳ En cola (#{pos}){dest_label(dest)}\n{esc(title)}", force=True)


def handle_text(chat_id, text):
    text = text.strip()
    forced = None
    dest = None
    low = text.lower()
    for cmd, kind, d in (("/musica", "audio", None), ("/música", "audio", None), ("/video", "video", None),
                         ("/usuario2", "audio", "usuario2")):
        if low.split("@")[0].startswith(cmd):
            forced, dest = kind, d
            text = text[len(cmd):].split(" ", 1)[-1].strip() if " " in text else ""
            break
    if dest:
        try:
            music_dir_for(dest)
        except ValueError as e:
            send(chat_id, f"❌ {esc(e)}")
            return

    if low.startswith(("/start", "/ayuda", "/help")):
        send(chat_id, AYUDA_MUSICA if DEFAULT_KIND else AYUDA)
        return
    if low.startswith("/cola"):
        with cond:
            lines = ([f"▶️ {esc(current['title'])}{dest_label(current.get('dest'))}"] if current else []) + \
                    [f"{i}. {esc(j['title'])}{dest_label(j.get('dest'))}" for i, j in enumerate(waiting, 2 if current else 1)]
        send(chat_id, "\n".join(lines) if lines else "La cola está vacía 😴")
        return
    if low.startswith("/id"):
        send(chat_id, f"Tu ID: <code>{chat_id}</code>")
        return
    if forced and not text:
        send(chat_id, "Ponle un link o un título después del comando.")
        return
    if text.startswith("/"):
        send(chat_id, "No conozco ese comando. /ayuda")
        return
    forced = forced or DEFAULT_KIND

    url = first_url(text)
    if url:
        src = source_of(url)
        if not src:
            send(chat_id, "Solo acepto links de YouTube o SoundCloud.")
            return
        url = clean_url(url)
        if src == "soundcloud" or forced == "audio":
            if src == "soundcloud" and forced == "video":
                send(chat_id, "SoundCloud solo tiene audio; lo bajo como música.")
            m = send(chat_id, f"⏳ Preparando…{dest_label(dest)}\n{esc(url)}")
            if m:
                start_job("audio", chat_id, m["message_id"], url, url, dest)
        elif forced == "video":
            m = send(chat_id, f"⏳ Preparando…\n{esc(url)}")
            if m:
                start_job("video", chat_id, m["message_id"], url, url)
        else:
            key = remember(url=url, title=url)
            kind = "playlist" if is_playlist(url) else "link"
            send(chat_id, f"¿Cómo quieres este {kind}?\n{esc(url)}", format_buttons(key))
        return

    # Es un título: buscar en YouTube
    m = send(chat_id, f"🔍 Buscando «{esc(text)}»…{dest_label(dest)}")
    if not m:
        return
    try:
        results = search(text)
    except Exception as e:
        edit(chat_id, m["message_id"], f"❌ La búsqueda falló:\n<code>{esc(e)}</code>")
        return
    if not results:
        edit(chat_id, m["message_id"], f"No encontré nada para «{esc(text)}».")
        return

    key = remember(results=results, forced=forced, dest=dest, url=None, title=text)
    lines = [f"🔍 Resultados para «{esc(text)}»{dest_label(dest)}:\n"]
    buttons = []
    for i, r in enumerate(results):
        canal = f" — {esc(r['channel'])}" if r["channel"] else ""
        lines.append(f"<b>{i + 1}.</b> {esc(r['title'])}{canal} ({fmt_dur(r['dur'])})")
        label = f"{i + 1}. {r['title']}"
        buttons.append([{"text": label[:60], "callback_data": f"s:{key}:{i}"}])
    buttons.append([{"text": "✖ Cancelar", "callback_data": f"x:{key}"}])
    edit(chat_id, m["message_id"], "\n".join(lines), buttons)


def handle_callback(cb):
    chat_id = cb["message"]["chat"]["id"]
    msg_id = cb["message"]["message_id"]
    tg("answerCallbackQuery", callback_query_id=cb["id"])
    parts = cb.get("data", "").split(":")
    action, key = parts[0], parts[1] if len(parts) > 1 else ""
    item = recall(key)
    if not item:
        edit(chat_id, msg_id, "Esto ya expiró; mándamelo otra vez.")
        return

    if action == "x":
        edit(chat_id, msg_id, "Cancelado.")
        return

    if action == "s":
        r = item["results"][int(parts[2])]
        if item.get("forced"):
            start_job(item["forced"], chat_id, msg_id, r["url"], r["title"], item.get("dest"))
            return
        new_key = remember(url=r["url"], title=r["title"])
        edit(chat_id, msg_id, f"<b>{esc(r['title'])}</b>\n{esc(r['channel'])} · {fmt_dur(r['dur'])}\n\n"
                              "¿Cómo lo quieres?", format_buttons(new_key))
        return

    if action in ("a", "v"):
        start_job("audio" if action == "a" else "video", chat_id, msg_id, item["url"], item["title"])


def handle_update(u):
    if "callback_query" in u:
        cb = u["callback_query"]
        if cb["from"]["id"] in ALLOWED:
            handle_callback(cb)
        return
    msg = u.get("message")
    if not msg or "text" not in msg:
        return
    chat_id = msg["chat"]["id"]
    if msg["from"]["id"] not in ALLOWED:
        send(chat_id, f"No estás autorizado. Tu ID es <code>{msg['from']['id']}</code>")
        log.info("Mensaje de usuario no autorizado %s", msg["from"]["id"])
        return
    handle_text(chat_id, msg["text"])


def main():
    if not ALLOWED:
        log.warning("ALLOWED_IDS está vacío: nadie puede usar el bot. Mándale un mensaje para ver tu ID.")
    threading.Thread(target=worker, daemon=True).start()
    tg("setMyCommands", commands=[
        {"command": "musica", "description": "Bajar como música (link o título)"},
        {"command": "video", "description": "Bajar como video para Jellyfin"},
        {"command": "usuario2", "description": "Bajar música a la biblioteca de Usuario2"},
        {"command": "cola", "description": "Ver qué se está bajando"},
        {"command": "ayuda", "description": "Cómo se usa"},
    ])
    log.info("Bot listo. yt-dlp=%s musica=%s usuario2=%s videos=%s", YTDLP, MUSIC_DIR, USUARIO2_DIR or "(no configurado)", VIDEO_DIR)
    offset = None
    while True:
        params = {"timeout": 50, "allowed_updates": ["message", "callback_query"]}
        if offset:
            params["offset"] = offset
        updates = tg("getUpdates", **params)
        if updates is None:
            time.sleep(5)
            continue
        for u in updates:
            offset = u["update_id"] + 1
            try:
                handle_update(u)
            except Exception:
                log.exception("Error manejando update")


if __name__ == "__main__":
    main()

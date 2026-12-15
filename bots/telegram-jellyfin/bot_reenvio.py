import os
import re
import time
import glob
import shutil
import asyncio
import requests
import subprocess
import urllib.parse
import urllib.request
import json
import unicodedata
from pyrogram import Client, filters

# --- CONFIGURACIÓN ---
API_ID = 0  # <SECRETO>
API_HASH = "<SECRETO>"
BOT_TOKEN = "<SECRETO>"
USUARIO_AUTORIZADO = 0  # <SECRETO>

# --- CONFIGURACIÓN JELLYFIN ---
JELLYFIN_URL = "http://127.0.0.1:8096"
JELLYFIN_API_KEY = "<SECRETO>"

RUTA_PELICULAS = "/srv/datos/media/peliculas"
RUTA_SERIES = "/srv/datos/media/series"
SUBLIMINAL_BIN = "/home/<USUARIO>/bot_jellyfin/venv/bin/subliminal"

bot = Client("bot_jellyfin", api_id=API_ID, api_hash=API_HASH, bot_token=BOT_TOKEN, ipv6=False)
user = Client("mi_cuenta_telegram", api_id=API_ID, api_hash=API_HASH, ipv6=False)

carpeta_serie_activa = {}  # se llena desde serie_activa.json más abajo
PATRON_TME = re.compile(r"https?://t\.me/(?:c/(\d+)|([a-zA-Z0-9_]+))/(\d+)")


def limpiar_nombre(texto):
    return re.sub(r'[\\/*?:"<>|]', "", texto).strip()

# --- MODO SERIE (se guarda en disco para que sobreviva a los reinicios) ---
ARCHIVO_SERIE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "serie_activa.json")

def cargar_serie_activa():
    try:
        with open(ARCHIVO_SERIE, encoding="utf-8") as f:
            return {int(k): v for k, v in json.load(f).items()}
    except (OSError, ValueError):
        return {}

def guardar_serie_activa():
    tmp = ARCHIVO_SERIE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({str(k): v for k, v in carpeta_serie_activa.items()}, f, ensure_ascii=False)
    os.replace(tmp, ARCHIVO_SERIE)

def carpeta_existente(nombre):
    """Reusa la carpeta de series/ que ya exista con ese nombre (sin importar mayúsculas/acentos/puntos)."""
    clave = lambda s: re.sub(r"[^a-z0-9]", "", unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower())
    try:
        for d in os.listdir(RUTA_SERIES):
            if os.path.isdir(os.path.join(RUTA_SERIES, d)) and clave(d) == clave(nombre):
                return d
    except OSError:
        pass
    return nombre

# "S01E05", "1x05", "Capítulo 05", "Cap 5", "Episodio 05", "Ep. 5", "E05"
PATRON_SXE = re.compile(r"(?i)(?<![a-z0-9])s(\d{1,2})[ ._-]*e(\d{1,3})(?!\d)|(?<![0-9a-z])(\d{1,2})x(\d{2,3})(?!\d)")
PATRON_CAP = re.compile(r"(?i)(?<![a-z])(?:cap[ií]tulo|cap|episodio|episode|ep|e)[ ._\-#]*0*(\d{1,3})(?!\d)")

def numero_episodio(nombre_archivo):
    """(temporada o None, capítulo) sacados del nombre del archivo, o None."""
    base = os.path.splitext(nombre_archivo)[0]
    m = PATRON_SXE.search(base)
    if m:
        t, e = (m.group(1), m.group(2)) if m.group(1) else (m.group(3), m.group(4))
        return int(t), int(e)
    m = PATRON_CAP.search(base)
    if m:
        return None, int(m.group(1))
    return None

def ruta_libre(carpeta, nombre):
    base, ext = os.path.splitext(nombre)
    ruta, n = os.path.join(carpeta, nombre), 1
    while os.path.exists(ruta):
        ruta = os.path.join(carpeta, f"{base} ({n}){ext}")
        n += 1
    return ruta

def obtener_destino(user_id):
    activa = carpeta_serie_activa.get(user_id)
    if activa:
        return os.path.join(RUTA_SERIES, activa["serie"])
    return RUTA_PELICULAS

def destino_archivo(user_id, nombre_archivo):
    """(carpeta, ruta final). En modo serie: series/<Serie>/Season NN/<Serie> - SNNENN.ext"""
    activa = carpeta_serie_activa.get(user_id)
    if not activa:
        return RUTA_PELICULAS, os.path.join(RUTA_PELICULAS, nombre_archivo)
    serie = activa["serie"]
    ep = numero_episodio(nombre_archivo)
    if not ep:  # no trae número de capítulo: a la carpeta de la serie con su nombre original
        carpeta = os.path.join(RUTA_SERIES, serie)
        return carpeta, ruta_libre(carpeta, nombre_archivo)
    temporada = ep[0] or activa.get("temporada", 1)
    carpeta = os.path.join(RUTA_SERIES, serie, f"Season {temporada:02d}")
    ext = os.path.splitext(nombre_archivo)[1].lower() or ".mp4"
    return carpeta, ruta_libre(carpeta, f"{serie} - S{temporada:02d}E{ep[1]:02d}{ext}")

carpeta_serie_activa.update(cargar_serie_activa())

def buscar_subtitulos(ruta_video):
    if not ruta_video.lower().endswith((".mkv", ".mp4", ".avi", ".mov", ".m4v")):
        return "ℹ️ Archivo no es video"
    try:
        res = subprocess.run(
            [SUBLIMINAL_BIN, "download", "-l", "es", "-l", "es-MX", ruta_video],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=45
        )
        salida = (res.stdout + res.stderr).lower()
        if "downloaded" in salida:
            return "💬 Subtítulos en español descargados (.srt)"
        return "⚠️ No se encontraron subtítulos exactos"
    except Exception:
        return "⚠️ Error al buscar subtítulos"

def escanear_jellyfin():
    if not JELLYFIN_API_KEY:
        return False
    try:
        auth_header = (
            f"MediaBrowser Client=\"BotTelegram\", Device=\"Servidor\", "
            f"DeviceId=\"bot-jellyfin-1\", Version=\"1.0\", Token=\"{JELLYFIN_API_KEY}\""
        )
        req = urllib.request.Request(
            f"{JELLYFIN_URL}/Library/Refresh",
            data=b"",
            method="POST",
            headers={
                "X-Emby-Token": JELLYFIN_API_KEY,
                "Authorization": auth_header,
                "Content-Length": "0",
            },
        )
        with urllib.request.urlopen(req, timeout=25) as resp:
            print(f"[jellyfin] Library/Refresh -> HTTP {resp.status}", flush=True)
        return True
    except urllib.error.HTTPError as e:
        try:
            cuerpo = e.read(500).decode("utf-8", "replace")
        except Exception:
            cuerpo = ""
        cuerpo = cuerpo.replace(JELLYFIN_API_KEY, "<oculto>")
        print(f"[jellyfin] Library/Refresh fallo: HTTPError {e.code} {e.reason} respuesta={cuerpo!r}", flush=True)
        return False
    except Exception as e:
        msg = str(e).replace(JELLYFIN_API_KEY, "<oculto>")
        print(f"[jellyfin] Library/Refresh fallo: {type(e).__name__}: {msg}", flush=True)
        return False


async def progreso_descarga(actual, total, aviso, nombre, estado):
    ahora = time.time()
    if ahora - estado["ultimo_aviso"] < 5 and actual < total:
        return
    estado["ultimo_aviso"] = ahora
    porcentaje = (actual * 100 / total) if total else 0
    mb_actual = actual / (1024 * 1024)
    mb_total = total / (1024 * 1024)
    try:
        await aviso.edit_text(
            f"⏳ **Descargando:** `{nombre}`\n"
            f"📊 Progreso: **{porcentaje:.1f}%** ({mb_actual:.0f} MB / {mb_total:.0f} MB)"
        )
    except Exception:
        pass

async def finalizar_proceso(message, aviso, nombre_archivo, destino_dir, ruta_final):
    # Subtítulos desactivados (2026-12-12): el bot ya no corre subliminal.
    # Jellyfin (plugin Open Subtitles) baja solo subtítulos exactos en español
    # y solo si el audio no está en español. buscar_subtitulos() se deja sin usar.
    estado_subs = "ℹ️ Subtítulos: los pone Jellyfin si hacen falta"
    escaneado = "🔄 Jellyfin escaneando biblioteca..." if escanear_jellyfin() else "⚠️ No se pudo conectar a Jellyfin"

    await message.reply(
        f"✅ **Guardado en Jellyfin**\n"
        f"📄 Archivo: `{nombre_archivo}`\n"
        f"📂 Carpeta: `{destino_dir}`\n"
        f"{estado_subs}\n"
        f"{escaneado}"
    )

@bot.on_message(filters.user(USUARIO_AUTORIZADO) & filters.command("serie"))
async def fijar_serie(client, message):
    texto = " ".join(message.command[1:])
    # temporada opcional al final: "/serie Dino Rey temporada 2" o "/serie Dino Rey T2"
    temporada = 1
    m = re.search(r"(?i)\s+(?:temporada|season|t)\s*(\d{1,2})\s*$", texto)
    if m:
        temporada = int(m.group(1))
        texto = texto[:m.start()]
    nombre = limpiar_nombre(texto)
    if not nombre:
        carpeta_serie_activa.pop(message.from_user.id, None)
        guardar_serie_activa()
        await message.reply("🎬 Modo cambiado a **Películas** (`/srv/datos/media/peliculas`).")
    else:
        nombre = carpeta_existente(nombre)
        carpeta_serie_activa[message.from_user.id] = {"serie": nombre, "temporada": temporada}
        guardar_serie_activa()
        await message.reply(
            f"📺 Modo **Serie** activado: `{nombre}`, temporada {temporada}.\n"
            f"Los capítulos irán a `/srv/datos/media/series/{nombre}/Season {temporada:02d}/` "
            f"como `{nombre} - S{temporada:02d}E05` (el número sale del nombre: «Capítulo 05», «E05», «S01E05»).\n"
            f"El modo se queda guardado aunque el bot se reinicie. Envía `/pelicula` para volver a películas."
        )

@bot.on_message(filters.user(USUARIO_AUTORIZADO) & filters.command("pelicula"))
async def fijar_pelicula(client, message):
    carpeta_serie_activa.pop(message.from_user.id, None)
    guardar_serie_activa()
    await message.reply("🎬 Modo cambiado a **Películas** (`/srv/datos/media/peliculas`).")

@bot.on_message(filters.user(USUARIO_AUTORIZADO) & (filters.video | filters.document))
async def descargar_reenviado(client, message):
    media = message.video or message.document
    nombre_archivo = media.file_name or f"video_{message.id}.mp4"
    destino_dir, ruta_final = destino_archivo(message.from_user.id, nombre_archivo)
    os.makedirs(destino_dir, exist_ok=True)
    nombre_archivo = os.path.basename(ruta_final)

    aviso = await message.reply(f"⏳ Iniciando descarga de `{nombre_archivo}`...")
    estado = {"ultimo_aviso": 0}
    await message.download(file_name=ruta_final, progress=progreso_descarga, progress_args=(aviso, nombre_archivo, estado))
    await finalizar_proceso(message, aviso, nombre_archivo, destino_dir, ruta_final)

@bot.on_message(filters.user(USUARIO_AUTORIZADO) & filters.text & filters.regex(r"https?://t\.me/"))
async def descargar_por_link_telegram(client, message):
    match = PATRON_TME.search(message.text)
    if not match:
        await message.reply("❌ Enlace de Telegram no válido. Copia el enlace directo del mensaje (`https://t.me/...`).")
        return

    chat_privado_id, username_publico, msg_id = match.groups()
    chat_id = int(f"-100{chat_privado_id}") if chat_privado_id else username_publico
    msg_id = int(msg_id)

    aviso = await message.reply("🔍 Buscando mensaje en Telegram...")
    try:
        msg_origen = await user.get_messages(chat_id, msg_id)
        if not msg_origen or not (msg_origen.video or msg_origen.document):
            await aviso.edit_text("❌ Ese mensaje no contiene un video ni un archivo descargable.")
            return

        media = msg_origen.video or msg_origen.document
        nombre_archivo = media.file_name or f"video_{msg_id}.mp4"
        destino_dir, ruta_final = destino_archivo(message.from_user.id, nombre_archivo)
        os.makedirs(destino_dir, exist_ok=True)
        nombre_archivo = os.path.basename(ruta_final)

        estado = {"ultimo_aviso": 0}
        await msg_origen.download(file_name=ruta_final, progress=progreso_descarga, progress_args=(aviso, nombre_archivo, estado))
        await finalizar_proceso(message, aviso, nombre_archivo, destino_dir, ruta_final)
    except Exception as e:
        await message.reply(f"❌ Error al leer el enlace: `{e}`")

async def main():
    await user.start()
    await bot.start()
    print("Bot completo (Telegram + Subtítulos + Progreso) iniciado...")
    await asyncio.Event().wait()

if __name__ == "__main__":
    asyncio.run(main())

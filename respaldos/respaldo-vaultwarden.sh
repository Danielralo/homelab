#!/bin/bash
# Respaldo nocturno de Vaultwarden -> /srv/datos/respaldos/vaultwarden (+ Google Drive si existe el remoto "gdrive").
# Corre como usuario. Usa docker porque /srv/docker/vaultwarden/data tiene archivos de root.
# No detiene Vaultwarden: la base se copia con la API de respaldo en línea de SQLite (equivale a ".backup").
# Este script no contiene secretos; la autorización de Drive vive en ~/.config/rclone/rclone.conf (600).
set -euo pipefail
umask 077

DATA=/srv/docker/vaultwarden/data
DEST=/srv/datos/respaldos/vaultwarden
LOG=$HOME/bots/respaldo-vaultwarden.log
RCLONE_DIR=$HOME/.config/rclone
REMOTE=gdrive
RDIR=respaldos-vaultwarden
KEEP_LOCAL=14
KEEP_REMOTE=30
PY_IMAGE=python:3.12-alpine
RCLONE_IMAGE=rclone/rclone:latest

exec >>"$LOG" 2>&1
log() { echo "$(date '+%F %T') $*"; }
trap 'log "ERROR (línea $LINENO): el respaldo falló"' ERR

STAMP=$(date +%Y%m%d-%H%M%S)
FILE="vaultwarden-$STAMP.tar.gz"
log "inicio $FILE"

mkdir -p "$DEST"
chmod 700 /srv/datos/respaldos "$DEST"

# 1) copia segura + tar.gz (dentro de un contenedor con permisos para leer data/)
docker run --rm --network none \
  -v "$DATA":/data -v "$DEST":/out -e FILE="$FILE" \
  "$PY_IMAGE" python -I -c '
import os, sqlite3, tarfile, tempfile, shutil, glob
tmp = tempfile.mkdtemp()
src = sqlite3.connect("file:/data/db.sqlite3?mode=ro", uri=True, timeout=30)
dst = sqlite3.connect(os.path.join(tmp, "db.sqlite3"))
src.backup(dst); src.close()
ok = dst.execute("PRAGMA integrity_check").fetchone()[0]
dst.close()
if ok != "ok":
    raise SystemExit("integrity_check: " + ok)
items = ["db.sqlite3"]
for name in ["attachments", "sends", "config.json"] + [os.path.basename(p) for p in glob.glob("/data/rsa_key*")]:
    p = os.path.join("/data", name)
    if os.path.exists(p):
        (shutil.copytree if os.path.isdir(p) else shutil.copy2)(p, os.path.join(tmp, name))
        items.append(name)
out = "/out/" + os.environ["FILE"]
part = out + ".part"
with tarfile.open(part, "w:gz") as t:
    for name in items:
        t.add(os.path.join(tmp, name), arcname=name)
os.chmod(part, 0o600); os.chown(part, 1000, 1000); os.replace(part, out)
shutil.rmtree(tmp)
print("contenido:", ", ".join(items), "| integrity_check: ok")
'
log "local listo: $DEST/$FILE ($(du -h "$DEST/$FILE" | cut -f1))"

# 2) conservar los últimos $KEEP_LOCAL locales
ls -1t "$DEST"/vaultwarden-*.tar.gz 2>/dev/null | tail -n +$((KEEP_LOCAL + 1)) | while read -r old; do
  rm -f -- "$old"; log "local borrado (rotación): $(basename "$old")"
done

# 3) Google Drive, solo si existe el remoto "gdrive"
rcl() { docker run --rm --user 1000:1000 -v "$RCLONE_DIR":/config/rclone -v "$DEST":/data:ro "$RCLONE_IMAGE" "$@"; }
if [ -f "$RCLONE_DIR/rclone.conf" ] && grep -q "^\[$REMOTE\]" "$RCLONE_DIR/rclone.conf"; then
  rcl copy "/data/$FILE" "$REMOTE:$RDIR" --log-level ERROR
  log "subido a $REMOTE:$RDIR/$FILE"
  rcl lsf "$REMOTE:$RDIR" --files-only --include 'vaultwarden-*.tar.gz' | sort | head -n -"$KEEP_REMOTE" | while read -r old; do
    rcl deletefile "$REMOTE:$RDIR/$old" --log-level ERROR && log "Drive borrado (rotación): $old"
  done
else
  log "sin remoto '$REMOTE' en $RCLONE_DIR/rclone.conf: solo respaldo local"
fi
log "fin OK"

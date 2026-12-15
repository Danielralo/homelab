#!/bin/bash
# Crea el remoto "gdrive" de rclone (Google Drive, alcance drive.file) con TU cliente OAuth de Google
# (app de escritorio) y luego corre el respaldo de Vaultwarden una vez.
#
# Uso (desde la laptop, con el túnel abierto):
#   ssh -L 53682:127.0.0.1:53682 usuario@<HOST>
#   ~/bots/autorizar-drive.sh
#
# El ID y el secreto de cliente se piden en la terminal y viajan a rclone solo como variables de entorno
# (no aparecen en `ps` ni en la línea de docker). El script nunca los imprime ni los registra;
# solo quedan en ~/.config/rclone/rclone.conf (600), igual que el token.
set -euo pipefail
umask 077

CONF_DIR="$HOME/.config/rclone"
CONF="$CONF_DIR/rclone.conf"
REMOTE=gdrive
IMAGE=rclone/rclone:latest
PORT=53682

mkdir -p "$CONF_DIR"
chmod 700 "$CONF_DIR"

# ¿la sección [gdrive] tiene token?
tiene_token() {
  awk -v s="[$REMOTE]" '$0==s{f=1;next} /^\[/{f=0} f && /^token *= *[^ ]/{ok=1} END{exit !ok}' "$CONF"
}

# 1) [gdrive] existente
if [ -f "$CONF" ] && grep -q "^\[$REMOTE\]" "$CONF"; then
  if tiene_token; then
    echo "AVISO: el remoto \"$REMOTE\" ya existe y YA tiene token en $CONF. No hago nada."
    echo "Para probarlo: ~/bots/respaldo-vaultwarden.sh && tail -n 3 ~/bots/respaldo-vaultwarden.log"
    exit 1
  fi
  BAK="$CONF.bak-$(date +%Y%m%d-%H%M%S)"
  cp -p "$CONF" "$BAK" && chmod 600 "$BAK"
  awk -v s="[$REMOTE]" '$0==s{skip=1;next} /^\[/{skip=0} !skip' "$CONF" > "$CONF.tmp"
  chmod 600 "$CONF.tmp" && mv "$CONF.tmp" "$CONF"
  echo "Había un [$REMOTE] a medias (sin token): copia en $BAK y sección quitada."
fi

# 2) puerto libre
if ss -tln | awk '{print $4}' | grep -qE "(^|:)$PORT\$"; then
  echo "AVISO: el puerto $PORT ya está ocupado en el servidor."
  if [ -n "$(docker ps -q --filter ancestor=$IMAGE)" ]; then
    echo "Parece una autorización anterior de rclone que se quedó esperando:"
    docker ps --filter ancestor=$IMAGE --format '  {{.ID}}  ({{.RunningFor}})'
    echo "Ciérrala con Ctrl+C en su terminal, o:  docker stop <ID>   y vuelve a correr este script."
  fi
  exit 1
fi

# 3) pedir credenciales (nunca se imprimen)
while :; do
  read -r -p "ID de cliente: " CID
  [[ "$CID" =~ ^[A-Za-z0-9._-]+\.apps\.googleusercontent\.com$ ]] && break
  echo "Debe terminar en .apps.googleusercontent.com (sin espacios). Intenta otra vez."
done
while :; do
  read -r -s -p "Secreto de cliente: " CSECRET; echo
  [ -n "$CSECRET" ] && break
  echo "No puede ir vacío. Intenta otra vez."
done

# 4) instrucciones
cat <<'TXT'

==================== IMPORTANTE ====================
1. Maximiza esta ventana.
2. En un momento aparece una línea con "please go to the following link: http://127.0.0.1:53682/auth?state=..."
   Copia el enlace COMPLETO, desde http hasta el último carácter después de "state=".
3. Ábrelo en el navegador de tu laptop (funciona por el túnel SSH).
4. Elige la cuenta <CORREO>.
5. Presiona "Permitir".
6. Si Google dice que la app no está verificada: es tuya. Entra a "Configuración avanzada" y luego a "continuar".
Cuando el navegador diga que ya puedes cerrar la ventana, regresa aquí.
====================================================

TXT

# 5) crear el remoto. ID y secreto van por entorno (-e NOMBRE sin valor), no como argumentos.
#    Sin -t: la salida normal (que al final muestra el token) va a /dev/null;
#    los avisos de rclone (con el enlace) salen en la terminal.
RCLONE_CONFIG_GDRIVE_CLIENT_ID="$CID" RCLONE_CONFIG_GDRIVE_CLIENT_SECRET="$CSECRET" \
docker run --rm --network host --user 1000:1000 \
  -v "$CONF_DIR":/config/rclone \
  -e RCLONE_CONFIG_GDRIVE_CLIENT_ID -e RCLONE_CONFIG_GDRIVE_CLIENT_SECRET \
  "$IMAGE" config create "$REMOTE" drive \
    scope=drive.file \
    config_is_local=true \
    config_change_team_drive=false \
  >/dev/null

chmod 600 "$CONF"
if ! grep -q "^\[$REMOTE\]" "$CONF" || ! tiene_token; then
  unset CID CSECRET
  echo "ERROR: el remoto \"$REMOTE\" no quedó autorizado (sin token). Revisa los mensajes de arriba."
  exit 1
fi

# 6) rclone no guarda en el conf lo que recibió por entorno: agregar client_id y client_secret
#    a la sección (awk los lee de su entorno, no de argumentos) para que el respaldo pueda renovar el token.
RC_ID="$CID" RC_SECRET="$CSECRET" awk -v s="[$REMOTE]" '
  {print}
  $0==s {print "client_id = " ENVIRON["RC_ID"]; print "client_secret = " ENVIRON["RC_SECRET"]}
' "$CONF" > "$CONF.tmp"
chmod 600 "$CONF.tmp" && mv "$CONF.tmp" "$CONF"
unset CID CSECRET

echo
echo "Remoto \"$REMOTE\" creado y autorizado. Probando el respaldo..."
$HOME/bots/respaldo-vaultwarden.sh || true
echo
echo "Últimas líneas del log:"
tail -n 3 $HOME/bots/respaldo-vaultwarden.log

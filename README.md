# Home lab

Código y configuración de mi servidor casero: una laptop vieja con **Ubuntu + Docker**, accesible solo por **Tailscale**. Aquí viven los servicios que usan mis apps [RM Music](https://github.com/Danielralo/rm-music-app) y [RM Movies](https://github.com/Danielralo/rm-movies-app).

> Lo armé con **IA como compañera de trabajo** (Claude Code corriendo en el propio servidor). Yo decidí qué necesitaba cada servicio, lo probé en uso diario y revisé los cambios; la IA me ayudó a escribir los scripts, las configuraciones y a depurar.

## Qué hay
| Carpeta | Qué es |
|---|---|
| `bots/telegram-youtube` | Bot de Telegram: manda un link o un título de YouTube/SoundCloud y lo guarda como música (Navidrome) o video (Jellyfin), con cola y búsqueda |
| `bots/telegram-jellyfin` | Bot de Telegram que guarda en la biblioteca de Jellyfin los videos que le reenvías o le pasas por link de Telegram, y le avisa a Jellyfin para que los muestre |
| `bots/organizar-series` | Acomoda los episodios descargados en `Serie/Season NN/` y avisa a Jellyfin (systemd `.path` + `.timer`) |
| `docker/navidrome` | Navidrome + servicio «papelera» en Python (papelera de 30 días, escuchar juntos, actualizaciones de la app) |
| `docker/jellyfin` | Jellyfin + servicio de fotos privadas en Python (subida desde el teléfono, permisos por token) |
| `docker/vaultwarden` | Gestor de contraseñas Vaultwarden, solo en 127.0.0.1 y publicado con `tailscale serve` (HTTPS) |
| `respaldos` | Respaldo nocturno de Vaultwarden (SQLite en línea + tar.gz) a Google Drive con rclone |

## Tecnología
Linux (Ubuntu), Docker Compose, systemd (servicios, `.path` y timers), Python, Bash, Telegram (Pyrogram), yt-dlp, Navidrome (API Subsonic), Jellyfin (API REST), Vaultwarden, rclone, Tailscale.

## Seguridad
- Ningún servicio se abre a internet: todo va por Tailscale.
- Los secretos se leen de variables de entorno o de un `.env` que no se sube (ver `.env.example`).
- La autorización de Drive vive solo en `rclone.conf`, fuera del repo.

## Marcadores
Esta es una copia pública y limpia. Los datos reales se cambiaron por marcadores:
`<SECRETO>` (tokens y claves), `<ID_TELEGRAM>`, `<IP_TAILSCALE>`, `<IP_LAN>`, `<HOST>`, `<TAILNET>`, `<CORREO>`,
`<USUARIO>` / `usuario` (usuario de Linux), `<USUARIO_JELLYFIN>`, `Usuario2`/`Usuario3`/`Usuario4` (otras personas).

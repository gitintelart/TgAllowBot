# Bot de verificación para grupos de Telegram

Bot sencillo en Python para restringir automáticamente a los nuevos miembros de un grupo. Pueden leer el historial, pero no enviar mensajes hasta responder correctamente en el chat privado del bot.

## Comportamiento actual

- Al detectar una entrada, restringe el envío de texto, multimedia, encuestas y otros mensajes.
- Publica en el grupo un botón **Verificar en privado**. Al pulsarlo, Telegram abre el chat del bot con un enlace de verificación individual.
- El mensaje con el botón en el grupo **se borra automáticamente a los 2 minutos** (o antes, en cuanto el usuario supera la verificación o falla), para no dejar el mensaje visible todo el tiempo.
- El bot presenta la pregunta en privado. La respuesta se compara sin distinguir mayúsculas/minúsculas y quitando espacios al principio y al final.
- El límite es de 3 respuestas incorrectas y 2 minutos desde que el usuario entra al grupo.
- Si acierta, se restauran los permisos de escritura predeterminados del grupo. Se publica un aviso de «Verificación superada» en el grupo que también se borra solo a los 2 minutos.
- La primera vez que agota los 3 intentos o vence el plazo, se le bloquea durante 24 horas. Después podrá volver a entrar.
- Si vuelve a fallar una verificación en ese grupo, queda bloqueado permanentemente.
- Los incumplimientos por usuario y grupo se guardan en SQLite y sobreviven a reinicios; una verificación superada no borra el antecedente.
- Las verificaciones pendientes y las fechas de borrado de mensajes también se guardan en SQLite y sobreviven a reinicios del proceso.

La pregunta y la respuesta iniciales se configuran en `.env` (`VERIFICATION_QUESTION` y `VERIFICATION_ANSWER`), pero **se pueden cambiar en caliente desde el propio bot** con `/pregunta` y `/respuesta` (ver más abajo). Los valores guardados en la base de datos tienen prioridad sobre `.env`.

## Requisitos

- Python 3.10 o posterior.
- Un bot creado con [@BotFather](https://t.me/BotFather).
- Un grupo de Telegram.
- En la VPS, conexión saliente a Telegram por HTTPS (puerto 443). Este bot usa *long polling* y no requiere abrir un puerto entrante.

## Preparación local o en la VPS

Desde el directorio del proyecto:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
nano .env
```

En `.env`, sustituye `PEGA_AQUI_EL_TOKEN` por el token que te dio BotFather y pon tu ID de Telegram en `ADMIN_USER_ID`. **No publiques ni compartas el token**: quien lo tenga puede controlar el bot. Después, inicia el bot:

```bash
source .venv/bin/activate
python bot.py
```

Para pararlo en primer plano, usa `Ctrl+C`. La primera ejecución crea `verification.sqlite3` en el directorio indicado por `BOT_DB_PATH` y actualiza automáticamente bases de datos creadas con versiones anteriores del bot.

### Variables de `.env`

| Variable | Obligatoria | Descripción |
| --- | --- | --- |
| `BOT_TOKEN` | Sí | Token de @BotFather. |
| `ADMIN_USER_ID` | Recomendada | ID numérico de Telegram del administrador (o varios separados por comas: `123,456`). Solo esas cuentas ven y pueden usar los comandos de administración. Si se deja vacía, los comandos de administración quedan desactivados y todos ven únicamente `/start`. |
| `BOT_DB_PATH` | No | Ruta del archivo SQLite. Por defecto `./verification.sqlite3`. |
| `LOG_LEVEL` | No | `DEBUG`, `INFO`, `WARNING`, `ERROR` o `CRITICAL`. Por defecto `INFO`. |
| `VERIFICATION_QUESTION` | No | Pregunta inicial. Se puede cambiar luego con `/pregunta`. |
| `VERIFICATION_ANSWER` | No | Respuesta correcta inicial. Se puede cambiar luego con `/respuesta`. |

**Cómo obtener tu ID de Telegram:** abre [@userinfobot](https://t.me/userinfobot) en Telegram y pulsa *Start*; te responde con tu ID numérico. También puedes mirar en los logs del bot: cuando un no administrador intenta usar un comando de administración, el bot registra su `user_id`.

Tras editar `.env` en la VPS hay que reiniciar el servicio (`sudo systemctl restart telegram-verification-bot`). Los cambios hechos con `/pregunta` y `/respuesta` desde el bot no requieren reinicio.

## Configurar el bot y el grupo

1. Crea el bot con `@BotFather` y copia el token.
2. Añade el bot al grupo como **administrador**. Necesita permiso para **restringir miembros**, **bloquear usuarios** y **borrar mensajes** (para retirar el mensaje de verificación a los 2 minutos); también debe ser administrador para recibir las actualizaciones `chat_member` de respaldo.
3. Configura el grupo para que los nuevos miembros puedan **ver el historial**. Esta preferencia se configura en Telegram; el bot no puede cambiarla por sí solo.
4. Prueba con una cuenta que no sea administradora. Al entrar debe aparecer el botón, y la cuenta debe poder abrir el bot, responder en privado y después escribir en el grupo.

El botón abre un enlace profundo personalizado. Cada usuario tiene que pulsarlo e iniciar el chat privado del bot; Telegram no permite que un bot inicie una conversación privada por su cuenta.

## Comandos de administración

Los comandos de administración solo funcionan **en el chat privado del bot** y solo para las cuentas listadas en `ADMIN_USER_ID`. Al arrancar (y al enviar `/start` en privado), el bot registra un menú de comandos personalizado para cada administrador, de modo que el resto de usuarios únicamente ve `/start` en su menú. Si cualquier otra persona escribe uno de estos comandos, recibe «Este comando no está disponible.» y no se ejecuta nada.

### Configuración de la pregunta y la respuesta

| Comando | Uso |
| --- | --- |
| `/panel` | Muestra el panel de administración con todos los comandos y los valores actuales. |
| `/pregunta [texto]` | Cambia la pregunta. Sin argumentos, el bot pide el nuevo texto en el siguiente mensaje (admite varias líneas). Con argumentos, usa el texto escrito tras el comando. |
| `/respuesta [texto]` | Cambia la respuesta correcta (se normaliza: sin mayúsculas/minúsculas y sin espacios al principio o al final). Sin argumentos, el bot pide el texto en el siguiente mensaje. |
| `/config` | Muestra la pregunta y la respuesta actuales y si vienen de la base de datos o de `.env`. |
| `/cancelar` | Cancela una edición pendiente de pregunta o respuesta. |

Los cambios se guardan en la base de datos SQLite (`config`), tienen efecto inmediato en las siguientes verificaciones y sobreviven a reinicios. Las verificaciones ya iniciadas siguen su curso con normalidad. Los valores de `.env` solo actúan como valor inicial.

### Informes

Todos los informes son por defecto de los **últimos 7 días** y aceptan un número de días como argumento (1 a 3650), por ejemplo `/intentaron 30`. Los informes salen en el chat privado del administrador y muestran usuarios con enlace a su perfil, ID, fechas y totales. Si hay muchos registros, se recortan a los más recientes (200 usuarios por informe, 100 respuestas en el listado de respuestas).

| Comando | Qué muestra |
| --- | --- |
| `/intentaron [días]` | Usuarios que intentaron entrar al grupo (entradas detectadas por el bot), con número de intentos y última fecha. |
| `/respondieron [días]` | Usuarios que enviaron alguna respuesta durante la verificación, con el total de respuestas, su última respuesta y si fue correcta, incorrecta o fuera de plazo. |
| `/accedieron [días]` | Usuarios que superaron la verificación correctamente, con la fecha del último acceso. |
| `/respuestas [días]` | Listado cronológico de las respuestas enviadas al intentar entrar, indicando si fueron correctas, incorrectas o fuera de plazo. |
| `/estadisticas` | Totales de los últimos 7, 30 y 365 días: usuarios que intentaron entrar, que respondieron, que superaron la verificación y que fallaron (bloqueados). |

Las estadísticas se calculan a partir del registro de eventos (`events` en SQLite). Cada verificación guarda las fases por separado: `joined` (entrada detectada), `started` (pulsó el botón y abrió la verificación en privado), `answer` (cada respuesta enviada, con su texto y resultado), `success` (superada) y `failure` (bloqueo por plazo agotado o por 3 fallos). **El registro de eventos empieza a guardarse al actualizar a esta versión**: las verificaciones anteriores al cambio no aparecen en los informes, aunque los bloqueos y el historial de sanciones sí se conservan.

## Ejecución persistente con systemd (Ubuntu/Debian)

Ejemplo de instalación en `/opt` (ajusta rutas/usuario si usas otra distribución):

```bash
sudo useradd --system --home /opt/telegram-verification-bot --shell /usr/sbin/nologin telegrambot
sudo mkdir -p /opt/telegram-verification-bot
sudo cp -a . /opt/telegram-verification-bot/
sudo chown -R telegrambot:telegrambot /opt/telegram-verification-bot
sudo -u telegrambot python3 -m venv /opt/telegram-verification-bot/.venv
sudo -u telegrambot /opt/telegram-verification-bot/.venv/bin/pip install -r /opt/telegram-verification-bot/requirements.txt
sudo -u telegrambot cp /opt/telegram-verification-bot/.env.example /opt/telegram-verification-bot/.env
sudo nano /opt/telegram-verification-bot/.env
sudo chmod 600 /opt/telegram-verification-bot/.env
```

Edita `telegram-verification-bot.service` si cambian el usuario o las rutas; después:

```bash
sudo cp telegram-verification-bot.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now telegram-verification-bot
sudo systemctl status telegram-verification-bot
sudo journalctl -u telegram-verification-bot -f
```

Mantén **una sola instancia** del bot ejecutándose con ese token: dos procesos usando *polling* a la vez entrarán en conflicto. Conserva `verification.sqlite3` y haz copia de seguridad si quieres mantener verificaciones pendientes, sanciones e informes tras una restauración.

### Actualizar desde una versión anterior

1. Sustituye `bot.py`, `README.md` y `.env.example` por los nuevos (o `git pull`).
2. Añade `ADMIN_USER_ID=<tu id>` a `.env`.
3. Reinicia: `sudo systemctl restart telegram-verification-bot`.

La base de datos se migra sola al arrancar: se añade la columna `message_id` a `pending` y se crean las tablas `events`, `config` y `scheduled_deletions`. No hace falta borrar `verification.sqlite3`. Si el bot no puede borrar mensajes en el grupo, comprueba que sigue siendo administrador con el permiso de borrar mensajes.

## Límites y decisiones

- El primer incumplimiento genera un bloqueo de 24 horas; el segundo y los siguientes generan un bloqueo permanente en ese grupo. Para permitir la reincorporación tras las 24 horas, el usuario necesitará un enlace de invitación que siga siendo válido.
- El borrado automático del mensaje de verificación lo hace el propio bot (bucle cada 5 segundos) y también se ejecuta tras reiniciar el proceso, gracias a la tabla `scheduled_deletions`. Si aun así queda algún mensaje (por ejemplo, porque el bot perdió permisos), no afecta a la verificación.
- El historial de incumplimientos se conserva en SQLite. No borres `verification.sqlite3` si quieres conservar la escalada de sanciones ni los informes.
- Los informes muestran el nombre y `@usuario` guardados en el momento del evento; si un usuario cambia de nombre, los informes antiguos pueden mostrar el anterior.
- La restricción se aplica al recibir el evento de entrada de Telegram. Como en cualquier flujo que admite primero al usuario y luego lo restringe, existe una pequeña ventana técnica entre ambos eventos. Si necesitas impedir absolutamente cualquier mensaje desde el primer instante, conviene usar solicitudes de ingreso y verificar antes de aprobar la entrada, lo que cambia el flujo y cuándo puede ver el grupo.

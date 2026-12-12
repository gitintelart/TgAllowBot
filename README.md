# Bot de verificación para grupos de Telegram

Bot sencillo en Python para restringir automáticamente a los nuevos miembros de un grupo. Pueden leer el historial, pero no enviar mensajes hasta responder correctamente en el chat privado del bot.

## Comportamiento actual

- Al detectar una entrada, restringe el envío de texto, multimedia, encuestas y otros mensajes.
- Publica en el grupo un botón **Verificar en privado**. Al pulsarlo, Telegram abre el chat del bot con un enlace de verificación individual.
- El bot presenta la pregunta en privado. La respuesta válida es `PS`, sin distinguir mayúsculas/minúsculas y quitando espacios al principio y al final.
- El límite es de 3 respuestas incorrectas y 2 minutos desde que el usuario entra al grupo.
- Si acierta, se restauran los permisos de escritura predeterminados del grupo.
- La primera vez que agota los 3 intentos o vence el plazo, se le bloquea durante 24 horas. Después podrá volver a entrar.
- Si vuelve a fallar una verificación en ese grupo, queda bloqueado permanentemente.
- Los incumplimientos por usuario y grupo se guardan en SQLite y sobreviven a reinicios; una verificación superada no borra el antecedente.
- Las verificaciones pendientes también se guardan en SQLite y sobreviven a reinicios del proceso.

La pregunta y la respuesta se configuran en el archivo `.env`, en `VERIFICATION_QUESTION` y `VERIFICATION_ANSWER`. La respuesta se compara sin distinguir mayúsculas/minúsculas y quitando espacios al principio y al final.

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

En `.env`, sustituye `PEGA_AQUI_EL_TOKEN` por el token que te dio BotFather. **No publiques ni compartas el token**: quien lo tenga puede controlar el bot. Después, inicia el bot:

```bash
source .venv/bin/activate
python bot.py
```

Para pararlo en primer plano, usa `Ctrl+C`. La primera ejecución crea `verification.sqlite3` en el directorio indicado por `BOT_DB_PATH`.

## Configurar el bot y el grupo

1. Crea el bot con `@BotFather` y copia el token.
2. Añade el bot al grupo como **administrador**. Necesita permiso para **restringir miembros** y **bloquear usuarios**; también debe ser administrador para recibir las actualizaciones `chat_member` de respaldo.
3. Configura el grupo para que los nuevos miembros puedan **ver el historial**. Esta preferencia se configura en Telegram; el bot no puede cambiarla por sí solo.
4. Prueba con una cuenta que no sea administradora. Al entrar debe aparecer el botón, y la cuenta debe poder abrir el bot, responder en privado y después escribir en el grupo.

El botón abre un enlace profundo personalizado. Cada usuario tiene que pulsarlo e iniciar el chat privado del bot; Telegram no permite que un bot inicie una conversación privada por su cuenta.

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

Mantén **una sola instancia** del bot ejecutándose con ese token: dos procesos usando *polling* a la vez entrarán en conflicto. Conserva `verification.sqlite3` y haz copia de seguridad si quieres mantener verificaciones pendientes tras una restauración.

## Límites y decisiones

- El primer incumplimiento genera un bloqueo de 24 horas; el segundo y los siguientes generan un bloqueo permanente en ese grupo. Para permitir la reincorporación tras las 24 horas, el usuario necesitará un enlace de invitación que siga siendo válido.
- El historial de incumplimientos se conserva en SQLite. No borres `verification.sqlite3` si quieres conservar la escalada de sanciones.
- La restricción se aplica al recibir el evento de entrada de Telegram. Como en cualquier flujo que admite primero al usuario y luego lo restringe, existe una pequeña ventana técnica entre ambos eventos. Si necesitas impedir absolutamente cualquier mensaje desde el primer instante, conviene usar solicitudes de ingreso y verificar antes de aprobar la entrada, lo que cambia el flujo y cuándo puede ver el grupo.

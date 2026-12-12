#!/usr/bin/env python3
"""Telegram group verification bot. Python 3.10+, python-telegram-bot 22.x."""
from __future__ import annotations

import asyncio
import logging
import os
import re
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from dotenv import load_dotenv
from telegram import BotCommand, ChatPermissions, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatType
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    ChatMemberHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    TypeHandler,
    filters,
)

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
DB_PATH = Path(os.getenv("BOT_DB_PATH", "./verification.sqlite3"))
QUESTION = os.getenv(
    "VERIFICATION_QUESTION",
    "¿Cuáles son las dos iniciales de la banda criminal del Viruelo, que coinciden con las suyas propias?",
)
ANSWER = os.getenv("VERIFICATION_ANSWER", "ps").strip().casefold()
ATTEMPT_LIMIT = 3
TIME_LIMIT_SECONDS = 2 * 60
EXPIRY_POLL_SECONDS = 5
FIRST_FAILURE_BAN_HOURS = 24

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
)
log = logging.getLogger("verification-bot")
# httpx logs full request URLs at INFO, and Telegram bot URLs contain the token.
# Suppress those logs so a fresh token is not written to journald.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)


def db_connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with db_connect() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS pending (
                chat_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                expires_at INTEGER NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (chat_id, user_id)
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS sessions (
                user_id INTEGER PRIMARY KEY,
                chat_id INTEGER NOT NULL
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS pending_expiry_idx ON pending(expires_at)")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS violations (
                chat_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                count INTEGER NOT NULL DEFAULT 0,
                updated_at INTEGER NOT NULL,
                PRIMARY KEY (chat_id, user_id)
            )
        """)


def add_pending(chat_id: int, user_id: int) -> None:
    with db_connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO pending(chat_id,user_id,expires_at,attempts) VALUES(?,?,?,0)",
            (chat_id, user_id, int(time.time()) + TIME_LIMIT_SECONDS),
        )
        conn.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))


def get_pending(chat_id: int, user_id: int) -> sqlite3.Row | None:
    with db_connect() as conn:
        return conn.execute(
            "SELECT * FROM pending WHERE chat_id=? AND user_id=?", (chat_id, user_id)
        ).fetchone()


def set_session(user_id: int, chat_id: int) -> None:
    with db_connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO sessions(user_id,chat_id) VALUES(?,?)", (user_id, chat_id)
        )


def get_session(user_id: int) -> int | None:
    with db_connect() as conn:
        row = conn.execute("SELECT chat_id FROM sessions WHERE user_id=?", (user_id,)).fetchone()
        return int(row["chat_id"]) if row else None


def record_wrong_answer(chat_id: int, user_id: int) -> int | None:
    """Increment attempts; None means the pending record no longer exists."""
    with db_connect() as conn:
        row = conn.execute(
            "SELECT attempts FROM pending WHERE chat_id=? AND user_id=?", (chat_id, user_id)
        ).fetchone()
        if row is None:
            return None
        attempts = int(row["attempts"]) + 1
        conn.execute(
            "UPDATE pending SET attempts=? WHERE chat_id=? AND user_id=?",
            (attempts, chat_id, user_id),
        )
        return attempts


def delete_pending(chat_id: int, user_id: int) -> None:
    with db_connect() as conn:
        conn.execute("DELETE FROM pending WHERE chat_id=? AND user_id=?", (chat_id, user_id))
        conn.execute("DELETE FROM sessions WHERE user_id=? AND chat_id=?", (user_id, chat_id))


def consume_pending(chat_id: int, user_id: int) -> bool:
    """Atomically claim a pending verification so expiry cannot penalize twice."""
    with db_connect() as conn:
        cursor = conn.execute(
            "DELETE FROM pending WHERE chat_id=? AND user_id=?", (chat_id, user_id)
        )
        conn.execute("DELETE FROM sessions WHERE user_id=? AND chat_id=?", (user_id, chat_id))
        return cursor.rowcount > 0


def record_violation(chat_id: int, user_id: int) -> int:
    """Persist a user's failed-verification count for this group."""
    now = int(time.time())
    with db_connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT count FROM violations WHERE chat_id=? AND user_id=?", (chat_id, user_id)
        ).fetchone()
        count = (int(row["count"]) if row else 0) + 1
        conn.execute(
            "INSERT OR REPLACE INTO violations(chat_id,user_id,count,updated_at) VALUES(?,?,?,?)",
            (chat_id, user_id, count, now),
        )
        return count


async def apply_failure_penalty(bot, chat_id: int, user_id: int) -> tuple[int, bool, bool]:
    """First violation: 24-hour ban. Further violation: permanent ban."""
    if not consume_pending(chat_id, user_id):
        return 0, False, False
    violation_count = record_violation(chat_id, user_id)
    try:
        if violation_count == 1:
            until = datetime.now(timezone.utc) + timedelta(hours=FIRST_FAILURE_BAN_HOURS)
            await bot.ban_chat_member(chat_id=chat_id, user_id=user_id, until_date=until)
        else:
            await bot.ban_chat_member(chat_id=chat_id, user_id=user_id)
        ban_succeeded = True
    except TelegramError:
        log.exception("Could not apply violation %s to user %s in chat %s", violation_count, user_id, chat_id)
        ban_succeeded = False
    return violation_count, ban_succeeded, True


def failure_notice(violation_count: int, ban_succeeded: bool) -> str:
    if violation_count == 0:
        return "La verificación ya había caducado o se había procesado."
    if not ban_succeeded:
        return "No he podido aplicar el bloqueo. Contacta con un administrador del grupo."
    if violation_count == 1:
        return (
            "Has fallado la verificación. Se te ha bloqueado durante 24 horas; "
            "después podrás volver a entrar. Si vuelves a fallar, el bloqueo será permanente."
        )
    return "Has vuelto a fallar la verificación y se te ha bloqueado permanentemente."


def get_expired() -> list[tuple[int, int]]:
    with db_connect() as conn:
        rows = conn.execute(
            "SELECT chat_id,user_id FROM pending WHERE expires_at<=?", (int(time.time()),)
        ).fetchall()
        return [(int(row["chat_id"]), int(row["user_id"])) for row in rows]


def restricted_permissions() -> ChatPermissions:
    # Disable every regular message/media type while leaving the user in the group.
    return ChatPermissions(
        can_send_messages=False,
        can_send_audios=False,
        can_send_documents=False,
        can_send_photos=False,
        can_send_videos=False,
        can_send_video_notes=False,
        can_send_voice_notes=False,
        can_send_polls=False,
        can_send_other_messages=False,
        can_add_web_page_previews=False,
    )


def fallback_permissions() -> ChatPermissions:
    # Used only if Telegram returns no default group permissions.
    return ChatPermissions(
        can_send_messages=True,
        can_send_audios=True,
        can_send_documents=True,
        can_send_photos=True,
        can_send_videos=True,
        can_send_video_notes=True,
        can_send_voice_notes=True,
        can_send_polls=True,
        can_send_other_messages=True,
        can_add_web_page_previews=True,
    )


async def kick_and_allow_rejoin(bot, chat_id: int, user_id: int) -> None:
    """Remove a user without permanently banning them, so they may rejoin."""
    try:
        await bot.ban_chat_member(chat_id=chat_id, user_id=user_id)
        await bot.unban_chat_member(chat_id=chat_id, user_id=user_id, only_if_banned=True)
    except TelegramError as exc:
        # They may already have left, or the bot may lack the required admin rights.
        log.warning("Could not remove user %s from chat %s: %s", user_id, chat_id, exc)


async def restore_group_permissions(bot, chat_id: int, user_id: int) -> None:
    chat = await bot.get_chat(chat_id)
    permissions = chat.permissions or fallback_permissions()
    await bot.restrict_chat_member(
        chat_id=chat_id,
        user_id=user_id,
        permissions=permissions,
        use_independent_chat_permissions=True,
    )


async def log_join_updates(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Log all Telegram update variants that can indicate a membership change."""
    message = update.message
    if message and message.new_chat_members:
        log.info(
            "Telegram delivered new_chat_members: chat_id=%s type=%s user_ids=%s",
            message.chat_id,
            message.chat.type,
            [user.id for user in message.new_chat_members],
        )
    if update.chat_join_request:
        request = update.chat_join_request
        log.info(
            "Telegram delivered chat_join_request (not yet a member): chat_id=%s user_id=%s",
            request.chat.id,
            request.from_user.id,
        )
    if update.chat_member:
        change = update.chat_member
        log.info(
            "Telegram delivered chat_member: chat_id=%s user_id=%s old=%s new=%s",
            change.chat.id,
            change.new_chat_member.user.id,
            change.old_chat_member.status,
            change.new_chat_member.status,
        )


async def process_new_member(bot, chat_id: int, user) -> None:
    """Apply the gate once, whichever Telegram join update arrives first."""
    if user.is_bot:
        return
    existing = get_pending(chat_id, user.id)
    if existing is not None and int(existing["expires_at"]) > int(time.time()):
        # A pending verification exists. Re-apply the restriction in case the
        # user left and rejoined (which resets their permissions to group defaults).
        try:
            await bot.restrict_chat_member(
                chat_id=chat_id,
                user_id=user.id,
                permissions=restricted_permissions(),
                use_independent_chat_permissions=True,
            )
        except TelegramError:
            log.warning("Could not re-restrict user %s in %s after rejoin", user.id, chat_id)
        return

    me = await bot.get_me()
    if user.id == me.id:
        return
    try:
        await bot.restrict_chat_member(
            chat_id=chat_id,
            user_id=user.id,
            permissions=restricted_permissions(),
            use_independent_chat_permissions=True,
        )
    except TelegramError:
        log.exception("Failed to restrict new member %s in %s", user.id, chat_id)
        await kick_and_allow_rejoin(bot, chat_id, user.id)
        try:
            await bot.send_message(
                chat_id=chat_id,
                text=(
                    f"No he podido restringir a {user.mention_html()} para iniciar la verificación; "
                    "he intentado expulsarle. Comprueba que soy administrador y que puedo restringir "
                    "y expulsar miembros."
                ),
                parse_mode="HTML",
            )
        except TelegramError:
            log.exception("Could not post the restriction error in chat %s", chat_id)
        return

    add_pending(chat_id, user.id)
    if not me.username:
        log.error("The bot has no username; cannot create verification deep link")
        return
    start_payload = f"verify_{chat_id}_{user.id}"
    verify_url = f"https://t.me/{me.username}?start={start_payload}"
    keyboard = InlineKeyboardMarkup(
        [[InlineKeyboardButton("Verificar en privado", url=verify_url)]]
    )
    try:
        await bot.send_message(
            chat_id=chat_id,
            text=(
                f"¡Hola, {user.mention_html()}! Para poder escribir en el grupo, "
                "abre el bot y responde a la pregunta dentro de 2 minutos."
            ),
            parse_mode="HTML",
            reply_markup=keyboard,
        )
    except TelegramError:
        log.exception("Could not post verification prompt in %s", chat_id)


async def handle_new_members(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    chat = update.effective_chat
    if message is None or chat is None or chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        return
    for user in message.new_chat_members or []:
        await process_new_member(context.bot, chat.id, user)


async def handle_chat_member_update(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Fallback: detect a transition from non-member to member via chat_member."""
    change = update.chat_member
    if change is None:
        return
    old_status = change.old_chat_member.status
    new_member = change.new_chat_member
    is_member = getattr(new_member, "is_member", new_member.status == "member")
    was_out = old_status in ("left", "kicked")
    is_now_in = new_member.status == "member" or (new_member.status == "restricted" and is_member)
    if was_out and is_now_in:
        await process_new_member(context.bot, change.chat.id, new_member.user)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    message = update.effective_message
    if user is None or message is None:
        return

    if not context.args:
        await message.reply_text(
            "Para verificarte, vuelve al grupo y pulsa el botón «Verificar en privado»."
        )
        return

    match = re.fullmatch(r"verify_(-?\d+)_(\d+)", context.args[0])
    if not match:
        await message.reply_text("Enlace de verificación no válido. Pide uno nuevo en el grupo.")
        return
    chat_id, expected_user_id = int(match.group(1)), int(match.group(2))
    if user.id != expected_user_id:
        await message.reply_text("Este enlace de verificación pertenece a otro usuario.")
        return

    pending = get_pending(chat_id, user.id)
    if pending is None or int(pending["expires_at"]) <= int(time.time()):
        await message.reply_text("Tu verificación ha caducado. Vuelve a entrar en el grupo para intentarlo de nuevo.")
        return

    try:
        member = await context.bot.get_chat_member(chat_id=chat_id, user_id=user.id)
        is_member = getattr(member, "is_member", member.status not in ("left", "kicked"))
        if not is_member or member.status in ("left", "kicked"):
            await message.reply_text("Ya no figuras como miembro de ese grupo. Vuelve a entrar para intentarlo.")
            return
    except TelegramError as exc:
        log.warning("Could not check membership for %s in %s: %s", user.id, chat_id, exc)
        await message.reply_text("No he podido comprobar que sigues en el grupo. Prueba de nuevo desde el botón del grupo.")
        return

    set_session(user.id, chat_id)
    await message.reply_text(
        f"{QUESTION}\n\nResponde con las dos letras. Se aceptan mayúsculas o minúsculas. "
        "Tienes 3 intentos y el plazo de 2 minutos cuenta desde que entraste al grupo."
    )


async def handle_private_answer(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    message = update.effective_message
    if user is None or message is None or message.text is None:
        return
    chat_id = get_session(user.id)
    if chat_id is None:
        await message.reply_text("Para verificarte, pulsa «Verificar en privado» en el mensaje del grupo.")
        return

    pending = get_pending(chat_id, user.id)
    if pending is None:
        await message.reply_text("La verificación ya no está activa. Vuelve a entrar en el grupo para intentarlo.")
        return
    if int(pending["expires_at"]) <= int(time.time()):
        count, ban_succeeded, applied = await apply_failure_penalty(context.bot, chat_id, user.id)
        await message.reply_text(failure_notice(count, ban_succeeded) if applied else "La verificación ya había caducado o se había procesado.")
        return

    if message.text.strip().casefold() == ANSWER:
        try:
            await restore_group_permissions(context.bot, chat_id, user.id)
        except TelegramError as exc:
            log.exception("Could not restore permissions for %s in %s", user.id, chat_id)
            await message.reply_text(
                "La respuesta es correcta, pero no he podido habilitarte. "
                "Avísale a un administrador del grupo para que revise mis permisos."
            )
            return
        delete_pending(chat_id, user.id)
        await message.reply_text("¡Correcto! Ya puedes escribir en el grupo.")
        try:
            await context.bot.send_message(chat_id=chat_id, text="Verificación superada; ya puedes participar en el grupo.")
        except TelegramError:
            pass
        return

    attempts = record_wrong_answer(chat_id, user.id)
    if attempts is None:
        await message.reply_text("La verificación ya no está activa. Vuelve a entrar en el grupo para intentarlo.")
    elif attempts >= ATTEMPT_LIMIT:
        count, ban_succeeded, applied = await apply_failure_penalty(context.bot, chat_id, user.id)
        notice = failure_notice(count, ban_succeeded) if applied else "La verificación ya había caducado o se había procesado."
        await message.reply_text(notice)
    else:
        remaining = ATTEMPT_LIMIT - attempts
        await message.reply_text(f"Esa respuesta no es correcta. Te quedan {remaining} intentos.")


async def expiry_worker(application: Application) -> None:
    while True:
        await asyncio.sleep(EXPIRY_POLL_SECONDS)
        for chat_id, user_id in get_expired():
            # Re-read immediately in case the user passed the check at the same time.
            pending = get_pending(chat_id, user_id)
            if pending is None or int(pending["expires_at"]) > int(time.time()):
                continue
            count, ban_succeeded, applied = await apply_failure_penalty(application.bot, chat_id, user_id)
            if not applied:
                continue
            try:
                await application.bot.send_message(
                    chat_id=user_id,
                    text=f"Se agotó el plazo. {failure_notice(count, ban_succeeded)}",
                )
            except TelegramError:
                # Telegram bots cannot initiate a private chat before the user presses Start.
                pass


async def post_init(application: Application) -> None:
    init_db()
    await application.bot.set_my_commands([BotCommand("start", "Iniciar verificación")])
    application.bot_data["expiry_task"] = asyncio.create_task(expiry_worker(application))
    me = await application.bot.get_me()
    log.info("Bot started as @%s; database: %s", me.username, DB_PATH.resolve())


async def post_shutdown(application: Application) -> None:
    task = application.bot_data.get("expiry_task")
    if task:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


def main() -> None:
    if not BOT_TOKEN:
        raise SystemExit("Falta BOT_TOKEN. Copia .env.example a .env y añade el token de BotFather.")
    init_db()
    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )
    # Runs before the functional handlers and records whether Telegram sent a
    # new-member event or only a pending join request.
    app.add_handler(TypeHandler(Update, log_join_updates), group=-1)
    app.add_handler(CommandHandler("start", start, filters=filters.ChatType.PRIVATE))
    app.add_handler(
        MessageHandler(filters.StatusUpdate.NEW_CHAT_MEMBERS & filters.ChatType.GROUPS, handle_new_members)
    )
    # Backup signal for member joins. Telegram sends chat_member updates only
    # when the bot is an admin; the update type is enabled by ALL_TYPES above.
    app.add_handler(ChatMemberHandler(handle_chat_member_update, ChatMemberHandler.CHAT_MEMBER))
    app.add_handler(
        MessageHandler(filters.ChatType.PRIVATE & filters.TEXT & ~filters.COMMAND, handle_private_answer)
    )
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()

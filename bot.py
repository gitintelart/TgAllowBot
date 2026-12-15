#!/usr/bin/env python3
"""Telegram group verification bot. Python 3.10+, python-telegram-bot 22.x."""
from __future__ import annotations

import asyncio
import html
import logging
import os
import re
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from functools import wraps
from pathlib import Path

from dotenv import load_dotenv
from telegram import (
    BotCommand,
    BotCommandScopeChat,
    BotCommandScopeDefault,
    ChatPermissions,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Update,
)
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
DEFAULT_QUESTION = os.getenv(
    "VERIFICATION_QUESTION",
    "¿Cuáles son las dos iniciales de la banda criminal del Viruelo, que coinciden con las suyas propias?",
)
DEFAULT_ANSWER = os.getenv("VERIFICATION_ANSWER", "ps").strip().casefold()
ATTEMPT_LIMIT = 3
TIME_LIMIT_SECONDS = 2 * 60
EXPIRY_POLL_SECONDS = 5
FIRST_FAILURE_BAN_HOURS = 24
SUCCESS_NOTICE_SECONDS = 2 * 60
REPORT_LIMIT = 200
ANSWERS_LIMIT = 100
MAX_REPORT_DAYS = 3650
REPORT_MESSAGE_LIMIT = 3500
MAX_STORED_ANSWER_CHARS = 200

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
)
log = logging.getLogger("verification-bot")
# httpx logs full request URLs at INFO, and Telegram bot URLs contain the token.
# Suppress those logs so a fresh token is not written to journald.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)


def parse_admin_ids(raw: str) -> set[int]:
    ids: set[int] = set()
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        if re.fullmatch(r"-?\d+", part):
            ids.add(int(part))
        else:
            log.warning("ADMIN_USER_ID contiene un valor no numérico que se ignora: %r", part)
    return ids


ADMIN_IDS = parse_admin_ids(os.getenv("ADMIN_USER_ID", ""))


def is_admin(user_id: int | None) -> bool:
    return user_id is not None and user_id in ADMIN_IDS


def db_connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def ensure_column(conn: sqlite3.Connection, table: str, column: str, definition: str) -> None:
    columns = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
    if column not in columns:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def init_db() -> None:
    with db_connect() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS pending (
                chat_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                expires_at INTEGER NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                message_id INTEGER,
                PRIMARY KEY (chat_id, user_id)
            )
        """)
        ensure_column(conn, "pending", "message_id", "INTEGER")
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
        conn.execute("""
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                username TEXT,
                full_name TEXT,
                event_type TEXT NOT NULL,
                answer TEXT,
                correct INTEGER,
                detail TEXT,
                created_at INTEGER NOT NULL
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS events_created_idx ON events(created_at)")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS events_type_created_idx ON events(event_type, created_at)"
        )
        conn.execute("CREATE INDEX IF NOT EXISTS events_user_idx ON events(user_id, created_at)")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS config (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at INTEGER NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS scheduled_deletions (
                chat_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                delete_at INTEGER NOT NULL,
                PRIMARY KEY (chat_id, message_id)
            )
        """)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS scheduled_deletions_time_idx "
            "ON scheduled_deletions(delete_at)"
        )


def get_setting(key: str) -> str | None:
    with db_connect() as conn:
        row = conn.execute("SELECT value FROM config WHERE key=?", (key,)).fetchone()
        return row["value"] if row else None


def set_setting(key: str, value: str) -> None:
    with db_connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO config(key,value,updated_at) VALUES(?,?,?)",
            (key, value, int(time.time())),
        )


def current_question() -> str:
    stored = get_setting("question")
    return stored if stored else DEFAULT_QUESTION


def current_answer() -> str:
    stored = get_setting("answer")
    if stored is not None and stored.strip():
        return stored.strip().casefold()
    return DEFAULT_ANSWER


def record_event(
    chat_id: int,
    user_id: int,
    event_type: str,
    *,
    username: str | None = None,
    full_name: str | None = None,
    answer: str | None = None,
    correct: bool | int | None = None,
    detail: str | None = None,
) -> None:
    if answer is not None and len(answer) > MAX_STORED_ANSWER_CHARS:
        answer = answer[:MAX_STORED_ANSWER_CHARS]
    with db_connect() as conn:
        if username is None and full_name is None:
            previous = conn.execute(
                """
                SELECT username, full_name FROM events
                WHERE user_id=? AND chat_id=?
                  AND (username IS NOT NULL OR full_name IS NOT NULL)
                ORDER BY id DESC LIMIT 1
                """,
                (user_id, chat_id),
            ).fetchone()
            if previous is not None:
                username = previous["username"]
                full_name = previous["full_name"]
        conn.execute(
            """
            INSERT INTO events(
                chat_id,user_id,username,full_name,event_type,answer,correct,detail,created_at
            ) VALUES(?,?,?,?,?,?,?,?,?)
            """,
            (
                chat_id,
                user_id,
                username,
                full_name,
                event_type,
                answer,
                None if correct is None else int(correct),
                detail,
                int(time.time()),
            ),
        )


def add_pending(chat_id: int, user_id: int) -> None:
    with db_connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO pending(chat_id,user_id,expires_at,attempts,message_id) "
            "VALUES(?,?,?,0,NULL)",
            (chat_id, user_id, int(time.time()) + TIME_LIMIT_SECONDS),
        )
        conn.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))


def set_pending_message(chat_id: int, user_id: int, message_id: int) -> None:
    with db_connect() as conn:
        conn.execute(
            "UPDATE pending SET message_id=? WHERE chat_id=? AND user_id=?",
            (message_id, chat_id, user_id),
        )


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


def take_pending(chat_id: int, user_id: int) -> sqlite3.Row | None:
    """Atomically claim and remove a pending verification so expiry cannot penalize twice."""
    with db_connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM pending WHERE chat_id=? AND user_id=?", (chat_id, user_id)
        ).fetchone()
        if row is None:
            return None
        conn.execute("DELETE FROM pending WHERE chat_id=? AND user_id=?", (chat_id, user_id))
        conn.execute("DELETE FROM sessions WHERE user_id=? AND chat_id=?", (user_id, chat_id))
        return row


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


def schedule_message_deletion(chat_id: int, message_id: int, delete_at: int) -> None:
    with db_connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO scheduled_deletions(chat_id,message_id,delete_at) "
            "VALUES(?,?,?)",
            (chat_id, message_id, delete_at),
        )


def pop_due_deletions(now: int) -> list[tuple[int, int]]:
    with db_connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute(
            "SELECT chat_id, message_id FROM scheduled_deletions WHERE delete_at<=?", (now,)
        ).fetchall()
        if rows:
            conn.execute("DELETE FROM scheduled_deletions WHERE delete_at<=?", (now,))
        return [(int(row["chat_id"]), int(row["message_id"])) for row in rows]


async def delete_group_message(bot, chat_id: int, message_id: int | None) -> None:
    if not message_id:
        return
    try:
        await bot.delete_message(chat_id=chat_id, message_id=int(message_id))
    except TelegramError:
        log.debug(
            "No se pudo borrar el mensaje %s en el chat %s (puede que ya no exista)",
            message_id,
            chat_id,
        )


async def apply_failure_penalty(
    bot, chat_id: int, user_id: int, reason: str = "timeout"
) -> tuple[int, bool, bool]:
    """First violation: 24-hour ban. Further violation: permanent ban."""
    taken = take_pending(chat_id, user_id)
    if taken is None:
        return 0, False, False
    await delete_group_message(bot, chat_id, taken["message_id"])
    record_event(chat_id, user_id, "failure", detail=reason)
    violation_count = record_violation(chat_id, user_id)
    try:
        if violation_count == 1:
            until = datetime.now(timezone.utc) + timedelta(hours=FIRST_FAILURE_BAN_HOURS)
            await bot.ban_chat_member(chat_id=chat_id, user_id=user_id, until_date=until)
        else:
            await bot.ban_chat_member(chat_id=chat_id, user_id=user_id)
        ban_succeeded = True
    except TelegramError:
        log.exception(
            "Could not apply violation %s to user %s in chat %s", violation_count, user_id, chat_id
        )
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
    record_event(
        chat_id,
        user.id,
        "joined",
        username=user.username,
        full_name=user.full_name,
    )
    if not me.username:
        log.error("The bot has no username; cannot create verification deep link")
        return
    start_payload = f"verify_{chat_id}_{user.id}"
    verify_url = f"https://t.me/{me.username}?start={start_payload}"
    keyboard = InlineKeyboardMarkup(
        [[InlineKeyboardButton("Verificar en privado", url=verify_url)]]
    )
    try:
        sent = await bot.send_message(
            chat_id=chat_id,
            text=(
                f"¡Hola, {user.mention_html()}! Para poder escribir en el grupo, "
                f"abre el bot y responde a la pregunta dentro de {TIME_LIMIT_SECONDS // 60} minutos. "
                "Este mensaje se borrará automáticamente."
            ),
            parse_mode="HTML",
            reply_markup=keyboard,
        )
        if sent is not None:
            set_pending_message(chat_id, user.id, sent.message_id)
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

    if is_admin(user.id):
        await configure_commands(context.bot)

    if not context.args:
        text = "Para verificarte, vuelve al grupo y pulsa el botón «Verificar en privado»."
        if is_admin(user.id):
            text += "\n\nComo administrador, usa /panel para ver los comandos de administración."
        await message.reply_text(text)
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
        await message.reply_text(
            "Tu verificación ha caducado. Vuelve a entrar en el grupo para intentarlo de nuevo."
        )
        return

    try:
        member = await context.bot.get_chat_member(chat_id=chat_id, user_id=user.id)
        is_member = getattr(member, "is_member", member.status not in ("left", "kicked"))
        if not is_member or member.status in ("left", "kicked"):
            await message.reply_text(
                "Ya no figuras como miembro de ese grupo. Vuelve a entrar para intentarlo."
            )
            return
    except TelegramError as exc:
        log.warning("Could not check membership for %s in %s: %s", user.id, chat_id, exc)
        await message.reply_text(
            "No he podido comprobar que sigues en el grupo. Prueba de nuevo desde el botón del grupo."
        )
        return

    set_session(user.id, chat_id)
    record_event(
        chat_id,
        user.id,
        "started",
        username=user.username,
        full_name=user.full_name,
    )
    question = current_question()
    await message.reply_text(
        f"{question}\n\nResponde a la pregunta. Se ignoran mayúsculas, minúsculas y los espacios "
        f"al principio y al final. Tienes {ATTEMPT_LIMIT} intentos y el plazo de "
        f"{TIME_LIMIT_SECONDS // 60} minutos cuenta desde que entraste al grupo."
    )


def format_short_text(text: str, limit: int = 60) -> str:
    clean = " ".join(text.split())
    if len(clean) > limit:
        return html.escape(clean[: limit - 1]) + "…"
    return html.escape(clean)


def format_user(user_id: int, username: str | None, full_name: str | None) -> str:
    name = (full_name or "").strip()
    if not name and username:
        name = f"@{username}"
    if not name:
        name = str(user_id)
    label = html.escape(name)
    if username and f"@{username}".casefold() not in label.casefold():
        label = f"{label} (@{html.escape(username)})"
    return f'<a href="tg://user?id={int(user_id)}">{label}</a> <code>{int(user_id)}</code>'


def format_timestamp(ts: int) -> str:
    return datetime.fromtimestamp(int(ts)).strftime("%d/%m/%Y %H:%M")


def parse_days_argument(
    context: ContextTypes.DEFAULT_TYPE, default: int = 7
) -> tuple[int | None, str | None]:
    if not context.args:
        return default, None
    raw = context.args[0]
    try:
        days = int(raw)
    except ValueError:
        return None, "Indica el número de días con un número entero, por ejemplo: /intentaron 30"
    if days < 1 or days > MAX_REPORT_DAYS:
        return None, f"El número de días debe estar entre 1 y {MAX_REPORT_DAYS}."
    return days, None


def count_distinct_users(event_type: str, cutoff: int) -> int:
    with db_connect() as conn:
        row = conn.execute(
            "SELECT COUNT(DISTINCT user_id) AS n FROM events "
            "WHERE event_type=? AND created_at>=?",
            (event_type, cutoff),
        ).fetchone()
        return int(row["n"])


def count_events(event_type: str, cutoff: int) -> int:
    with db_connect() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM events WHERE event_type=? AND created_at>=?",
            (event_type, cutoff),
        ).fetchone()
        return int(row["n"])


def get_tried_users(cutoff: int, limit: int) -> list[sqlite3.Row]:
    with db_connect() as conn:
        return conn.execute(
            """
            SELECT g.user_id, g.event_count, g.first_ts, g.last_ts, e.username, e.full_name
            FROM (
                SELECT user_id, COUNT(*) AS event_count,
                       MIN(created_at) AS first_ts, MAX(created_at) AS last_ts,
                       MAX(id) AS last_id
                FROM events
                WHERE event_type='joined' AND created_at>=?
                GROUP BY user_id
            ) g
            JOIN events e ON e.id = g.last_id
            ORDER BY g.last_ts DESC
            LIMIT ?
            """,
            (cutoff, limit),
        ).fetchall()


def get_answered_users(cutoff: int, limit: int) -> list[sqlite3.Row]:
    with db_connect() as conn:
        return conn.execute(
            """
            SELECT g.user_id, g.event_count, g.first_ts, g.last_ts,
                   e.username, e.full_name, e.answer AS last_answer,
                   e.correct AS last_correct, e.detail AS last_detail
            FROM (
                SELECT user_id, COUNT(*) AS event_count,
                       MIN(created_at) AS first_ts, MAX(created_at) AS last_ts,
                       MAX(id) AS last_id
                FROM events
                WHERE event_type='answer' AND created_at>=?
                GROUP BY user_id
            ) g
            JOIN events e ON e.id = g.last_id
            ORDER BY g.last_ts DESC
            LIMIT ?
            """,
            (cutoff, limit),
        ).fetchall()


def get_succeeded_users(cutoff: int, limit: int) -> list[sqlite3.Row]:
    with db_connect() as conn:
        return conn.execute(
            """
            SELECT g.user_id, g.event_count, g.first_ts, g.last_ts, e.username, e.full_name
            FROM (
                SELECT user_id, COUNT(*) AS event_count,
                       MIN(created_at) AS first_ts, MAX(created_at) AS last_ts,
                       MAX(id) AS last_id
                FROM events
                WHERE event_type='success' AND created_at>=?
                GROUP BY user_id
            ) g
            JOIN events e ON e.id = g.last_id
            ORDER BY g.last_ts DESC
            LIMIT ?
            """,
            (cutoff, limit),
        ).fetchall()


def get_recent_answers(cutoff: int, limit: int) -> list[sqlite3.Row]:
    with db_connect() as conn:
        return conn.execute(
            """
            SELECT * FROM events
            WHERE event_type='answer' AND created_at>=?
            ORDER BY created_at DESC, id DESC
            LIMIT ?
            """,
            (cutoff, limit),
        ).fetchall()


async def send_report(message, header: str, lines: list[str], footer: str | None = None) -> None:
    if not lines:
        body = header + "\n\nNo hay registros en este periodo."
        if footer:
            body += "\n\n" + footer
        await message.reply_text(body, parse_mode="HTML")
        return
    chunks: list[str] = []
    current = header
    for line in lines:
        addition = "\n" + line
        if len(current) + len(addition) > REPORT_MESSAGE_LIMIT and current:
            chunks.append(current)
            current = line
        else:
            current += addition
    if footer:
        addition = "\n\n" + footer
        if len(current) + len(addition) > REPORT_MESSAGE_LIMIT:
            chunks.append(current)
            current = footer
        else:
            current += addition
    chunks.append(current)
    for chunk in chunks:
        await message.reply_text(chunk, parse_mode="HTML")


def admin_only(func):
    @wraps(func)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        user = update.effective_user
        message = update.effective_message
        if not is_admin(user.id if user else None):
            if user is not None:
                log.info(
                    "Intento de comando de administración por user_id=%s (no autorizado)",
                    user.id,
                )
            if message is not None:
                await message.reply_text("Este comando no está disponible.")
            return
        return await func(update, context)

    return wrapper


def admin_help_text() -> str:
    return (
        "<b>Panel de administración</b>\n\n"
        f"<b>Pregunta actual:</b>\n{html.escape(current_question())}\n\n"
        f"<b>Respuesta correcta:</b> <code>{html.escape(current_answer())}</code>\n\n"
        "<b>Configuración</b>\n"
        "/pregunta [texto] — cambiar la pregunta (sin texto, el bot te pedirá el nuevo texto)\n"
        "/respuesta [texto] — cambiar la respuesta correcta\n"
        "/config — ver la pregunta y la respuesta actuales\n"
        "/cancelar — cancelar una edición pendiente\n\n"
        "<b>Informes</b> (por defecto, últimos 7 días; admite días como argumento)\n"
        "/intentaron [días] — usuarios que intentaron entrar\n"
        "/respondieron [días] — usuarios que enviaron alguna respuesta\n"
        "/accedieron [días] — usuarios que superaron la verificación\n"
        "/respuestas [días] — respuestas enviadas al intentar entrar\n"
        "/estadisticas — totales de los últimos 7, 30 y 365 días"
    )


@admin_only
async def cmd_panel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(admin_help_text(), parse_mode="HTML")


@admin_only
async def cmd_config(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    question = current_question()
    answer = current_answer()
    question_source = "base de datos" if get_setting("question") else ".env"
    answer_source = "base de datos" if get_setting("answer") else ".env"
    await update.effective_message.reply_text(
        "<b>Configuración actual</b>\n\n"
        f"<b>Pregunta</b> (origen: {question_source}):\n{html.escape(question)}\n\n"
        f"<b>Respuesta correcta</b> (origen: {answer_source}): "
        f"<code>{html.escape(answer)}</code>",
        parse_mode="HTML",
    )


async def save_question(message, context: ContextTypes.DEFAULT_TYPE, raw: str) -> None:
    question = raw.strip()
    if not question:
        await message.reply_text(
            "La pregunta no puede estar vacía. Envía otro mensaje o usa /cancelar."
        )
        return
    set_setting("question", question)
    context.user_data.pop("admin_input", None)
    await message.reply_text(
        f"<b>Pregunta actualizada:</b>\n{html.escape(question)}",
        parse_mode="HTML",
    )


async def save_answer(message, context: ContextTypes.DEFAULT_TYPE, raw: str) -> None:
    answer = raw.strip().casefold()
    if not answer:
        await message.reply_text(
            "La respuesta no puede estar vacía. Envía otro mensaje o usa /cancelar."
        )
        return
    set_setting("answer", answer)
    context.user_data.pop("admin_input", None)
    await message.reply_text(
        f"<b>Respuesta correcta actualizada:</b> <code>{html.escape(answer)}</code>",
        parse_mode="HTML",
    )


async def apply_admin_input(
    update: Update, context: ContextTypes.DEFAULT_TYPE, kind: str, text: str
) -> None:
    message = update.effective_message
    if kind == "question":
        await save_question(message, context, text)
    else:
        await save_answer(message, context, text)


@admin_only
async def cmd_question(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    if context.args:
        context.user_data.pop("admin_input", None)
        await save_question(message, context, " ".join(context.args))
        return
    context.user_data["admin_input"] = "question"
    await message.reply_text(
        "Envía ahora un mensaje con la nueva pregunta. Puede tener varias líneas. "
        "Para cancelar, usa /cancelar."
    )


@admin_only
async def cmd_answer(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    if context.args:
        context.user_data.pop("admin_input", None)
        await save_answer(message, context, " ".join(context.args))
        return
    context.user_data["admin_input"] = "answer"
    await message.reply_text(
        "Envía ahora un mensaje con la nueva respuesta correcta. "
        "Se ignorarán mayúsculas y espacios al principio y al final. "
        "Para cancelar, usa /cancelar."
    )


@admin_only
async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if context.user_data.pop("admin_input", None) is not None:
        await update.effective_message.reply_text("Edición cancelada.")
    else:
        await update.effective_message.reply_text("No hay ninguna edición pendiente.")


@admin_only
async def cmd_tried(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    days, error = parse_days_argument(context)
    if error:
        await message.reply_text(error)
        return
    assert days is not None
    cutoff = int(time.time()) - days * 86400
    total = count_distinct_users("joined", cutoff)
    rows = get_tried_users(cutoff, REPORT_LIMIT)
    header = (
        f"<b>Usuarios que intentaron entrar</b> — últimos {days} días: <b>{total}</b>"
    )
    lines = []
    for index, row in enumerate(rows, 1):
        count = int(row["event_count"])
        entries = f"{count} entrada" + ("s" if count != 1 else "")
        lines.append(
            f"{index}. {format_user(int(row['user_id']), row['username'], row['full_name'])}"
            f" — última: {format_timestamp(int(row['last_ts']))} ({entries})"
        )
    footer = None
    if total > len(rows):
        footer = f"Mostrando los {len(rows)} registros más recientes de {total}."
    await send_report(message, header, lines, footer)


@admin_only
async def cmd_answered(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    days, error = parse_days_argument(context)
    if error:
        await message.reply_text(error)
        return
    assert days is not None
    cutoff = int(time.time()) - days * 86400
    total = count_distinct_users("answer", cutoff)
    rows = get_answered_users(cutoff, REPORT_LIMIT)
    header = (
        f"<b>Usuarios que enviaron una respuesta</b> — últimos {days} días: <b>{total}</b>"
    )
    lines = []
    for index, row in enumerate(rows, 1):
        count = int(row["event_count"])
        last_answer = format_short_text(row["last_answer"] or "", 40)
        if row["last_detail"] == "expired":
            status = "fuera de plazo"
        elif row["last_correct"]:
            status = "correcta"
        else:
            status = "incorrecta"
        lines.append(
            f"{index}. {format_user(int(row['user_id']), row['username'], row['full_name'])}"
            f" — {count} respuesta" + ("s" if count != 1 else "")
            + f"; última: «{last_answer}» ({status}) — {format_timestamp(int(row['last_ts']))}"
        )
    footer = None
    if total > len(rows):
        footer = f"Mostrando los {len(rows)} registros más recientes de {total}."
    await send_report(message, header, lines, footer)


@admin_only
async def cmd_succeeded(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    days, error = parse_days_argument(context)
    if error:
        await message.reply_text(error)
        return
    assert days is not None
    cutoff = int(time.time()) - days * 86400
    total = count_distinct_users("success", cutoff)
    rows = get_succeeded_users(cutoff, REPORT_LIMIT)
    header = (
        f"<b>Usuarios que superaron la verificación</b> — últimos {days} días: <b>{total}</b>"
    )
    lines = []
    for index, row in enumerate(rows, 1):
        lines.append(
            f"{index}. {format_user(int(row['user_id']), row['username'], row['full_name'])}"
            f" — {format_timestamp(int(row['last_ts']))}"
        )
    footer = None
    if total > len(rows):
        footer = f"Mostrando los {len(rows)} registros más recientes de {total}."
    await send_report(message, header, lines, footer)


@admin_only
async def cmd_answers(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    days, error = parse_days_argument(context)
    if error:
        await message.reply_text(error)
        return
    assert days is not None
    cutoff = int(time.time()) - days * 86400
    total = count_events("answer", cutoff)
    rows = get_recent_answers(cutoff, ANSWERS_LIMIT)
    header = (
        f"<b>Respuestas enviadas al intentar entrar</b> — últimos {days} días: <b>{total}</b>"
    )
    lines = []
    for row in rows:
        if row["detail"] == "expired":
            status = "⌛ fuera de plazo"
        elif row["correct"]:
            status = "✅ correcta"
        else:
            status = "❌ incorrecta"
        answer = format_short_text(row["answer"] or "", 80)
        lines.append(
            f"{format_timestamp(int(row['created_at']))} — "
            f"{format_user(int(row['user_id']), row['username'], row['full_name'])}"
            f" — «{answer}» — {status}"
        )
    footer = None
    if total > len(rows):
        footer = f"Mostrando las {len(rows)} respuestas más recientes de {total}."
    await send_report(message, header, lines, footer)


@admin_only
async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    now = int(time.time())
    blocks = [
        "<b>Estadísticas de verificación</b>",
        "Usuarios únicos por periodo (el periodo cuenta desde ahora hacia atrás).",
    ]
    for label, days in (("Últimos 7 días", 7), ("Últimos 30 días", 30), ("Últimos 365 días", 365)):
        cutoff = now - days * 86400
        tried = count_distinct_users("joined", cutoff)
        answered = count_distinct_users("answer", cutoff)
        succeeded = count_distinct_users("success", cutoff)
        failed = count_distinct_users("failure", cutoff)
        blocks.append(
            f"\n<b>{label}</b>\n"
            f"• Intentaron entrar: {tried}\n"
            f"• Enviaron alguna respuesta: {answered}\n"
            f"• Superaron la verificación: {succeeded}\n"
            f"• Fallaron (bloqueados): {failed}"
        )
    await message.reply_text("\n".join(blocks), parse_mode="HTML")


async def handle_private_answer(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    message = update.effective_message
    if user is None or message is None or message.text is None:
        return

    if is_admin(user.id):
        pending_admin_input = context.user_data.get("admin_input")
        if pending_admin_input in ("question", "answer"):
            await apply_admin_input(update, context, pending_admin_input, message.text)
            return

    chat_id = get_session(user.id)
    if chat_id is None:
        await message.reply_text(
            "Para verificarte, pulsa «Verificar en privado» en el mensaje del grupo."
        )
        return

    pending = get_pending(chat_id, user.id)
    if pending is None:
        await message.reply_text(
            "La verificación ya no está activa. Vuelve a entrar en el grupo para intentarlo."
        )
        return

    is_correct = message.text.strip().casefold() == current_answer()
    if int(pending["expires_at"]) <= int(time.time()):
        record_event(
            chat_id,
            user.id,
            "answer",
            username=user.username,
            full_name=user.full_name,
            answer=message.text,
            correct=is_correct,
            detail="expired",
        )
        count, ban_succeeded, applied = await apply_failure_penalty(
            context.bot, chat_id, user.id, reason="timeout"
        )
        await message.reply_text(
            failure_notice(count, ban_succeeded)
            if applied
            else "La verificación ya había caducado o se había procesado."
        )
        return

    if is_correct:
        record_event(
            chat_id,
            user.id,
            "answer",
            username=user.username,
            full_name=user.full_name,
            answer=message.text,
            correct=1,
        )
        try:
            await restore_group_permissions(context.bot, chat_id, user.id)
        except TelegramError:
            log.exception("Could not restore permissions for %s in %s", user.id, chat_id)
            await message.reply_text(
                "La respuesta es correcta, pero no he podido habilitarte. "
                "Avísale a un administrador del grupo para que revise mis permisos."
            )
            return
        await delete_group_message(context.bot, chat_id, pending["message_id"])
        delete_pending(chat_id, user.id)
        record_event(
            chat_id,
            user.id,
            "success",
            username=user.username,
            full_name=user.full_name,
        )
        await message.reply_text("¡Correcto! Ya puedes escribir en el grupo.")
        try:
            sent = await context.bot.send_message(
                chat_id=chat_id, text="Verificación superada; ya puedes participar en el grupo."
            )
            if sent is not None:
                schedule_message_deletion(
                    chat_id, sent.message_id, int(time.time()) + SUCCESS_NOTICE_SECONDS
                )
        except TelegramError:
            pass
        return

    attempts = record_wrong_answer(chat_id, user.id)
    if attempts is None:
        await message.reply_text(
            "La verificación ya no está activa. Vuelve a entrar en el grupo para intentarlo."
        )
        return
    record_event(
        chat_id,
        user.id,
        "answer",
        username=user.username,
        full_name=user.full_name,
        answer=message.text,
        correct=0,
    )
    if attempts >= ATTEMPT_LIMIT:
        count, ban_succeeded, applied = await apply_failure_penalty(
            context.bot, chat_id, user.id, reason="attempt_limit"
        )
        notice = (
            failure_notice(count, ban_succeeded)
            if applied
            else "La verificación ya había caducado o se había procesado."
        )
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
            count, ban_succeeded, applied = await apply_failure_penalty(
                application.bot, chat_id, user_id, reason="timeout"
            )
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
        for chat_id, message_id in pop_due_deletions(int(time.time())):
            await delete_group_message(application.bot, chat_id, message_id)


DEFAULT_COMMANDS = [BotCommand("start", "Iniciar verificación")]
ADMIN_COMMANDS = [
    BotCommand("start", "Iniciar verificación"),
    BotCommand("panel", "Panel de administración"),
    BotCommand("pregunta", "Cambiar la pregunta de verificación"),
    BotCommand("respuesta", "Cambiar la respuesta correcta"),
    BotCommand("config", "Ver la pregunta y la respuesta actuales"),
    BotCommand("intentaron", "Usuarios que intentaron entrar (7 días)"),
    BotCommand("respondieron", "Usuarios que enviaron una respuesta"),
    BotCommand("accedieron", "Usuarios que superaron la verificación"),
    BotCommand("estadisticas", "Resumen de 7, 30 y 365 días"),
    BotCommand("respuestas", "Respuestas enviadas al intentar entrar"),
    BotCommand("cancelar", "Cancelar la edición pendiente"),
]


async def configure_commands(bot) -> None:
    try:
        await bot.set_my_commands(DEFAULT_COMMANDS, scope=BotCommandScopeDefault())
    except TelegramError:
        log.exception("No se pudieron registrar los comandos por defecto")
    for admin_id in sorted(ADMIN_IDS):
        try:
            await bot.set_my_commands(
                ADMIN_COMMANDS, scope=BotCommandScopeChat(chat_id=admin_id)
            )
        except TelegramError as exc:
            log.warning(
                "No se pudieron registrar los comandos de administración para %s: %s",
                admin_id,
                exc,
            )


async def post_init(application: Application) -> None:
    init_db()
    await configure_commands(application.bot)
    if not ADMIN_IDS:
        log.warning(
            "ADMIN_USER_ID no está configurado: los comandos de administración quedan desactivados"
        )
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
    admin_commands = {
        "panel": cmd_panel,
        "pregunta": cmd_question,
        "respuesta": cmd_answer,
        "config": cmd_config,
        "intentaron": cmd_tried,
        "respondieron": cmd_answered,
        "accedieron": cmd_succeeded,
        "estadisticas": cmd_stats,
        "respuestas": cmd_answers,
        "cancelar": cmd_cancel,
    }
    for command, callback in admin_commands.items():
        app.add_handler(CommandHandler(command, callback, filters=filters.ChatType.PRIVATE))
    app.add_handler(
        MessageHandler(
            filters.StatusUpdate.NEW_CHAT_MEMBERS & filters.ChatType.GROUPS, handle_new_members
        )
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

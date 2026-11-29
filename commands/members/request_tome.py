import asyncio
import sqlite3
import uuid
from contextlib import closing
from datetime import UTC, datetime, timedelta

import aiohttp
import discord
from discord import app_commands

from commands.members.get_uniform import get_minecraft_username_from_discord
from utils import errors
from utils.api_fetcher import extract_guild_members
from utils.paths import DB_DIR

CITIZEN_ROLE_ID = 554889169705500672
QUEUE_CHANNEL_ID = 815678688116867092
QUEUE_THREAD_ID = 1450163595923947663
APPROVE_EMOJI_ID = 820858331811020833
DB_PATH = DB_DIR / "tome_requests.db"
GUILD_PREFIX = "ESI"
GUILD_MEMBERSHIP_DAYS = 7
REMINDER_INTERVAL = 2 * 24 * 60 * 60
REMINDER_LIMIT = 4
REMINDER_CHECK_INTERVAL = 5 * 60

APPROVAL_NAMES = {
    "accept", "accepted", "approve", "approved", "approval",
    "check", "checkmark", "check_mark", "green_check", "green_checkmark",
    "green_check_mark", "checkmark_green", "check_mark_green", "green_tick",
    "tick", "tickmark", "tick_mark", "white_check_mark",
    "yes", "done", "thumbsup", "thumbs_up",
}
APPROVAL_UNICODE = {"✅", "✔", "☑", "✓", "🗸", "👍"}
LISTENERS_ATTR = "_tome_request_listeners"
STARTUP_TASK_ATTR = "_tome_request_startup_task"
REMINDER_TASK_ATTR = "_tome_request_reminder_task"
LOCK_ATTR = "_tome_request_lock"


def _init_db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(DB_PATH)) as conn, conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS tome_requests ("
            "user_id INTEGER PRIMARY KEY, username TEXT NOT NULL, "
            "nonce TEXT NOT NULL UNIQUE, message_id INTEGER UNIQUE, "
            "created_at REAL, reminder_slot INTEGER NOT NULL DEFAULT 0, last_reminded_at REAL)"
        )
        columns = {row[1] for row in conn.execute("PRAGMA table_info(tome_requests)")}
        for name, definition in (
            ("created_at", "REAL"),
            ("reminder_slot", "INTEGER NOT NULL DEFAULT 0"),
            ("last_reminded_at", "REAL"),
        ):
            if name not in columns:
                conn.execute(f"ALTER TABLE tome_requests ADD COLUMN {name} {definition}")
        for (message_id,) in conn.execute(
            "SELECT message_id FROM tome_requests WHERE created_at IS NULL AND message_id IS NOT NULL"
        ).fetchall():
            conn.execute(
                "UPDATE tome_requests SET created_at = ? WHERE message_id = ?",
                (discord.utils.snowflake_time(message_id).timestamp(), message_id),
            )


def _reserve_request(user_id, username, nonce):
    with closing(sqlite3.connect(DB_PATH)) as conn, conn:
        cursor = conn.execute(
            "INSERT OR IGNORE INTO tome_requests (user_id, username, nonce, created_at) "
            "VALUES (?, ?, ?, ?)",
            (user_id, username, nonce, datetime.now(UTC).timestamp()),
        )
        return cursor.rowcount == 1


def _save_message_id(user_id, message_id):
    with closing(sqlite3.connect(DB_PATH)) as conn, conn:
        conn.execute(
            "UPDATE tome_requests SET message_id = ?, created_at = COALESCE(created_at, ?) "
            "WHERE user_id = ?",
            (message_id, discord.utils.snowflake_time(message_id).timestamp(), user_id),
        )


def _save_message_from_event(nonce, username, message_id):
    with closing(sqlite3.connect(DB_PATH)) as conn, conn:
        conn.execute(
            "UPDATE tome_requests SET message_id = ?, created_at = COALESCE(created_at, ?) "
            "WHERE nonce = ? AND username = ? AND message_id IS NULL",
            (message_id, discord.utils.snowflake_time(message_id).timestamp(), nonce, username),
        )


def _remove_unsent_request(user_id):
    with closing(sqlite3.connect(DB_PATH)) as conn, conn:
        conn.execute(
            "DELETE FROM tome_requests WHERE user_id = ? AND message_id IS NULL",
            (user_id,),
        )


def _approve_request(message_id):
    with closing(sqlite3.connect(DB_PATH)) as conn, conn:
        conn.execute("DELETE FROM tome_requests WHERE message_id = ?", (message_id,))


def _pending_message_ids():
    with closing(sqlite3.connect(DB_PATH)) as conn:
        return [
            row[0] for row in conn.execute(
                "SELECT message_id FROM tome_requests WHERE message_id IS NOT NULL"
            )
        ]


def _reminder_slot(request, now):
    _, _, created_at, last_slot, last_reminded_at = request
    if created_at is None:
        return None
    age = now - created_at
    if age < REMINDER_INTERVAL or age > REMINDER_INTERVAL * REMINDER_LIMIT + REMINDER_CHECK_INTERVAL:
        return None
    slot = min(int(age // REMINDER_INTERVAL), REMINDER_LIMIT)
    if slot <= last_slot:
        return None
    if last_reminded_at is not None and now - last_reminded_at < REMINDER_INTERVAL - REMINDER_CHECK_INTERVAL:
        return None
    return slot


def _reminder_requests(message_id=None):
    with closing(sqlite3.connect(DB_PATH)) as conn:
        query = (
            "SELECT message_id, username, created_at, reminder_slot, last_reminded_at "
            "FROM tome_requests WHERE message_id IS NOT NULL"
        )
        if message_id is not None:
            return conn.execute(query + " AND message_id = ?", (message_id,)).fetchone()
        return conn.execute(query).fetchall()


def _save_reminder(message_id, slot, now):
    with closing(sqlite3.connect(DB_PATH)) as conn, conn:
        conn.execute(
            "UPDATE tome_requests SET reminder_slot = ?, last_reminded_at = ? WHERE message_id = ?",
            (slot, now, message_id),
        )


def _is_approval(emoji):
    emoji_id = getattr(emoji, "id", None)
    name = emoji if isinstance(emoji, str) else getattr(emoji, "name", "")
    if emoji_id is not None:
        return emoji_id == APPROVE_EMOJI_ID or (name or "").lower() in APPROVAL_NAMES
    name = (name or "").replace("\ufe0f", "")
    if name.startswith("👍") and len(name) == 2 and "\U0001f3fb" <= name[1] <= "\U0001f3ff":
        name = "👍"
    return name in APPROVAL_UNICODE


async def _message_is_approved(message):
    for reaction in message.reactions:
        if _is_approval(reaction.emoji):
            async for user in reaction.users(limit=None):
                if not user.bot:
                    return True
    return False


async def _get_queue_thread(bot):
    thread = bot.get_channel(QUEUE_THREAD_ID)
    if thread is None:
        thread = await bot.fetch_channel(QUEUE_THREAD_ID)
    if not isinstance(thread, discord.Thread) or thread.parent_id != QUEUE_CHANNEL_ID:
        raise ValueError("Tome Queue is not a thread in the expected channel")
    return thread


async def _get_guild_joined_at(bot, username):
    guild_data = await bot.wynncraft_api.request(f"guild/prefix/{GUILD_PREFIX}")
    if (
        not isinstance(guild_data, dict)
        or guild_data.get("error")
        or not isinstance(guild_data.get("members"), dict)
    ):
        raise ValueError("Guild data is unavailable")

    member = next(
        (
            member for member in extract_guild_members(guild_data)
            if isinstance(member.get("username"), str)
            and member["username"].casefold() == username.casefold()
        ),
        None,
    )
    if member is None:
        return None

    joined = member.get("joined")
    if not isinstance(joined, str):
        raise TypeError("Guild join date is unavailable")
    joined_at = datetime.fromisoformat(joined)
    if joined_at.utcoffset() is None:
        raise ValueError("Guild join date has no timezone")
    return joined_at


async def _run_reminder_check(bot, request_lock, now=None):
    now = datetime.now(UTC).timestamp() if now is None else now
    try:
        due = [request for request in _reminder_requests() if _reminder_slot(request, now)]
        if not due:
            return
        thread = await _get_queue_thread(bot)
    except (sqlite3.Error, aiohttp.ClientError, discord.HTTPException, OSError, ValueError) as exc:
        print(f"[TOME] Failed to check reminders: {exc}")
        return

    for message_id, _, _, _, _ in due:
        try:
            async with request_lock:
                request = _reminder_requests(message_id)
                slot = _reminder_slot(request, now) if request else None
                if slot is None:
                    continue
                message = await thread.fetch_message(message_id)
                if await _message_is_approved(message):
                    _approve_request(message_id)
                    continue
                username = discord.utils.escape_markdown(request[1])
                await thread.send(
                    f"Reminder: please give **{username}** a tome and react to the original request "
                    "once it has been given.",
                    reference=message,
                    mention_author=False,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                _save_reminder(message_id, slot, now)
        except (sqlite3.Error, aiohttp.ClientError, discord.HTTPException, OSError) as exc:
            print(f"[TOME] Failed to send reminder for message {message_id}: {exc}")


def teardown(bot):
    for name, listener in getattr(bot, LISTENERS_ATTR, []):
        bot.remove_listener(listener, name)
    setattr(bot, LISTENERS_ATTR, [])
    for attr in (STARTUP_TASK_ATTR, REMINDER_TASK_ATTR):
        task = getattr(bot, attr, None)
        if task is not None and not task.done():
            task.cancel()
        setattr(bot, attr, None)


def setup(bot):
    _init_db()
    teardown(bot)
    request_lock = getattr(bot, LOCK_ATTR, None)
    if request_lock is None:
        request_lock = asyncio.Lock()
        setattr(bot, LOCK_ATTR, request_lock)
    reconcile_lock = asyncio.Lock()

    @bot.tree.command(name="request_tome", description="Request a tome")
    @app_commands.guild_only()
    async def request_tome(interaction: discord.Interaction):
        if not interaction.guild or not any(
            role.id == CITIZEN_ROLE_ID for role in getattr(interaction.user, "roles", ())
        ):
            await errors.NO_PERMISSION.send(interaction)
            return

        username = get_minecraft_username_from_discord(interaction.user.id)
        if not isinstance(username, str) or not username.strip():
            await errors.NO_LINKED_ACCOUNT.send(interaction)
            return
        username = username.strip()
        await interaction.response.defer(ephemeral=True)

        try:
            joined_at = await _get_guild_joined_at(bot, username)
        except (aiohttp.ClientError, OSError, TypeError, ValueError) as exc:
            print(f"[TOME] Failed to check guild membership for {username}: {exc}")
            await errors.API_ERROR.send(interaction)
            return

        if joined_at is None:
            await errors.send_custom_error(
                interaction, "Not in Guild",
                f"`{username}` is not currently in the guild in-game.",
            )
            return

        eligible_at = joined_at + timedelta(days=GUILD_MEMBERSHIP_DAYS)
        if datetime.now(UTC) < eligible_at:
            await errors.send_custom_error(
                interaction, "Tome Not Available",
                "You must be in the guild in-game for at least 7 days before requesting a tome. "
                f"You can request one {discord.utils.format_dt(eligible_at, 'R')}.",
                include_support=False,
            )
            return

        try:
            thread = await _get_queue_thread(bot)
            if thread.guild.id != interaction.guild.id:
                raise ValueError("Tome Queue is in a different server")
        except (aiohttp.ClientError, discord.HTTPException, OSError, ValueError) as exc:
            print(f"[TOME] Failed to find queue thread: {exc}")
            await errors.send_custom_error(
                interaction, "Queue Unavailable", "The tome queue is currently unavailable."
            )
            return

        async with request_lock:
            nonce = uuid.uuid4().hex[:24]
            try:
                reserved = _reserve_request(interaction.user.id, username, nonce)
            except sqlite3.Error as exc:
                print(f"[TOME] Failed to reserve request: {exc}")
                await errors.DATABASE_ERROR.send(interaction)
                return

            if not reserved:
                await errors.send_custom_error(
                    interaction, "Request Pending",
                    "You already have a tome request waiting for approval.",
                )
                return

            try:
                message = await thread.send(
                    username, nonce=nonce, allowed_mentions=discord.AllowedMentions.none()
                )
            except discord.HTTPException as exc:
                if 400 <= exc.status < 500 and exc.status != 408:
                    _remove_unsent_request(interaction.user.id)
                    detail = "The bot could not post your request. Please try again later."
                else:
                    detail = "The request could not be confirmed. Contact support before trying again."
                print(f"[TOME] Failed to send request for {interaction.user.id}: {exc}")
                await errors.send_custom_error(
                    interaction, "Request Failed", detail,
                )
                return
            except (aiohttp.ClientError, OSError) as exc:
                print(f"[TOME] Request delivery is uncertain for {interaction.user.id}: {exc}")
                await errors.send_custom_error(
                    interaction, "Request Unconfirmed",
                    "The request could not be confirmed. Contact support before trying again.",
                )
                return

            try:
                _save_message_id(interaction.user.id, message.id)
            except sqlite3.Error as exc:
                print(f"[TOME] Failed to save message {message.id} for {interaction.user.id}: {exc}")
                await errors.DATABASE_ERROR.send(interaction)
                return

        await interaction.followup.send("Your tome request has been added to the queue.", ephemeral=True)

    async def on_message(message: discord.Message):
        if message.channel.id != QUEUE_THREAD_ID or message.author.id != bot.user.id or message.nonce is None:
            return
        async with request_lock:
            try:
                _save_message_from_event(str(message.nonce), message.content, message.id)
            except sqlite3.Error as exc:
                print(f"[TOME] Failed to save message {message.id} from gateway event: {exc}")

    async def on_raw_reaction_add(payload: discord.RawReactionActionEvent):
        if payload.channel_id != QUEUE_THREAD_ID or not _is_approval(payload.emoji):
            return
        if payload.user_id == bot.user.id or (payload.member and payload.member.bot):
            return
        async with request_lock:
            try:
                _approve_request(payload.message_id)
            except sqlite3.Error as exc:
                print(f"[TOME] Failed to approve request: {exc}")

    async def reconcile_requests():
        async with reconcile_lock:
            try:
                message_ids = _pending_message_ids()
                if not message_ids:
                    return
                thread = await _get_queue_thread(bot)
            except (sqlite3.Error, aiohttp.ClientError, discord.HTTPException, OSError, ValueError) as exc:
                print(f"[TOME] Failed to reconcile requests: {exc}")
                return

            for message_id in message_ids:
                try:
                    message = await thread.fetch_message(message_id)
                    if await _message_is_approved(message):
                        async with request_lock:
                            _approve_request(message_id)
                except (sqlite3.Error, aiohttp.ClientError, discord.HTTPException, OSError) as exc:
                    print(f"[TOME] Failed to reconcile message {message_id}: {exc}")

    async def on_ready():
        await reconcile_requests()

    async def reconcile_when_ready():
        await bot.wait_until_ready()
        await reconcile_requests()

    async def reminder_loop():
        await bot.wait_until_ready()
        while True:
            await _run_reminder_check(bot, request_lock)
            await asyncio.sleep(REMINDER_CHECK_INTERVAL)

    bot.add_listener(on_message, "on_message")
    bot.add_listener(on_raw_reaction_add, "on_raw_reaction_add")
    bot.add_listener(on_ready, "on_ready")
    setattr(bot, LISTENERS_ATTR, [
        ("on_message", on_message),
        ("on_raw_reaction_add", on_raw_reaction_add),
        ("on_ready", on_ready),
    ])
    setattr(bot, STARTUP_TASK_ATTR, asyncio.create_task(reconcile_when_ready()))
    setattr(bot, REMINDER_TASK_ATTR, asyncio.create_task(reminder_loop()))

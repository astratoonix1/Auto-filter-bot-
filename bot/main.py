"""
Advanced Telegram Auto Filter Bot - main entry point.

What this bot does, in plain words
----------------------------------
1. It watches your *source channels*.  Every file posted there (video, audio,
   document, photo ...) is saved in a small SQLite index.
2. People type a name in private chat or in a group.  The bot searches the
   index, shows colorful buttons, and delivers the chosen file.
3. If nothing matches, the bot says "I did not catch this file", tries to
   suggest a corrected spelling, and lets the user send a request to the admins.

File layout
-----------
config.py     all settings read from environment variables
database.py   every SQL query (SQLite + FTS5 full text search)
utils.py      text normalising, media extraction, spell suggestions, rate limit
keyboards.py  colored inline keyboards (blue / green / red)
main.py       this file: Telegram handlers and background jobs

Handler order matters in aiogram: the FIRST handler whose filters match an
update wins.  That is why specific handlers (commands, admin forwards) are
registered before the generic "any text is a search" handlers.
"""

from __future__ import annotations

import asyncio
import html
import json
import re
import logging
import math
import time
import uuid
from typing import Dict, List, Optional, Set

from aiogram import BaseMiddleware, Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatType, ParseMode
from aiogram.exceptions import (
    TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter,
)
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    BotCommand, BotCommandScopeChat, BotCommandScopeDefault, CallbackQuery,
    ChatMemberUpdated, ErrorEvent, InlineQuery, InlineQueryResultArticle,
    InputTextMessageContent, Message, ReactionTypeEmoji,
)

from . import keyboards as kb
from .config import load_config
from .database import AsyncAdapter, Database
from .tmdb import TMDBClient, build_caption, cache_key, detect_quality, dumps, parse_title
from .utils import (
    FILE_ICONS, FILTER_LABELS, RateLimiter, extract_media, human_size, shorten,
    suggest_query, tokenize,
)

cfg = load_config()
logging.basicConfig(
    level=getattr(logging, cfg.log_level, logging.INFO),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("autofilter")

kb.configure(cfg.color_dots)
# Storage engine: MongoDB when MONGO_URI is set (data survives redeploys on
# hosts without a persistent disk), otherwise a local SQLite file.  Both offer
# the same async methods, so the rest of this file does not care which one runs.
if cfg.mongo_uri:
    from .mongo_database import MongoDatabase
    db = MongoDatabase(cfg.mongo_uri, cfg.mongo_db_name)
else:
    db = AsyncAdapter(Database(cfg.database_path))

# HTML is the default parse mode, so every dynamic text below is escaped with
# ``esc`` before it is placed inside a message.
bot = Bot(
    cfg.bot_token,
    default=DefaultBotProperties(parse_mode=ParseMode.HTML, link_preview_is_disabled=True),
)
dp = Dispatcher()

tmdb = TMDBClient(cfg.tmdb_api_key, cfg.tmdb_language) if cfg.tmdb_api_key else None
limiter = RateLimiter(cfg.rate_limit_count, cfg.rate_limit_window)
BOT_USERNAME = ""                              # Filled in at start-up.
pending_broadcasts: Dict[str, dict] = {}       # Waiting for admin confirmation.
background_tasks: Set[asyncio.Task] = set()    # Keeps task references alive.
join_link_cache: Dict[str, tuple] = {}         # channel -> (title, invite url)
request_cooldown: Dict[int, float] = {}        # user -> time of last request
vocab_cache = {"time": 0.0, "words": [], "set": set()}


def esc(value) -> str:
    """HTML-escape any value so it is safe inside a message."""
    return html.escape(str(value or ""))


async def notify_admins(text: str) -> None:
    """Send a private message to every admin (errors are ignored)."""
    for admin_id in cfg.admin_ids:
        try:
            await bot.send_message(admin_id, text)
        except Exception:
            pass                                      # Admin never pressed /start.


last_update = {"time": 0.0, "ok": None, "error": ""}   # Result of the latest poster post.
last_error_notice = {"time": 0.0}                       # Throttle for error alerts.


def is_admin(user_id: Optional[int]) -> bool:
    return user_id is not None and user_id in cfg.admin_ids


# Magic-filter used by every admin-only handler.  When a non-admin sends an
# admin command the handler simply does not match, so the command is ignored.
ADMIN = F.from_user.id.in_(cfg.admin_ids)


# ==========================================================================
# Middleware: tracking users/groups and blocking banned users
# ==========================================================================

class GateMiddleware(BaseMiddleware):
    """
    Runs before every message and button press.

    * Saves the user (and the group) so broadcasts and statistics work.
    * Silently drops updates from banned users (admins are never banned).
    """

    async def __call__(self, handler, event, data):
        user = getattr(event, "from_user", None)
        if user and not user.is_bot:
            if await db.is_banned(user.id) and not is_admin(user.id):
                if isinstance(event, CallbackQuery):
                    await event.answer("🚫 You are banned from using this bot.", show_alert=True)
                return None
            await db.upsert_user(user.id, user.first_name, user.username)
        chat = event.chat if isinstance(event, Message) else (
            event.message.chat if isinstance(event, CallbackQuery) and event.message else None)
        if chat and chat.type in (ChatType.GROUP, ChatType.SUPERGROUP):
            await db.upsert_chat(chat.id, chat.title or "", chat.type)
        return await handler(event, data)


dp.message.outer_middleware(GateMiddleware())
dp.callback_query.outer_middleware(GateMiddleware())


# ==========================================================================
# Small helpers
# ==========================================================================

def spawn(coro) -> None:
    """Run a coroutine in the background and keep a reference to it."""
    task = asyncio.create_task(coro)
    background_tasks.add(task)
    task.add_done_callback(background_tasks.discard)


async def safe_edit(call: CallbackQuery, text: str, markup=None) -> None:
    """Edit the message under a button, ignoring 'message is not modified'."""
    try:
        await call.message.edit_text(text, reply_markup=markup)
    except TelegramBadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            raise


def is_group(message: Message) -> bool:
    return message.chat.type in (ChatType.GROUP, ChatType.SUPERGROUP)


async def schedule_delete(chat_id: int, message_id: int, seconds: int) -> None:
    """Ask the background job to delete a message later."""
    if seconds > 0:
        await db.schedule_delete(chat_id, message_id, seconds)


async def is_group_admin(chat_id: int, user_id: int) -> bool:
    if is_admin(user_id):
        return True
    try:
        member = await bot.get_chat_member(chat_id, user_id)
        return member.status in ("creator", "administrator")
    except Exception:
        return False


# ==========================================================================
# Force subscription
# ==========================================================================

async def missing_subscriptions(user_id: int) -> List[str]:
    """Return the required channels the user has not joined yet."""
    if not cfg.force_sub_channels or is_admin(user_id):
        return []
    missing = []
    for channel in cfg.force_sub_channels:
        target = int(channel) if channel.lstrip("-").isdigit() else channel
        try:
            member = await bot.get_chat_member(target, user_id)
            joined = member.status not in ("left", "kicked")
            if member.status == "restricted":
                joined = bool(getattr(member, "is_member", True))
            if not joined:
                missing.append(channel)
        except TelegramBadRequest as exc:
            # "user not found" / "participant" errors mean "not a member".
            log.warning("Force-sub check for %s: %s", channel, exc)
            missing.append(channel)
        except Exception:
            # Most likely the bot is not an admin of that channel.  We do not
            # lock everybody out because of an operator mistake; we log it.
            log.exception("Force-sub check failed for %s (is the bot an admin there?)", channel)
    return missing


async def join_link(channel: str) -> tuple:
    """Return ``(title, url)`` for a channel, caching the result."""
    if channel in join_link_cache:
        return join_link_cache[channel]
    title, url = channel, ""
    try:
        target = int(channel) if channel.lstrip("-").isdigit() else channel
        chat = await bot.get_chat(target)
        title = chat.title or channel
        if chat.username:
            url = f"https://t.me/{chat.username}"
        else:
            url = await bot.export_chat_invite_link(chat.id)
    except Exception:
        log.exception("Could not build a join link for %s", channel)
        if channel.startswith("@"):
            url = f"https://t.me/{channel[1:]}"
    join_link_cache[channel] = (title, url or "https://t.me")
    return join_link_cache[channel]


async def ask_to_join(chat_id: int, missing: List[str], retry_id: int = 0) -> None:
    links = [await join_link(c) for c in missing]
    await bot.send_message(
        chat_id,
        "🔒 <b>Please join our channel first</b>\n\n"
        "To use this bot you must join the channel(s) below. After joining, "
        "press the green button and I will continue.",
        reply_markup=kb.sub_keyboard(links, retry_id),
    )


# ==========================================================================
# File delivery
# ==========================================================================

async def deliver(user_id: int, row) -> str:
    """
    Copy one indexed file to a user.

    Returns "ok", "missing" (source post was deleted), "forbidden" (the bot
    may not write to the user / read the channel) or "error".
    """
    # Free users get "protected" files (no forwarding / saving) unless disabled;
    # premium members only get protection when PROTECT_CONTENT=true for everybody.
    protect = cfg.protect_content or (cfg.protect_free and not await db.is_premium(user_id)
                                      and not is_admin(user_id))
    caption = None
    if cfg.custom_caption and row["file_type"] != "video_note":
        caption = (cfg.custom_caption
                   .replace("{file_name}", esc(row["file_name"]))
                   .replace("{size}", human_size(row["file_size"])))[:1024]
    try:
        sent = await bot.copy_message(
            chat_id=user_id, from_chat_id=row["chat_id"], message_id=row["message_id"],
            caption=caption, protect_content=True if protect else None,
        )
    except TelegramForbiddenError:
        return "forbidden"
    except TelegramRetryAfter as exc:
        await asyncio.sleep(exc.retry_after)
        return "error"
    except TelegramBadRequest as exc:
        text = str(exc).lower()
        if "message to copy not found" in text or "message_id_invalid" in text:
            # The post was removed from the channel.  Clean the dead record.
            await db.delete_file(row["id"])
            return "missing"
        log.warning("copy_message failed for record %s: %s", row["id"], exc)
        return "error"

    await db.bump_download(row["id"])
    # Premium members keep their files; everybody else gets the auto-delete timer.
    if cfg.auto_delete_minutes and not await db.is_premium(user_id):
        minutes = cfg.auto_delete_minutes
        await schedule_delete(user_id, sent.message_id, minutes * 60)
        notice = await bot.send_message(
            user_id,
            f"⏳ <b>This file will be deleted in {minutes} minute(s).</b>\n"
            "Forward it to your Saved Messages or download it now.",
        )
        await schedule_delete(user_id, notice.message_id, minutes * 60)
    return "ok"


async def deliver_with_checks(user_id: int, record_id: int) -> str:
    """Subscription check + delivery.  Returns a short status code."""
    missing = await missing_subscriptions(user_id)
    if missing:
        await ask_to_join(user_id, missing, record_id)
        return "join"
    row = await db.get_file(record_id)
    if not row:
        return "missing"
    # ---- Premium lock: this is the ONLY place where files are released, and
    # every route (button, deep link, "I joined" re-check) passes through it.
    if not (is_admin(user_id) or await db.is_premium(user_id)):
        if cfg.premium_only:
            return "premium"
        if cfg.free_daily_limit and await db.daily_count(user_id) >= cfg.free_daily_limit:
            return "limit"
    status = await deliver(user_id, row)
    if status == "ok":
        await db.bump_daily(user_id)
    return status


STATUS_TEXT = {
    "missing": "⚠️ This file was removed from the source channel.",
    "forbidden": "⚠️ I could not send the file. Please press /start in my private chat and try again.",
    "error": "⚠️ Something went wrong while sending this file. Please try again later.",
    "premium": f"💎 Files are for <b>premium members</b> only.\nContact {cfg.premium_contact} to upgrade.",
    "limit": f"⏳ Your free daily limit ({cfg.free_daily_limit} files) is over.\n"
             f"Come back tomorrow or contact {cfg.premium_contact} for premium (unlimited).",
}


# ==========================================================================
# Search and result rendering
# ==========================================================================

async def render_page(token: str, page: int, group: bool):
    """
    Build ``(text, keyboard, total)`` for one page of a search.

    Returns ``None`` when the token has expired.
    """
    srow = await db.get_search(token)
    if not srow:
        return None
    tokens = tokenize(srow["query"])
    size = cfg.page_size
    rows, total = await db.search(tokens, srow["ftype"], size, max(0, page) * size)
    pages = max(1, math.ceil(total / size))
    page = min(max(0, page), pages - 1)
    if total and not rows:                       # Page index was too high.
        rows, total = await db.search(tokens, srow["ftype"], size, page * size)

    label = FILTER_LABELS.get(srow["ftype"], "All files")
    text = (
        f"🔎 <b>Results for:</b> <i>{esc(srow['query'])}</i>\n"
        f"📦 <b>{total}</b> file(s) found • Page <b>{page + 1}/{pages}</b>\n"
        f"🎛 Filter: <b>{label}</b>"
    )
    if not total:
        text += "\n\n🙈 No files of this type match your search. Pick another filter below."
    if group and cfg.results_delete_minutes:
        text += f"\n🧹 <i>This list disappears in {cfg.results_delete_minutes} minute(s).</i>"
    markup = kb.results_keyboard(rows, token, page, pages, srow["ftype"], group, BOT_USERNAME)
    return text, markup, total


async def get_vocabulary():
    """Word list for spelling suggestions, refreshed every five minutes."""
    if time.time() - vocab_cache["time"] > 300:
        words = await db.vocabulary()
        vocab_cache.update(time=time.time(), words=words, set=set(words))
    return vocab_cache["words"], vocab_cache["set"]


async def send_not_found(message: Message, query: str, tokens: List[str], token: str) -> None:
    """The friendly "I did not catch this file" answer."""
    await db.record_missed(" ".join(tokens), message.from_user.id)

    # Try to fix typos, and only offer the fix when it really finds files.
    suggestion_token, suggestion_text = None, ""
    words, word_set = await get_vocabulary()
    fixed = await asyncio.to_thread(suggest_query, tokens, words, word_set)
    if fixed:
        _, total = await db.search(fixed, "all", 1, 0)
        if total:
            suggestion_text = " ".join(fixed)
            suggestion_token = await db.create_search(message.from_user.id, suggestion_text, "all")

    text = (
        "❌ <b>I did not catch this file</b>\n\n"
        f"I searched for <code>{esc(shorten(query, 80))}</code> but nothing in my index matches.\n\n"
        "💡 <b>Tips</b>\n"
        "• Check the spelling of the name.\n"
        "• Use fewer words - for example only the main title.\n"
        "• Do not add words like <i>download</i>, <i>full</i> or <i>please</i>.\n"
        "• You can press <b>Request this file</b> and the admins will see it."
    )
    sent = await message.reply(
        text, reply_markup=kb.not_found_keyboard(token, suggestion_token, suggestion_text))
    if is_group(message):
        await schedule_delete(sent.chat.id, sent.message_id, cfg.not_found_delete_seconds)


async def perform_search(message: Message, query: str) -> None:
    """Shared by /search, private text, and group auto-filter."""
    user = message.from_user
    group = is_group(message)
    tokens = tokenize(query)
    if not tokens or len(" ".join(tokens)) < 2:
        if not group:
            await message.reply("✏️ Please type at least <b>2 letters</b> to search.")
        return
    if not limiter.allow(user.id):
        if not group:
            await message.reply("⏳ You are searching too fast. Please wait a few seconds.")
        return

    await db.bump("searches")
    token = await db.create_search(user.id, " ".join(tokens), "all")
    rendered = await render_page(token, 0, group)
    if rendered is None or rendered[2] == 0:
        if group and not cfg.group_not_found_reply:
            return
        await send_not_found(message, query, tokens, token)
        return

    text, markup, _ = rendered
    sent = await message.reply(text, reply_markup=markup)
    if group:
        await schedule_delete(sent.chat.id, sent.message_id, cfg.results_delete_minutes * 60)


# ==========================================================================
# User commands
# ==========================================================================

def help_text(admin: bool) -> str:
    text = (
        "📖 <b>How to use this bot</b>\n\n"
        "1️⃣ Send me the <b>name</b> of what you are looking for.\n"
        "2️⃣ Press a colored button to receive the file.\n"
        "3️⃣ Use the filter buttons to show only videos, audio, documents or photos.\n\n"
        "<b>Commands</b>\n"
        "/search <i>name</i> - search the index\n"
        "/popular - most downloaded files\n"
        "/about - about this bot\n"
        "/id - show your Telegram ID\n"
        "/ping - check that I am alive\n\n"
        "<b>In groups</b>\n"
        "Just write a name and I will answer. Group admins can use "
        "<code>/autofilter on</code> or <code>/autofilter off</code>."
    )
    if cfg.inline_enabled:
        text += "\n\n<b>Inline mode</b>\nType <code>@" + esc(BOT_USERNAME) + " name</code> in any chat."
    if admin:
        text += "\n\n🛠 Admins: open /admin for the control panel."
    return text


def start_text(user) -> str:
    # ``replace`` (instead of ``format``) so a stray "{" in the text never crashes.
    return cfg.start_message.replace("{mention}", user.mention_html())


@dp.message(F.chat.type == ChatType.PRIVATE, ADMIN,
            F.forward_origin.type == "channel")
async def admin_forward_indexer(message: Message) -> None:
    """
    Old files can be indexed by forwarding them to the bot (admins only).

    The Bot API cannot read channel history, but a forwarded message tells us
    the original channel and message id, which is all we need to copy it later.
    """
    origin = message.forward_origin
    info = extract_media(message)
    emoji = "👀"
    if info:
        status, _ = await db.upsert_file(origin.chat.id, origin.message_id, info, message.caption or "")
        emoji = "👍" if status in ("added", "updated") else "👌"
    try:
        await message.react([ReactionTypeEmoji(emoji=emoji)])
    except Exception:
        await message.reply("✅ Indexed." if emoji == "👍" else "ℹ️ Skipped (duplicate or no media).")


@dp.message(CommandStart())
async def start_cmd(message: Message, command: CommandObject) -> None:
    arg = (command.args or "").strip()
    if arg.startswith("file_") and arg[5:].isdigit() and message.chat.type == ChatType.PRIVATE:
        status = await deliver_with_checks(message.from_user.id, int(arg[5:]))
        if status in STATUS_TEXT:
            await message.answer(STATUS_TEXT[status])
        return
    await message.answer(start_text(message.from_user),
                         reply_markup=kb.start_keyboard(cfg.inline_enabled))


@dp.message(Command("help"))
async def help_cmd(message: Message) -> None:
    await message.answer(help_text(is_admin(message.from_user.id)), reply_markup=kb.back_keyboard())


@dp.message(Command("about"))
async def about_cmd(message: Message) -> None:
    await message.answer(f"ℹ️ <b>About</b>\n\n{esc(cfg.about_text)}", reply_markup=kb.back_keyboard())


@dp.message(Command("ping"))
async def ping_cmd(message: Message) -> None:
    started = time.perf_counter()
    sent = await message.answer("🏓 Pinging…")
    ms = (time.perf_counter() - started) * 1000
    await sent.edit_text(f"🏓 <b>Pong!</b> I am online.\n⚡ Response time: <b>{ms:.0f} ms</b>")


@dp.message(Command("id"))
async def id_cmd(message: Message) -> None:
    await message.answer(
        f"🆔 Your user ID: <code>{message.from_user.id}</code>\n"
        f"💬 Chat ID: <code>{message.chat.id}</code>")


@dp.message(Command("search"))
async def search_cmd(message: Message, command: CommandObject) -> None:
    query = (command.args or "").strip()
    if not query:
        await message.reply("Usage: <code>/search movie name</code>")
        return
    await perform_search(message, query)


@dp.message(Command("popular"))
async def popular_cmd(message: Message) -> None:
    rows = await db.popular(10)
    if not rows:
        await message.answer("🔥 No downloads yet - be the first!")
        return
    await message.answer("🔥 <b>Most downloaded files</b>",
                         reply_markup=kb.popular_keyboard(rows, BOT_USERNAME, is_group(message)))


@dp.message(Command("autofilter"))
async def autofilter_cmd(message: Message, command: CommandObject) -> None:
    if not is_group(message):
        await message.answer("This command works inside groups.")
        return
    if not await is_group_admin(message.chat.id, message.from_user.id):
        await message.reply("🚫 Only group admins can change this.")
        return
    arg = (command.args or "").strip().lower()
    if arg not in ("on", "off"):
        state = "ON ✅" if await db.chat_autofilter(message.chat.id) else "OFF ⛔"
        await message.reply(f"Auto filter is <b>{state}</b>.\nUse <code>/autofilter on</code> or <code>off</code>.")
        return
    await db.set_chat_autofilter(message.chat.id, arg == "on")
    await message.reply("✅ Auto filter is now <b>ON</b>." if arg == "on" else "⛔ Auto filter is now <b>OFF</b>.")


# ==========================================================================
# Admin commands
# ==========================================================================

async def stats_text() -> str:
    s = await db.stats()
    types = "\n".join(f"   {FILE_ICONS.get(k, '📁')} {k}: <b>{v}</b>" for k, v in s["by_type"].items()) or "   -"
    return (
        "📊 <b>Bot statistics</b>\n\n"
        f"📁 Files indexed: <b>{s['files']}</b>\n{types}\n"
        f"📥 Total deliveries: <b>{s['downloads']}</b>\n"
        f"🔎 Total searches: <b>{s['searches']}</b>\n"
        f"🕵️ Different missed searches: <b>{s['missed']}</b>\n\n"
        f"👤 Active users: <b>{s['users']}</b>  (blocked bot: {s['blocked']}, banned: {s['banned']})\n"
        f"👥 Groups: <b>{s['groups']}</b>\n"
        f"📺 Source channels: <b>{s['channels']}</b>\n"
        f"⚙️ Database: <b>{s['engine']}</b>"
    )


async def missed_text() -> str:
    rows = await db.top_missed(15)
    if not rows:
        return "🕵️ No missed searches yet."
    lines = [f"{i}. <code>{esc(r['query'])}</code> - {r['hits']}x" for i, r in enumerate(rows, 1)]
    return "🕵️ <b>Most wanted files that I could not find</b>\n\n" + "\n".join(lines)


async def channels_text() -> str:
    rows = await db.source_channels()
    if not rows:
        return ("📺 No source channels registered.\nI index <b>every</b> channel where I am an admin.\n"
                "Register channels with <code>/add_channel -100...</code> to limit indexing.")
    return "📺 <b>Source channels</b>\n" + "\n".join(
        f"• {esc(r['title'])} - <code>{r['chat_id']}</code>" for r in rows)


ADMIN_HELP = (
    "🛠 <b>Admin commands</b>\n\n"
    "/admin - control panel\n"
    "/stats - statistics\n"
    "/missed - searches that found nothing\n"
    "/add_channel <i>-100id</i> - register a source channel\n"
    "/remove_channel <i>-100id</i>\n"
    "/channels - list source channels\n"
    "/delete_file <i>record_id</i> - remove one record\n"
    "/ban <i>user_id reason</i> (or reply) and /unban <i>user_id</i>\n"
    "/kick - reply to a user in a group to remove them (they can rejoin)\n"
    "/addpremium <i>user_id days</i> - give or extend premium\n"
    "/removepremium <i>user_id</i> and /premiumlist\n"
    "/broadcast <i>[users|groups|all] text</i> - or reply to a message with /broadcast\n"
    "/diagnose - checks channels, TMDB, inline and group settings\n"
    "/testupdate - sends a sample poster post to the update channel\n"
    "/announce <i>name or id</i> - post a poster update for an indexed file\n"
    "/index - how indexing works\n\n"
    "📥 <b>Index old files:</b> forward them from the channel to me in private chat."
)

BROADCAST_HELP = (
    "📣 <b>Broadcast</b>\n\n"
    "<code>/broadcast Hello everyone</code> - text to all users and groups\n"
    "<code>/broadcast users Hello</code> - only users\n"
    "<code>/broadcast groups Hello</code> - only groups\n"
    "Reply to any message (photo, video, formatted text) with <code>/broadcast</code> "
    "to copy that exact message.\n\nYou always get a confirmation button first."
)


@dp.message(Command("admin"), ADMIN)
async def admin_cmd(message: Message) -> None:
    await message.answer("🛠 <b>Admin panel</b>", reply_markup=kb.admin_keyboard())


@dp.message(Command("stats"), ADMIN)
async def stats_cmd(message: Message) -> None:
    await message.answer(await stats_text())


@dp.message(Command("missed"), ADMIN)
async def missed_cmd(message: Message) -> None:
    await message.answer(await missed_text())


@dp.message(Command("channels"), ADMIN)
async def channels_cmd(message: Message) -> None:
    await message.answer(await channels_text())


@dp.message(Command("index"), ADMIN)
async def index_cmd(message: Message) -> None:
    await message.answer(
        f"📚 Indexed records: <b>{(await db.stats())['files']}</b>\n\n"
        "• New posts in your source channels are indexed automatically (edits too).\n"
        "• The Bot API cannot read old channel history, so to add <b>old</b> files "
        "<b>forward</b> them from the channel to me in private chat. I react with 👍 for every file.\n"
        "• Duplicates (same file) are skipped automatically.\n"
        "• Dead links (deleted posts) are removed the first time somebody requests them.")


@dp.message(Command("add_channel"), ADMIN)
async def add_channel_cmd(message: Message, command: CommandObject) -> None:
    try:
        channel_id = int((command.args or "").strip())
        chat = await bot.get_chat(channel_id)
        me = await bot.get_chat_member(channel_id, bot.id)
        await db.add_source_channel(channel_id, chat.title or str(channel_id), message.from_user.id)
        warning = "" if me.status == "administrator" else (
            "\n⚠️ I am <b>not an administrator</b> there yet - I cannot see new posts until you promote me.")
        await message.answer(f"✅ Added source channel: <b>{esc(chat.title)}</b>{warning}")
    except ValueError:
        await message.answer("Usage: <code>/add_channel -1001234567890</code>")
    except Exception as exc:
        await message.answer(f"❌ Could not add the channel. Use its numeric ID and make me an admin there.\n<code>{esc(exc)}</code>")


@dp.message(Command("remove_channel"), ADMIN)
async def remove_channel_cmd(message: Message, command: CommandObject) -> None:
    try:
        removed = await db.remove_source_channel(int((command.args or "").strip()))
        await message.answer("✅ Channel removed." if removed else "ℹ️ That channel was not registered.")
    except ValueError:
        await message.answer("Usage: <code>/remove_channel -1001234567890</code>")


@dp.message(Command("delete_file"), ADMIN)
async def delete_file_cmd(message: Message, command: CommandObject) -> None:
    try:
        removed = await db.delete_file(int((command.args or "").strip()))
        await message.answer("✅ Record deleted." if removed else "ℹ️ Record not found.")
    except ValueError:
        await message.answer("Usage: <code>/delete_file RECORD_ID</code>")


@dp.message(Command("ban"), ADMIN)
async def ban_cmd(message: Message, command: CommandObject) -> None:
    user_id = target_user(message, command)
    if user_id is None or is_admin(user_id):
        await message.answer("Usage: <code>/ban USER_ID reason</code> or reply to the user with /ban")
        return
    parts = (command.args or "").split(maxsplit=1)
    reason = "" if message.reply_to_message else (parts[1] if len(parts) > 1 else "")
    await db.set_banned(user_id, True, reason or (command.args or ""))
    await message.answer(f"🚫 User <code>{user_id}</code> is blocked from the bot.")


@dp.message(Command("unban"), ADMIN)
async def unban_cmd(message: Message, command: CommandObject) -> None:
    user_id = target_user(message, command)
    if user_id is None:
        await message.answer("Usage: <code>/unban USER_ID</code> or reply to the user with /unban")
        return
    await db.set_banned(user_id, False)
    await message.answer(f"✅ User <code>{user_id}</code> is unblocked.")


# ---- Premium, kick, ban by reply -------------------------------------------

def fmt_date(ts: int) -> str:
    return time.strftime("%d %b %Y", time.gmtime(ts))


def target_user(message: Message, command: CommandObject) -> Optional[int]:
    """User id from a replied message or from the first command argument."""
    if message.reply_to_message and message.reply_to_message.from_user:
        return message.reply_to_message.from_user.id
    first = (command.args or "").split(maxsplit=1)
    return int(first[0]) if first and first[0].lstrip("-").isdigit() else None


@dp.message(Command("myplan"))
async def myplan_cmd(message: Message) -> None:
    until = await db.premium_until(message.from_user.id)
    if until:
        left = max(1, (until - int(time.time())) // 86400)
        await message.answer(f"💎 <b>Premium active</b>\nExpires: <b>{fmt_date(until)}</b> ({left} day(s) left)")
    else:
        await message.answer("🆓 You are on the <b>free plan</b>. Ask the admins about premium.")


@dp.message(Command("addpremium"), ADMIN)
async def addpremium_cmd(message: Message, command: CommandObject) -> None:
    parts = (command.args or "").split()
    days_text = parts[-1] if parts else ""
    user_id = target_user(message, command)
    if user_id is None or not days_text.isdigit() or int(days_text) <= 0 or (
            not message.reply_to_message and len(parts) < 2):
        await message.answer("Usage: <code>/addpremium USER_ID DAYS</code> (or reply with <code>/addpremium DAYS</code>)")
        return
    until = await db.add_premium(user_id, min(int(days_text), 3650))
    await message.answer(f"💎 Premium for <code>{user_id}</code> until <b>{fmt_date(until)}</b>.")
    try:
        await bot.send_message(user_id, f"💎 <b>Premium activated!</b> Valid until <b>{fmt_date(until)}</b>.")
    except Exception:
        pass                                            # The user has not started the bot.


@dp.message(Command("removepremium"), ADMIN)
async def removepremium_cmd(message: Message, command: CommandObject) -> None:
    user_id = target_user(message, command)
    if user_id is None:
        await message.answer("Usage: <code>/removepremium USER_ID</code>")
        return
    await db.remove_premium(user_id)
    await message.answer(f"✅ Premium removed from <code>{user_id}</code>.")


@dp.message(Command("premiumlist"), ADMIN)
async def premiumlist_cmd(message: Message) -> None:
    rows = await db.premium_users()
    if not rows:
        await message.answer("💎 No active premium users.")
        return
    lines = [f"• {esc(r['first_name'] or r['username'] or '-')} <code>{r['user_id']}</code> - until {fmt_date(r['premium_until'])}"
             for r in rows[:50]]
    await message.answer(f"💎 <b>Premium users ({len(rows)})</b>\n" + "\n".join(lines))


@dp.message(Command("kick"), ADMIN)
async def kick_cmd(message: Message, command: CommandObject) -> None:
    """Remove a member from this group.  Ban + unban lets them join again."""
    if not is_group(message):
        await message.answer("Use /kick inside a group (reply to the user, or give a user id).")
        return
    user_id = target_user(message, command)
    if user_id is None or is_admin(user_id):
        await message.answer("Reply to a user's message or use <code>/kick USER_ID</code>.")
        return
    try:
        await bot.ban_chat_member(message.chat.id, user_id)
        await bot.unban_chat_member(message.chat.id, user_id, only_if_banned=True)
        await message.answer(f"👢 User <code>{user_id}</code> was kicked.")
    except Exception as exc:
        await message.answer(f"❌ Could not kick (does the bot have the ban right?)\n<code>{esc(exc)}</code>")


# ---- Diagnostics and manual announcements -----------------------------------

async def check_channel(chat_id: int, need_post: bool = False) -> str:
    """One line describing whether the bot can work in a channel."""
    try:
        chat = await bot.get_chat(chat_id)
        member = await bot.get_chat_member(chat_id, bot.id)
    except Exception as exc:
        return f"❌ <code>{chat_id}</code> - cannot access it: <code>{esc(shorten(str(exc), 120))}</code>"
    name = esc(chat.title or chat_id)
    if member.status != "administrator":
        return f"❌ <b>{name}</b> - the bot is <b>not an admin</b> there"
    if need_post and not getattr(member, "can_post_messages", False):
        return f"❌ <b>{name}</b> - the bot is admin but has no <b>Post messages</b> right"
    return f"✅ <b>{name}</b>"


@dp.message(Command("diagnose"), ADMIN)
async def diagnose_cmd(message: Message) -> None:
    """A checklist that explains why something is not working."""
    me = await bot.get_me()
    stats = await db.stats()
    lines = ["🩺 <b>Diagnosis</b>", "",
             f"💾 Database: <b>{stats['engine']}</b> - files indexed: <b>{stats['files']}</b>"]
    lines.append("👥 Group search: " + (
        "✅ privacy mode is OFF" if me.can_read_all_group_messages else
        "❌ privacy mode is ON. BotFather → /setprivacy → Disable, then remove and re-add the bot to the group"))
    lines.append("⚡ Inline mode: " + (
        "✅ enabled" if me.supports_inline_queries else "❌ disabled. BotFather → /setinline"))

    sources = [r["chat_id"] for r in await db.source_channels()]
    lines += ["", "📺 <b>Source channels</b>"]
    if not sources:
        lines.append("⚠️ none registered (put the id in SOURCE_CHANNELS or use /add_channel)")
    for chat_id in sources:
        lines.append(await check_channel(chat_id))
    lines += ["", "📣 <b>Update channel</b>"]
    if not cfg.update_channel_id:
        lines.append("⚠️ UPDATE_CHANNEL_ID is not set - no poster posts will be made")
    else:
        lines.append(await check_channel(cfg.update_channel_id, need_post=True))
        if cfg.update_channel_id in sources:
            lines.append("❌ The update channel is ALSO a source channel. Remove it from SOURCE_CHANNELS.")
    lines += ["", "🎞 <b>TMDB</b>"]
    if not tmdb:
        lines.append("⚠️ TMDB_API_KEY is not set - posts will have no poster")
    else:
        movie = await tmdb.find_movie("Inception", 2010)
        lines.append(f"✅ working (found: {esc(movie['title'])})" if movie
                     else f"❌ failed: <code>{esc(tmdb.last_error or 'no result')}</code>")
    if last_update["ok"] is not None:
        when = time.strftime("%H:%M:%S UTC", time.gmtime(last_update["time"]))
        lines += ["", f"🕒 Last poster post ({when}): " + (
            "✅ sent" if last_update["ok"] else f"❌ <code>{esc(shorten(last_update['error'], 200))}</code>")]
    lines += ["", "ℹ️ A poster post is made only for <b>new</b> files posted in a source channel. "
                  "Files indexed by forwarding, or that were already indexed (duplicates), are not announced - "
                  "use /announce for those."]
    await message.answer("\n".join(lines))


@dp.message(Command("testupdate"), ADMIN)
async def testupdate_cmd(message: Message) -> None:
    """Send a sample poster post to the update channel and show the exact result."""
    if not cfg.update_channel_id:
        await message.answer("❌ UPDATE_CHANNEL_ID is not set in your .env")
        return
    sample = {"file_name": "Inception.2010.1080p.BluRay.mkv", "file_size": 2 * 1024 ** 3,
              "file_type": "video", "mime_type": "video/mp4"}
    error = await post_update(0, sample)
    await message.answer("✅ Test post sent to the update channel (its Get File button is only a sample)."
                         if not error else f"❌ Test failed:\n<code>{esc(shorten(error, 400))}</code>\n\nRun /diagnose.")


@dp.message(Command("announce"), ADMIN)
async def announce_cmd(message: Message, command: CommandObject) -> None:
    """Post a poster update for a file that is already indexed: /announce name or id."""
    arg = (command.args or "").strip()
    if not arg:
        await message.answer("Usage: <code>/announce movie name</code> or <code>/announce RECORD_ID</code>")
        return
    if not cfg.update_channel_id:
        await message.answer("❌ UPDATE_CHANNEL_ID is not set in your .env")
        return
    if arg.isdigit():
        row = await db.get_file(int(arg))
    else:
        rows, _ = await db.search(tokenize(arg), "all", 1, 0)
        row = rows[0] if rows else None
    if not row:
        await message.answer("❌ I did not catch this file in the index.")
        return
    error = await post_update(row["id"], {"file_name": row["file_name"], "file_size": row["file_size"]})
    await message.answer(f"✅ Posted: <code>{esc(row['file_name'])}</code>" if not error
                         else f"❌ Failed:\n<code>{esc(shorten(error, 400))}</code>")


# ---- Broadcast ------------------------------------------------------------

@dp.message(Command("broadcast"), ADMIN)
async def broadcast_cmd(message: Message, command: CommandObject) -> None:
    args = (command.args or "").strip()
    audience = "all"
    first, _, rest = args.partition(" ")
    if first.lower() in ("users", "groups", "all"):
        audience, args = first.lower(), rest.strip()

    if message.reply_to_message:
        payload = {"kind": "copy", "chat": message.reply_to_message.chat.id,
                   "mid": message.reply_to_message.message_id}
        preview = "the replied message"
    elif args:
        payload = {"kind": "text", "text": args}
        preview = f"<blockquote>{esc(shorten(args, 300))}</blockquote>"
    else:
        await message.answer(BROADCAST_HELP)
        return

    targets = await db.broadcast_targets(audience)
    bid = uuid.uuid4().hex[:8]
    pending_broadcasts[bid] = {"admin": message.from_user.id, "audience": audience, **payload}
    await message.answer(
        f"📣 <b>Confirm broadcast</b>\nAudience: <b>{audience}</b> ({len(targets)} targets)\n"
        f"Content: {preview}", reply_markup=kb.broadcast_keyboard(bid))


async def run_broadcast(bid: str, job: dict, status_message: Message) -> None:
    """Send the broadcast slowly enough to respect Telegram's flood limits."""
    targets = await db.broadcast_targets(job["audience"])
    sent = failed = 0
    for index, target in enumerate(targets, 1):
        for attempt in range(2):                       # One retry after a flood wait.
            try:
                if job["kind"] == "copy":
                    await bot.copy_message(target, job["chat"], job["mid"])
                else:
                    await bot.send_message(target, job["text"], parse_mode=None)
                sent += 1
                break
            except TelegramRetryAfter as exc:
                await asyncio.sleep(exc.retry_after + 1)
            except TelegramForbiddenError:
                await db.mark_inactive(target)               # Blocked the bot / kicked it.
                failed += 1
                break
            except Exception as exc:
                failed += 1
                if "chat not found" in str(exc).lower():
                    await db.mark_inactive(target)
                break
        await asyncio.sleep(0.05)                      # About 20 messages per second.
        if index % 100 == 0:
            try:
                await status_message.edit_text(f"📣 Broadcasting… {index}/{len(targets)}")
            except Exception:
                pass
    await bot.send_message(
        job["admin"],
        f"📣 <b>Broadcast finished</b>\n✅ Sent: <b>{sent}</b>\n❌ Failed: <b>{failed}</b>\n🎯 Targets: <b>{len(targets)}</b>")


@dp.callback_query(F.data.startswith("bc:"))
async def broadcast_callback(call: CallbackQuery) -> None:
    _, action, bid = call.data.split(":", 2)
    job = pending_broadcasts.get(bid)
    if not job or job["admin"] != call.from_user.id:
        await call.answer("This confirmation expired or is not yours.", show_alert=True)
        return
    pending_broadcasts.pop(bid, None)
    if action == "no":
        await safe_edit(call, "❌ Broadcast cancelled.")
        await call.answer()
        return
    await safe_edit(call, "📣 Broadcast started… I will message you when it is finished.")
    spawn(run_broadcast(bid, job, call.message))
    await call.answer()


# ==========================================================================
# Search handlers (registered AFTER all commands)
# ==========================================================================

@dp.message(F.chat.type.in_({ChatType.GROUP, ChatType.SUPERGROUP}), F.text, ~F.text.startswith("/"))
async def group_auto_filter(message: Message) -> None:
    user = message.from_user
    if not user or user.is_bot or message.via_bot:
        return
    if not await db.chat_autofilter(message.chat.id) or len(message.text) > 80:
        return                                          # Ignore long chatter.
    await perform_search(message, message.text)


@dp.message(F.chat.type == ChatType.PRIVATE, F.text, ~F.text.startswith("/"))
async def private_auto_filter(message: Message) -> None:
    await perform_search(message, message.text)


# ==========================================================================
# Button callbacks
# ==========================================================================

def may_use(call: CallbackQuery, search_row) -> bool:
    """Only the person who searched (or an admin) may press result buttons."""
    if not cfg.owner_only_buttons:
        return True
    return call.from_user.id == search_row["user_id"] or is_admin(call.from_user.id)


@dp.callback_query(F.data == "noop")
async def noop_cb(call: CallbackQuery) -> None:
    await call.answer()


@dp.callback_query(F.data.startswith("x:"))
async def close_cb(call: CallbackQuery) -> None:
    token = call.data[2:]
    srow = await db.get_search(token) if token != "-" else None
    if srow and not may_use(call, srow):
        await call.answer("🙅 This is not your search.", show_alert=True)
        return
    try:
        await call.message.delete()
    except Exception:
        await call.answer("I cannot delete this message.")
        return
    await call.answer()


@dp.callback_query(F.data.startswith("p:"))
async def page_cb(call: CallbackQuery) -> None:
    _, token, page = call.data.split(":", 2)
    srow = await db.get_search(token)
    if not srow:
        await call.answer("⌛ This search expired. Please search again.", show_alert=True)
        return
    if not may_use(call, srow):
        await call.answer("🙅 This is not your search - send your own!", show_alert=True)
        return
    rendered = await render_page(token, int(page), call.message.chat.type != ChatType.PRIVATE)
    await safe_edit(call, rendered[0], rendered[1])
    await call.answer()


@dp.callback_query(F.data.startswith("f:"))
async def filter_cb(call: CallbackQuery) -> None:
    _, token, ftype = call.data.split(":", 2)
    srow = await db.get_search(token)
    if not srow or ftype not in FILTER_LABELS:
        await call.answer("⌛ This search expired. Please search again.", show_alert=True)
        return
    if not may_use(call, srow):
        await call.answer("🙅 This is not your search - send your own!", show_alert=True)
        return
    await db.set_search_type(token, ftype)
    rendered = await render_page(token, 0, call.message.chat.type != ChatType.PRIVATE)
    await safe_edit(call, rendered[0], rendered[1])
    await call.answer()


@dp.callback_query(F.data.startswith("get:"))
async def get_cb(call: CallbackQuery) -> None:
    status = await deliver_with_checks(call.from_user.id, int(call.data[4:]))
    if status == "ok":
        await call.answer("📥 Sent!")
    elif status == "join":
        await call.answer("🔒 Please join the required channel first.", show_alert=True)
    else:
        await call.answer(STATUS_TEXT.get(status, STATUS_TEXT["error"]), show_alert=True)


@dp.callback_query(F.data.startswith("chk:"))
async def check_sub_cb(call: CallbackQuery) -> None:
    missing = await missing_subscriptions(call.from_user.id)
    if missing:
        await call.answer("❌ You have not joined all required channels yet.", show_alert=True)
        return
    await safe_edit(call, "✅ <b>Verified!</b> Thank you for joining.")
    record_id = int(call.data[4:])
    if record_id:
        status = await deliver_with_checks(call.from_user.id, record_id)
        if status in STATUS_TEXT:
            await bot.send_message(call.from_user.id, STATUS_TEXT[status])
    else:
        await bot.send_message(call.from_user.id, "You can now send me a name to search. 🔎")
    await call.answer()


@dp.callback_query(F.data.startswith("req:"))
async def request_cb(call: CallbackQuery) -> None:
    srow = await db.get_search(call.data[4:])
    if not srow:
        await call.answer("⌛ This search expired. Please search again.", show_alert=True)
        return
    last = request_cooldown.get(call.from_user.id, 0)
    if time.time() - last < 60:
        await call.answer("⏳ Please wait a minute before sending another request.", show_alert=True)
        return
    request_cooldown[call.from_user.id] = time.time()
    chats = set(cfg.admin_ids) | ({cfg.request_chat_id} if cfg.request_chat_id else set())
    text = (f"📩 <b>New file request</b>\nFrom: {call.from_user.mention_html()} "
            f"(<code>{call.from_user.id}</code>)\nQuery: <code>{esc(srow['query'])}</code>")
    delivered = 0
    for chat_id in chats:
        try:
            await bot.send_message(chat_id, text)
            delivered += 1
        except Exception:
            continue
    await call.answer("✅ Request sent to the admins!" if delivered else
                      "⚠️ I could not reach the admins right now.", show_alert=True)


@dp.callback_query(F.data.startswith("nav:"))
async def nav_cb(call: CallbackQuery) -> None:
    page = call.data[4:]
    if page == "help":
        await safe_edit(call, help_text(is_admin(call.from_user.id)), kb.back_keyboard())
    elif page == "about":
        await safe_edit(call, f"ℹ️ <b>About</b>\n\n{esc(cfg.about_text)}", kb.back_keyboard())
    elif page == "popular":
        rows = await db.popular(10)
        text = "🔥 <b>Most downloaded files</b>" if rows else "🔥 No downloads yet - be the first!"
        await safe_edit(call, text, kb.popular_keyboard(
            rows, BOT_USERNAME, call.message.chat.type != ChatType.PRIVATE))
    else:
        await safe_edit(call, start_text(call.from_user), kb.start_keyboard(cfg.inline_enabled))
    await call.answer()


@dp.callback_query(F.data.startswith("adm:"))
async def admin_cb(call: CallbackQuery) -> None:
    if not is_admin(call.from_user.id):
        await call.answer("🚫 Admins only.", show_alert=True)
        return
    section = call.data[4:]
    if section == "stats":
        text = await stats_text()
    elif section == "missed":
        text = await missed_text()
    elif section == "channels":
        text = await channels_text()
    elif section == "broadcast":
        text = BROADCAST_HELP
    elif section == "help":
        text = ADMIN_HELP
    else:
        await safe_edit(call, "🛠 <b>Admin panel</b>", kb.admin_keyboard())
        await call.answer()
        return
    await safe_edit(call, text, kb.admin_back_keyboard())
    await call.answer()


# ==========================================================================
# Inline mode:  @bot_username words
# ==========================================================================

async def warm_cache(title: str, year) -> None:
    """Fetch a poster in the background so the NEXT inline search shows it."""
    try:
        movie = await tmdb.find_movie(title, year)
        if movie:
            await db.cache_set(cache_key(title, year), dumps(movie))
    except Exception:
        log.exception("TMDB cache warm-up failed")


@dp.inline_query()
async def inline_search(query: InlineQuery) -> None:
    """
    Inline mode: type @bot_username in any chat.

    * Empty text  -> the newest files.
    * Some text   -> matching files.
    Every result shows the TMDB poster as thumbnail when it is already cached
    (posters are cached when an update post is made, and fetched in the
    background for movies that are not cached yet).
    """
    if not cfg.inline_enabled or await db.is_banned(query.from_user.id):
        await query.answer([], cache_time=5, is_personal=True)
        return
    tokens = tokenize(query.query)
    if tokens and len(" ".join(tokens)) >= 2:
        rows, _ = await db.search(tokens, "all", 20, 0)
    elif not query.query.strip():
        rows = await db.latest(20)
    else:
        await query.answer([], cache_time=1, is_personal=True)
        return

    results, to_warm = [], []
    for row in rows:
        size = human_size(row["file_size"])
        poster = ""
        parsed = parse_title(row["file_name"])
        if parsed:
            cached = await db.cache_get(cache_key(*parsed))
            if cached:
                poster = (json.loads(cached) or {}).get("poster_url", "")
            elif tmdb:
                to_warm.append(parsed)
        link = kb.deep_link(BOT_USERNAME, row["id"])
        results.append(InlineQueryResultArticle(
            id=str(row["id"]),
            title=shorten(f"{FILE_ICONS.get(row['file_type'], '📁')} {row['file_name']}", 80),
            description=f"{row['file_type']} • {size}" if size else row["file_type"],
            thumbnail_url=poster or None,
            input_message_content=InputTextMessageContent(
                message_text=f"📁 <b>{esc(row['file_name'])}</b>\n{size}\n\nTap the button to get this file.",
                parse_mode="HTML"),
            reply_markup=kb.markup([kb.btn("📥 Get this file", url=link, color=kb.GREEN)]),
        ))
    if not results:
        results.append(InlineQueryResultArticle(
            id="none", title="❌ I did not catch this file",
            description="Try different words.",
            input_message_content=InputTextMessageContent(
                message_text=f"❌ <b>I did not catch this file:</b> <code>{esc(query.query)}</code>",
                parse_mode="HTML")))
    await query.answer(results, cache_time=5, is_personal=True)
    for title, year in list(dict.fromkeys(to_warm))[:5]:
        spawn(warm_cache(title, year))


# ==========================================================================
# Channel indexing and membership changes
# ==========================================================================

async def post_update(record_id: int, info: dict) -> str:
    """
    Announce a movie in the update channel.

    Steps: clean the title from the file name -> ask TMDB (cached) -> post the
    poster with a green "Get File" button that opens this bot and delivers the
    file.  If TMDB knows nothing (or is not configured) a text-only post is made.

    Returns an empty string on success, otherwise a readable error text.
    """
    try:
        parsed = parse_title(info["file_name"])
        if not parsed:
            return "I could not read a movie title from this file name (TV episodes are skipped)."
        title, year = parsed
        movie = None
        if tmdb:
            key = cache_key(title, year)
            cached = await db.cache_get(key)
            if cached is not None:
                movie = json.loads(cached)
            else:
                movie = await tmdb.find_movie(title, year)
                if movie:                            # Do not cache misses (TMDB may be down).
                    await db.cache_set(key, dumps(movie))
        caption = build_caption(movie, title + (f" ({year})" if year else ""),
                                detect_quality(info["file_name"]), human_size(info["file_size"]))
        markup = kb.markup([kb.btn("📥 Get File", url=kb.deep_link(BOT_USERNAME, record_id), color=kb.GREEN)],
                           [kb.btn("🔎 Search more movies", url=f"https://t.me/{BOT_USERNAME}", color=kb.BLUE)])
        if movie and movie["poster_url"]:
            try:
                await bot.send_photo(cfg.update_channel_id, movie["poster_url"], caption=caption,
                                     reply_markup=markup)
                last_update.update(time=time.time(), ok=True, error="")
                return ""
            except TelegramBadRequest as exc:
                if "chat not found" in str(exc).lower():
                    raise
                log.warning("Poster upload failed (%s), posting text only.", exc)
        await bot.send_message(cfg.update_channel_id, caption, reply_markup=markup)
        last_update.update(time=time.time(), ok=True, error="")
        return ""
    except Exception as exc:
        log.exception("Could not post the update for record %s", record_id)
        error = f"{type(exc).__name__}: {exc}"
        last_update.update(time=time.time(), ok=False, error=error)
        return error


async def announce(record_id: int, info: dict) -> None:
    """Automatic announcement; tells the admins privately if it fails."""
    error = await post_update(record_id, info)
    if error:
        await notify_admins(
            f"⚠️ <b>Update post failed</b>\nFile: <code>{esc(shorten(info['file_name'], 80))}</code>\n"
            f"Reason: <code>{esc(shorten(error, 300))}</code>\n\nRun /diagnose to check the setup.")


async def channel_indexer(message: Message) -> None:
    """Index new posts (and edits) from source channels."""
    if not await db.is_indexable_channel(message.chat.id):
        return
    info = extract_media(message)
    if not info:
        return
    status, record_id = await db.upsert_file(message.chat.id, message.message_id, info, message.caption or "")
    # A brand new movie file -> announce it in the update channel with a poster.
    if (status == "added" and cfg.update_channel_id
            and (info["file_type"] == "video" or info["mime_type"].startswith("video/")
                 or re.search(r"\.(mkv|mp4|avi|mov|webm)$", info["file_name"], re.I))):
        spawn(announce(record_id, info))
    log.info("Index %s: record %s (%s)", status, record_id, info["file_name"])


dp.channel_post.register(channel_indexer)
dp.edited_channel_post.register(channel_indexer)


@dp.my_chat_member()
async def on_my_chat_member(update: ChatMemberUpdated) -> None:
    """Track when the bot is added to / removed from chats or blocked."""
    active = update.new_chat_member.status not in ("left", "kicked")
    chat = update.chat
    if chat.type in (ChatType.GROUP, ChatType.SUPERGROUP):
        await db.upsert_chat(chat.id, chat.title or "", chat.type, active)
    elif chat.type == ChatType.PRIVATE:
        await db.set_user_active(chat.id, active)


@dp.error()
async def on_error(event: ErrorEvent) -> bool:
    """Log every unexpected error and (at most once a minute) tell the admins."""
    log.error("Unhandled error: %s", event.exception, exc_info=event.exception)
    if time.time() - last_error_notice["time"] > 60:
        last_error_notice["time"] = time.time()
        exc = event.exception
        await notify_admins(f"⚠️ <b>Bot error</b>\n<code>{esc(type(exc).__name__)}: "
                            f"{esc(shorten(str(exc), 300))}</code>")
    return True


# ==========================================================================
# Background jobs and start-up
# ==========================================================================

async def maintenance_loop() -> None:
    """Every 20 seconds delete due messages; every ~10 minutes clean old searches."""
    ticks = 0
    while True:
        try:
            due = await db.due_deletes()
            done = []
            for row in due:
                try:
                    await bot.delete_message(row["chat_id"], row["message_id"])
                except TelegramRetryAfter as exc:
                    await asyncio.sleep(exc.retry_after)
                    continue                            # Try again next round.
                except Exception:
                    pass                                # Already gone / no rights.
                done.append(row["id"])
            if done:
                await db.remove_scheduled(done)
            ticks += 1
            if ticks % 30 == 0:
                await db.cleanup_searches()
        except Exception:
            log.exception("Maintenance loop error")
        await asyncio.sleep(20)


async def start_health_server(port: int) -> None:
    """Tiny HTTP endpoint so the bot can run as a Render *Web Service* too."""
    from aiohttp import web

    async def alive(_request):
        return web.Response(text="Auto filter bot is running.")

    app = web.Application()
    app.router.add_get("/", alive)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", port).start()
    log.info("Health server listening on port %s", port)


async def setup_commands() -> None:
    """Fill the blue "Menu" list in Telegram clients."""
    user_cmds = [
        BotCommand(command="start", description="Start the bot"),
        BotCommand(command="search", description="Search files by name"),
        BotCommand(command="popular", description="Most downloaded files"),
        BotCommand(command="help", description="How to use the bot"),
        BotCommand(command="about", description="About this bot"),
        BotCommand(command="ping", description="Check if the bot is online"),
        BotCommand(command="myplan", description="Check your premium status"),
        BotCommand(command="id", description="Show your Telegram ID"),
    ]
    await bot.set_my_commands(user_cmds, scope=BotCommandScopeDefault())
    admin_cmds = user_cmds + [
        BotCommand(command="admin", description="Admin control panel"),
        BotCommand(command="stats", description="Statistics"),
        BotCommand(command="missed", description="Searches that found nothing"),
        BotCommand(command="broadcast", description="Send a broadcast"),
    ]
    for admin_id in cfg.admin_ids:
        try:
            await bot.set_my_commands(admin_cmds, scope=BotCommandScopeChat(chat_id=admin_id))
        except Exception:
            pass                                        # Admin has not started the bot yet.


async def register_env_channels() -> None:
    """Register the channels listed in SOURCE_CHANNELS (same as /add_channel)."""
    for channel_id in cfg.source_channels:
        title = str(channel_id)
        try:
            title = (await bot.get_chat(channel_id)).title or title
            member = await bot.get_chat_member(channel_id, bot.id)
            if member.status != "administrator":
                log.warning("Bot is not an admin of source channel %s - it cannot see new posts.", channel_id)
        except Exception:
            log.warning("Could not read source channel %s (wrong id, or bot not added?)", channel_id)
        await db.add_source_channel(channel_id, title, 0)
        log.info("Source channel registered from .env: %s (%s)", title, channel_id)


async def main() -> None:
    global BOT_USERNAME
    me = await bot.get_me()
    BOT_USERNAME = me.username or ""
    await db.init()                      # Connects to MongoDB / no-op for SQLite.
    stats = await db.stats()
    log.info("Starting @%s | files indexed: %s | database: %s",
             BOT_USERNAME, stats["files"], stats["engine"])
    if not cfg.admin_ids:
        log.warning("ADMIN_IDS is empty - nobody can use the admin commands!")
    await register_env_channels()
    await setup_commands()
    warnings = []
    if not me.can_read_all_group_messages:
        warnings.append("Group search is off (BotFather → /setprivacy → Disable)")
    if cfg.inline_enabled and not me.supports_inline_queries:
        warnings.append("Inline mode is off (BotFather → /setinline)")
    if not cfg.update_channel_id:
        warnings.append("UPDATE_CHANNEL_ID is not set")
    if not cfg.tmdb_api_key:
        warnings.append("TMDB_API_KEY is not set")
    await notify_admins(
        f"✅ <b>Bot started</b> (@{esc(BOT_USERNAME)})\nDatabase: <b>{stats['engine']}</b> - files: <b>{stats['files']}</b>"
        + ("\n\n⚠️ " + "\n⚠️ ".join(warnings) if warnings else "") + "\n\nSend /diagnose for a full check.")
    spawn(maintenance_loop())
    if cfg.port:
        await start_health_server(cfg.port)
    await bot.delete_webhook(drop_pending_updates=False)
    await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())


if __name__ == "__main__":
    asyncio.run(main())

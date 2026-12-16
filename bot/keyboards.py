"""
Inline keyboard builders with COLORED buttons.

Telegram's Bot API lets an inline button carry a ``style`` field:

* ``primary`` -> BLUE button
* ``success`` -> GREEN button
* ``danger``  -> RED button

aiogram models accept extra fields, so the ``style`` value is simply passed
through to Telegram.  Clients that do not understand the field show a normal
grey button, so nothing breaks.  If you also want a colored emoji dot in front
of every colored button (a fallback for very old apps), set ``COLOR_DOTS=true``.

Callback data formats (all shorter than Telegram's 64 byte limit):

    get:<record_id>      send one file (private chat)
    p:<token>:<page>     show a page of a search
    f:<token>:<type>     change the type filter of a search
    x:<token>            close (delete) the message
    req:<token>          request a missing file from the admins
    chk:<record_id>      "I have joined" re-check (0 = no file waiting)
    bc:ok|no:<id>        broadcast confirm / cancel
    adm:<section>        admin panel pages
    nav:<page>           start/help/about/popular navigation
    noop                 non-clickable label
"""

from __future__ import annotations

from typing import Iterable, List, Optional, Sequence

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from .utils import FILE_ICONS, FILTER_LABELS, human_size, shorten

BLUE = "primary"
GREEN = "success"
RED = "danger"

_DOTS = {BLUE: "🔵", GREEN: "🟢", RED: "🔴"}
_color_dots = False


def configure(color_dots: bool) -> None:
    """Called once at start-up to apply the COLOR_DOTS setting."""
    global _color_dots
    _color_dots = color_dots


def btn(text: str, *, data: Optional[str] = None, url: Optional[str] = None,
        color: Optional[str] = None,
        inline_current: Optional[str] = None) -> InlineKeyboardButton:
    """Create one inline button, optionally colored (BLUE / GREEN / RED)."""
    kwargs = {}
    if data is not None:
        kwargs["callback_data"] = data
    if url is not None:
        kwargs["url"] = url
    if inline_current is not None:
        kwargs["switch_inline_query_current_chat"] = inline_current
    if color:
        kwargs["style"] = color            # Extra field understood by Telegram.
        if _color_dots:
            text = f"{_DOTS[color]} {text}"
    return InlineKeyboardButton(text=text, **kwargs)


def markup(*rows: Iterable[InlineKeyboardButton]) -> InlineKeyboardMarkup:
    """Build a keyboard from rows of buttons, skipping empty rows."""
    return InlineKeyboardMarkup(inline_keyboard=[list(r) for r in rows if r])


# --------------------------------------------------------------------------
# Search results
# --------------------------------------------------------------------------

def deep_link(bot_username: str, record_id: int) -> str:
    """Link that opens the bot in private chat and delivers one file."""
    return f"https://t.me/{bot_username}?start=file_{record_id}"


def file_buttons(rows: Sequence, group: bool, bot_username: str) -> List[List[InlineKeyboardButton]]:
    """
    One button per file.  The colors alternate blue / green so the list is
    easy to scan.  In groups the button is a link to the bot's private chat,
    because a bot may not message someone who never started it; in private
    chat a normal callback button is used.
    """
    out = []
    for index, row in enumerate(rows):
        size = human_size(row["file_size"])
        label = f"{FILE_ICONS.get(row['file_type'], '📁')} "
        label += f"[{size}] " if size else ""
        label += row["file_name"]
        label = shorten(label, 60)
        color = BLUE if index % 2 == 0 else GREEN
        if group:
            out.append([btn(label, url=deep_link(bot_username, row["id"]), color=color)])
        else:
            out.append([btn(label, data=f"get:{row['id']}", color=color)])
    return out


def results_keyboard(rows: Sequence, token: str, page: int, pages: int,
                     ftype: str, group: bool, bot_username: str) -> InlineKeyboardMarkup:
    """The complete keyboard under a result list."""
    layout = file_buttons(rows, group, bot_username)

    # Filter row: the active filter is GREEN, the others are BLUE.
    filters = []
    for key, icon in (("video", "🎬"), ("audio", "🎵"), ("doc", "📄"), ("photo", "🖼")):
        active = ftype == key
        filters.append(btn(f"{icon} {FILTER_LABELS[key]}" if active else icon,
                           data=f"f:{token}:{key}", color=GREEN if active else BLUE))
    filters.append(btn("♻️ All" if ftype != "all" else "✔ All",
                       data=f"f:{token}:all", color=GREEN if ftype == "all" else BLUE))
    layout.append(filters)

    nav = []
    if page > 0:
        nav.append(btn("⬅️ Previous", data=f"p:{token}:{page - 1}", color=BLUE))
    if pages > 1:
        nav.append(btn(f"📄 {page + 1}/{pages}", data="noop"))
    if page + 1 < pages:
        nav.append(btn("Next ➡️", data=f"p:{token}:{page + 1}", color=GREEN))
    layout.append(nav)
    layout.append([btn("❌ Close", data=f"x:{token}", color=RED)])
    return markup(*layout)


def not_found_keyboard(token: str, suggestion_token: Optional[str] = None,
                       suggestion_text: str = "") -> InlineKeyboardMarkup:
    """Keyboard under the "I did not catch this file" message."""
    rows = []
    if suggestion_token:
        rows.append([btn(shorten(f"💡 Did you mean: {suggestion_text}", 60),
                         data=f"p:{suggestion_token}:0", color=GREEN)])
    rows.append([btn("📩 Request this file", data=f"req:{token}", color=BLUE)])
    rows.append([btn("❌ Close", data=f"x:{token}", color=RED)])
    return markup(*rows)


# --------------------------------------------------------------------------
# Start / help / about / popular
# --------------------------------------------------------------------------

def start_keyboard(inline_enabled: bool) -> InlineKeyboardMarkup:
    rows = [
        [btn("🔎 How to search", data="nav:help", color=BLUE),
         btn("ℹ️ About", data="nav:about", color=GREEN)],
        [btn("🔥 Popular files", data="nav:popular", color=BLUE)],
    ]
    if inline_enabled:
        rows.append([btn("⚡ Inline search", inline_current="", color=GREEN)])
    rows.append([btn("❌ Close", data="x:-", color=RED)])
    return markup(*rows)


def back_keyboard() -> InlineKeyboardMarkup:
    return markup([btn("⬅️ Back", data="nav:home", color=BLUE),
                   btn("❌ Close", data="x:-", color=RED)])


def sub_keyboard(links: Sequence[tuple], retry_id: int = 0) -> InlineKeyboardMarkup:
    """Join buttons for every missing channel plus a green re-check button."""
    rows = [[btn(f"📢 Join {shorten(title, 30)}", url=url, color=BLUE)] for title, url in links]
    rows.append([btn("✅ I have joined - check again", data=f"chk:{retry_id}", color=GREEN)])
    return markup(*rows)


def popular_keyboard(rows: Sequence, bot_username: str, group: bool) -> InlineKeyboardMarkup:
    layout = file_buttons(rows, group, bot_username)
    layout.append([btn("⬅️ Back", data="nav:home", color=BLUE),
                   btn("❌ Close", data="x:-", color=RED)])
    return markup(*layout)


# --------------------------------------------------------------------------
# Admin
# --------------------------------------------------------------------------

def broadcast_keyboard(broadcast_id: str) -> InlineKeyboardMarkup:
    return markup([btn("✅ Confirm and send", data=f"bc:ok:{broadcast_id}", color=GREEN),
                   btn("❌ Cancel", data=f"bc:no:{broadcast_id}", color=RED)])


def admin_keyboard() -> InlineKeyboardMarkup:
    return markup(
        [btn("📊 Statistics", data="adm:stats", color=BLUE),
         btn("📺 Channels", data="adm:channels", color=GREEN)],
        [btn("🕵️ Missed searches", data="adm:missed", color=BLUE),
         btn("📣 Broadcast help", data="adm:broadcast", color=GREEN)],
        [btn("🛠 Admin commands", data="adm:help", color=BLUE)],
        [btn("❌ Close", data="x:-", color=RED)],
    )


def admin_back_keyboard() -> InlineKeyboardMarkup:
    return markup([btn("⬅️ Admin panel", data="adm:home", color=BLUE),
                   btn("❌ Close", data="x:-", color=RED)])

"""
Configuration loader for the Advanced Telegram Auto Filter Bot.

Every setting of the bot comes from environment variables (or from a local
``.env`` file while developing).  Keeping all settings in one place gives us
three benefits:

1. Operators can change behaviour without touching the source code.
2. Every option is documented right next to the code that reads it.
3. The rest of the application receives one immutable ``Config`` object, so
   no module needs to call ``os.getenv`` on its own.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Tuple

from dotenv import load_dotenv

# Load variables from a ".env" file if one exists.  On hosting platforms such
# as Render the variables are provided directly, and this call does nothing.
load_dotenv()


def _get_str(name: str, default: str = "") -> str:
    """Return a stripped string environment variable (or the default)."""
    return os.getenv(name, default).strip()


def _get_bool(name: str, default: bool) -> bool:
    """Read a boolean flag.  Accepts 1/true/yes/on (case-insensitive)."""
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _get_int(name: str, default: int, minimum: int | None = None,
             maximum: int | None = None) -> int:
    """Read an integer and clamp it into the [minimum, maximum] range."""
    raw = os.getenv(name)
    try:
        value = int(raw.strip()) if raw and raw.strip() else default
    except ValueError:
        value = default
    if minimum is not None:
        value = max(minimum, value)
    if maximum is not None:
        value = min(maximum, value)
    return value


def _get_int_set(name: str) -> frozenset:
    """Parse a comma separated list of integers, ignoring bad entries."""
    result = set()
    for part in os.getenv(name, "").replace(" ", "").split(","):
        if not part:
            continue
        try:
            result.add(int(part))
        except ValueError:
            continue
    return frozenset(result)


def _get_list(name: str) -> Tuple[str, ...]:
    """Parse a comma separated list of non-empty strings."""
    return tuple(p.strip() for p in os.getenv(name, "").split(",") if p.strip())


@dataclass(frozen=True)
class Config:
    """Immutable bundle of all runtime settings."""

    # --- Core -------------------------------------------------------------
    bot_token: str
    admin_ids: frozenset
    database_path: str
    log_level: str

    # --- Search behaviour --------------------------------------------------
    page_size: int                 # How many files are shown per page.
    rate_limit_count: int          # Max searches per user inside the window.
    rate_limit_window: int         # Window length in seconds.
    group_not_found_reply: bool    # Answer in groups when nothing matches.
    owner_only_buttons: bool       # Only the person who searched may click.

    # --- Delivery behaviour ------------------------------------------------
    auto_delete_minutes: int       # Delete delivered files after N minutes.
    results_delete_minutes: int    # Delete group result lists after N minutes.
    not_found_delete_seconds: int  # Delete group "not found" replies.
    protect_content: bool          # Forbid forwarding/saving of delivered files.
    custom_caption: str            # Optional caption template for files.

    # --- Premium lock --------------------------------------------------------
    premium_only: bool             # True = ONLY premium members can get files.
    free_daily_limit: int          # Files per day for free users (0 = unlimited).
    protect_free: bool             # Free users cannot forward/save delivered files.
    premium_contact: str           # Shown to users who must upgrade, e.g. @youradmin

    # --- Source channels (where the movie files are posted) -----------------
    source_channels: frozenset     # Channel ids registered automatically at start-up.

    # --- Access control ----------------------------------------------------
    force_sub_channels: Tuple[str, ...]  # Channels users must join first.
    request_chat_id: int           # Extra chat that receives file requests.

    # --- Texts and look ----------------------------------------------------
    start_message: str
    about_text: str
    color_dots: bool               # Add 🔵🟢🔴 dots to colored buttons.
    inline_enabled: bool           # Enable "@bot query" inline search.

    # --- TMDB movie posters ------------------------------------------------
    tmdb_api_key: str              # TMDB v3 key or v4 read token ("" = off).
    tmdb_language: str             # e.g. en-US, hi-IN
    update_channel_id: int         # Channel that receives poster posts (0 = off).

    # --- Storage -------------------------------------------------------------
    mongo_uri: str                 # MongoDB connection string ("" = use SQLite).
    mongo_db_name: str             # Database name inside MongoDB.

    # --- Hosting -----------------------------------------------------------
    port: int                      # If > 0, start a tiny health-check server.


def load_config() -> Config:
    """Read the environment and build a validated ``Config`` object."""
    token = _get_str("BOT_TOKEN")
    if not token or token == "PASTE_YOUR_BOT_TOKEN":
        raise RuntimeError(
            "BOT_TOKEN is missing. Create a bot with @BotFather and put the "
            "token into your environment variables or .env file."
        )

    # Support both the old single-channel variable and the new list variable.
    channels = _get_list("FORCE_SUB_CHANNELS") + _get_list("FORCE_SUB_CHANNEL")

    return Config(
        bot_token=token,
        admin_ids=_get_int_set("ADMIN_IDS"),
        database_path=_get_str("DATABASE_PATH", "data/bot.db"),
        log_level=_get_str("LOG_LEVEL", "INFO").upper(),
        page_size=_get_int("RESULT_LIMIT", 8, 1, 10),
        rate_limit_count=_get_int("RATE_LIMIT_COUNT", 6, 1, 100),
        rate_limit_window=_get_int("RATE_LIMIT_WINDOW", 10, 1, 3600),
        group_not_found_reply=_get_bool("GROUP_NOT_FOUND_REPLY", True),
        owner_only_buttons=_get_bool("OWNER_ONLY_BUTTONS", True),
        auto_delete_minutes=_get_int("AUTO_DELETE_MINUTES", 10, 0, 10080),
        results_delete_minutes=_get_int("RESULTS_DELETE_MINUTES", 5, 0, 10080),
        not_found_delete_seconds=_get_int("NOT_FOUND_DELETE_SECONDS", 30, 5, 3600),
        protect_content=_get_bool("PROTECT_CONTENT", False),
        custom_caption=_get_str("CUSTOM_CAPTION"),
        premium_only=_get_bool("PREMIUM_ONLY", False),
        free_daily_limit=_get_int("FREE_DAILY_LIMIT", 0, 0, 1000),
        protect_free=_get_bool("PROTECT_FREE", True),
        premium_contact=_get_str("PREMIUM_CONTACT", "the admins"),
        source_channels=_get_int_set("SOURCE_CHANNELS"),
        force_sub_channels=tuple(dict.fromkeys(channels)),
        request_chat_id=_get_int("REQUEST_CHAT_ID", 0),
        start_message=_get_str(
            "START_MESSAGE",
            "Hi {mention}! 👋\n\nSend me the name of a file, movie, song or book "
            "and I will search my index for you.",
        ),
        about_text=_get_str("ABOUT_TEXT", "Advanced Telegram Auto Filter Bot."),
        color_dots=_get_bool("COLOR_DOTS", False),
        inline_enabled=_get_bool("INLINE_ENABLED", True),
        tmdb_api_key=_get_str("TMDB_API_KEY"),
        tmdb_language=_get_str("TMDB_LANGUAGE", "en-US"),
        update_channel_id=_get_int("UPDATE_CHANNEL_ID", 0),
        mongo_uri=_get_str("MONGO_URI"),
        mongo_db_name=_get_str("MONGO_DB_NAME", "autofilter"),
        port=_get_int("PORT", 0, 0, 65535),
    )

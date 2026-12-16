"""
Small, dependency-free helper functions used all over the bot.

Nothing in this module talks to Telegram or to the database, which makes every
function easy to unit-test (see ``tests/test_core.py``).
"""

from __future__ import annotations

import difflib
import time
import unicodedata
from collections import defaultdict, deque
from typing import Deque, Dict, Iterable, List, Optional

# One emoji per kind of file.  The emoji is shown at the start of every result
# button so people can recognise videos, music and documents at a glance.
FILE_ICONS = {
    "video": "🎬",
    "audio": "🎵",
    "document": "📄",
    "photo": "🖼",
    "animation": "🎞",
    "voice": "🎤",
    "video_note": "⭕",
}

# Search filters shown to the user and the real file types they stand for.
TYPE_GROUPS = {
    "video": ("video", "animation", "video_note"),
    "audio": ("audio", "voice"),
    "doc": ("document",),
    "photo": ("photo",),
}

FILTER_LABELS = {
    "all": "All files",
    "video": "Videos",
    "audio": "Audio",
    "doc": "Documents",
    "photo": "Photos",
}


# --------------------------------------------------------------------------
# Text normalisation and tokenising
# --------------------------------------------------------------------------

def normalize(text: str) -> str:
    """
    Turn any text into a clean, lowercase, space separated string.

    File names on Telegram are usually full of dots, underscores and dashes,
    for example ``Avengers.Endgame.2019.1080p.mkv``.  A person searching for
    "avengers endgame" would never match that name with a plain substring
    search, so both the stored names and the search queries are normalised the
    same way: every character that is not a letter, digit or combining mark is
    replaced by a space.  Combining marks are kept so that scripts such as
    Devanagari (Hindi) are not broken apart.
    """
    text = unicodedata.normalize("NFKC", text or "").lower()
    cleaned = []
    for ch in text:
        if ch.isalnum() or unicodedata.category(ch).startswith("M"):
            cleaned.append(ch)
        else:
            cleaned.append(" ")
    return " ".join("".join(cleaned).split())


def tokenize(text: str, limit: int = 8) -> List[str]:
    """Split text into normalised words, keeping at most ``limit`` words."""
    return normalize(text).split()[:limit]


def escape_like(value: str) -> str:
    """Escape the special characters of an SQL ``LIKE`` pattern."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def human_size(size: Optional[int]) -> str:
    """Format a byte count as a short human readable string (e.g. 1.4 GB)."""
    if not size or size <= 0:
        return ""
    value = float(size)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return ""


def shorten(text: str, limit: int) -> str:
    """Cut text to ``limit`` characters and add an ellipsis when needed."""
    text = text or ""
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


# --------------------------------------------------------------------------
# Media extraction
# --------------------------------------------------------------------------

def extract_media(message) -> Optional[dict]:
    """
    Pull the indexable information out of a Telegram message.

    The function only uses ``getattr`` so it works with real aiogram messages
    as well as simple stand-ins in the unit tests.  It returns ``None`` when
    the message carries no media.
    """
    media = None
    ftype = ""
    for attr in ("document", "video", "audio", "animation", "voice", "video_note"):
        candidate = getattr(message, attr, None)
        if candidate:
            media, ftype = candidate, attr
            break
    if media is None:
        photos = getattr(message, "photo", None)
        if photos:
            media, ftype = photos[-1], "photo"   # The last size is the largest.
    if media is None:
        return None

    unique_id = getattr(media, "file_unique_id", "") or ""
    caption = getattr(message, "caption", None) or ""

    # Choose the most descriptive name we can find.  Many videos and photos
    # have no file name at all, so the first line of the caption is used.
    name = getattr(media, "file_name", None) or ""
    if not name and ftype == "audio":
        title = getattr(media, "title", None) or ""
        performer = getattr(media, "performer", None) or ""
        name = f"{performer} - {title}".strip(" -")
    if not name and caption:
        name = caption.strip().splitlines()[0]
    if not name:
        name = f"{ftype}_{unique_id[-6:]}" if unique_id else ftype

    return {
        "file_id": getattr(media, "file_id", "") or "",
        "file_unique_id": unique_id,
        "file_name": shorten(name, 200),
        "file_type": ftype,
        "file_size": getattr(media, "file_size", 0) or 0,
        "mime_type": getattr(media, "mime_type", "") or "",
    }


# --------------------------------------------------------------------------
# Spelling suggestions
# --------------------------------------------------------------------------

def suggest_query(tokens: Iterable[str], vocabulary: List[str],
                  vocab_set: set) -> Optional[List[str]]:
    """
    Try to fix misspelled words using the words that exist in the index.

    Every token that is not a known word is replaced by its closest known
    word (if one is similar enough).  ``None`` is returned when nothing could
    be corrected, so the caller knows there is no "Did you mean" to offer.
    """
    corrected, changed = [], False
    for token in tokens:
        if token in vocab_set or len(token) < 4:
            corrected.append(token)
            continue
        # Only compare against words of a similar length: much faster and the
        # results are better because wildly different lengths never match.
        pool = [w for w in vocabulary if abs(len(w) - len(token)) <= 2]
        match = difflib.get_close_matches(token, pool, n=1, cutoff=0.75)
        if match:
            corrected.append(match[0])
            changed = True
        else:
            corrected.append(token)
    return corrected if changed else None


# --------------------------------------------------------------------------
# Anti-flood protection
# --------------------------------------------------------------------------

class RateLimiter:
    """
    Sliding window rate limiter kept in memory.

    ``allow(user_id)`` returns ``False`` when the user already used up
    ``limit`` actions during the last ``window`` seconds.  This stops a single
    person from hammering the database (or the Telegram API) with searches.
    """

    def __init__(self, limit: int, window: int) -> None:
        self.limit = limit
        self.window = window
        self._hits: Dict[int, Deque[float]] = defaultdict(deque)

    def allow(self, user_id: int) -> bool:
        now = time.monotonic()
        hits = self._hits[user_id]
        while hits and now - hits[0] > self.window:
            hits.popleft()
        if len(hits) >= self.limit:
            return False
        hits.append(now)
        return True

"""
SQLite storage layer for the Advanced Telegram Auto Filter Bot.

All SQL lives in this file so that the Telegram handlers in ``main.py`` stay
short and readable.  The class is synchronous on purpose: every query touches
a small local file and finishes in well under a millisecond, which is much
cheaper than the overhead of pushing each call into a thread pool.

Main ideas implemented here:

* A ``files`` table with one row per indexed Telegram post.
* A SQLite FTS5 full-text table (``files_fts``) for fast word search.  If the
  SQLite build has no FTS5 support, a slower ``LIKE`` search is used instead,
  so the bot never breaks.
* Automatic schema migration, so a database created by the first (basic)
  version of this bot keeps working after the upgrade.
* Duplicate protection using Telegram's ``file_unique_id``.
"""

from __future__ import annotations

import logging
import secrets
import sqlite3
import time
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from .utils import TYPE_GROUPS, escape_like, normalize, tokenize

log = logging.getLogger("autofilter.db")


class Database:
    """Thin wrapper around one SQLite connection."""

    def __init__(self, path: str) -> None:
        # Make sure the folder for the database file exists (Render disk etc.).
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        # WAL mode lets readers and a writer work at the same time and is
        # noticeably faster for a chat bot that writes on almost every update.
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self._create_schema()
        self.fts_enabled = self._setup_fts()

    # ------------------------------------------------------------------
    # Schema creation and migration
    # ------------------------------------------------------------------

    def _create_schema(self) -> None:
        """Create every table (if missing) and upgrade old databases."""
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS files (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              chat_id INTEGER NOT NULL,
              message_id INTEGER NOT NULL,
              file_id TEXT DEFAULT '',
              file_unique_id TEXT,
              file_name TEXT NOT NULL,
              caption TEXT DEFAULT '',
              file_type TEXT DEFAULT 'document',
              file_size INTEGER DEFAULT 0,
              mime_type TEXT DEFAULT '',
              search_text TEXT DEFAULT '',
              downloads INTEGER DEFAULT 0,
              added_at DATETIME DEFAULT CURRENT_TIMESTAMP,
              UNIQUE(chat_id, message_id)
            );
            CREATE TABLE IF NOT EXISTS users (
              user_id INTEGER PRIMARY KEY,
              first_name TEXT DEFAULT '',
              username TEXT DEFAULT '',
              active INTEGER DEFAULT 1,
              banned INTEGER DEFAULT 0,
              ban_reason TEXT DEFAULT '',
              searches INTEGER DEFAULT 0,
              last_seen INTEGER DEFAULT 0,
              premium_until INTEGER DEFAULT 0,
              joined_at DATETIME DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS chats (
              chat_id INTEGER PRIMARY KEY,
              title TEXT DEFAULT '',
              chat_type TEXT DEFAULT '',
              active INTEGER DEFAULT 1,
              autofilter INTEGER DEFAULT 1
            );
            CREATE TABLE IF NOT EXISTS source_channels (
              chat_id INTEGER PRIMARY KEY,
              title TEXT DEFAULT '',
              added_by INTEGER
            );
            -- Every search gets a short random token.  Buttons only carry the
            -- token (Telegram limits callback data to 64 bytes), and the real
            -- query text is looked up here.
            CREATE TABLE IF NOT EXISTS searches (
              token TEXT PRIMARY KEY,
              user_id INTEGER NOT NULL,
              query TEXT NOT NULL,
              ftype TEXT DEFAULT 'all',
              created_at INTEGER NOT NULL
            );
            -- Searches that returned nothing.  Admins read this list to learn
            -- which files people want but the index does not contain.
            CREATE TABLE IF NOT EXISTS missed_searches (
              query TEXT PRIMARY KEY,
              hits INTEGER DEFAULT 1,
              last_user INTEGER,
              last_at INTEGER
            );
            -- Messages that must be deleted later (auto-delete feature).  They
            -- are stored in the database so a restart does not forget them.
            CREATE TABLE IF NOT EXISTS scheduled_deletes (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              chat_id INTEGER NOT NULL,
              message_id INTEGER NOT NULL,
              delete_at INTEGER NOT NULL
            );
            -- Cached TMDB answers (JSON) so the same movie is fetched only once.
            CREATE TABLE IF NOT EXISTS tmdb_cache (
              key TEXT PRIMARY KEY,
              data TEXT NOT NULL
            );
            -- How many files each user received today (for FREE_DAILY_LIMIT).
            CREATE TABLE IF NOT EXISTS daily_usage (
              user_id INTEGER NOT NULL,
              day TEXT NOT NULL,
              count INTEGER DEFAULT 0,
              PRIMARY KEY(user_id, day)
            );
            CREATE TABLE IF NOT EXISTS meta (
              key TEXT PRIMARY KEY,
              value INTEGER DEFAULT 0
            );
            """
        )
        # Databases from the first bot version miss some columns.
        self._ensure_columns("files", {
            "file_id": "TEXT DEFAULT ''",
            "file_type": "TEXT DEFAULT 'document'",
            "file_size": "INTEGER DEFAULT 0",
            "mime_type": "TEXT DEFAULT ''",
            "search_text": "TEXT DEFAULT ''",
            "downloads": "INTEGER DEFAULT 0",
        })
        self._ensure_columns("users", {
            "banned": "INTEGER DEFAULT 0",
            "ban_reason": "TEXT DEFAULT ''",
            "searches": "INTEGER DEFAULT 0",
            "last_seen": "INTEGER DEFAULT 0",
            "premium_until": "INTEGER DEFAULT 0",
        })
        self._ensure_columns("chats", {"autofilter": "INTEGER DEFAULT 1"})
        self.conn.executescript(
            """
            CREATE INDEX IF NOT EXISTS idx_files_unique ON files(file_unique_id);
            CREATE INDEX IF NOT EXISTS idx_files_downloads ON files(downloads);
            CREATE INDEX IF NOT EXISTS idx_sched_time ON scheduled_deletes(delete_at);
            """
        )
        # Rows written by the old version have no normalised search text yet.
        stale = self.conn.execute(
            "SELECT id, file_name, caption FROM files WHERE search_text = '' OR search_text IS NULL"
        ).fetchall()
        for row in stale:
            self.conn.execute(
                "UPDATE files SET search_text=? WHERE id=?",
                (normalize(f"{row['file_name']} {row['caption']}"), row["id"]),
            )
        self.conn.commit()

    def _ensure_columns(self, table: str, columns: Dict[str, str]) -> None:
        """Add any column that is missing from ``table``."""
        existing = {r["name"] for r in self.conn.execute(f"PRAGMA table_info({table})")}
        for name, definition in columns.items():
            if name not in existing:
                self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")

    def _setup_fts(self) -> bool:
        """Create the FTS5 table if this SQLite build supports it."""
        try:
            try:
                self.conn.execute(
                    "CREATE VIRTUAL TABLE IF NOT EXISTS files_fts USING fts5("
                    "search_text, tokenize='unicode61 remove_diacritics 2')"
                )
            except sqlite3.OperationalError:
                # Older SQLite versions do not know "remove_diacritics 2".
                self.conn.execute(
                    "CREATE VIRTUAL TABLE IF NOT EXISTS files_fts USING fts5(search_text)"
                )
        except sqlite3.OperationalError:
            log.warning("SQLite was built without FTS5; using slower LIKE search.")
            return False
        # Rebuild the index when it is out of sync (for example right after
        # migrating a database that was created by the old version).
        fts_count = self.conn.execute("SELECT COUNT(*) FROM files_fts").fetchone()[0]
        files_count = self.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
        if fts_count != files_count:
            self.conn.execute("DELETE FROM files_fts")
            self.conn.execute(
                "INSERT INTO files_fts(rowid, search_text) SELECT id, search_text FROM files"
            )
        self.conn.commit()
        return True

    # ------------------------------------------------------------------
    # Files
    # ------------------------------------------------------------------

    def upsert_file(self, chat_id: int, message_id: int, info: dict,
                    caption: str) -> Tuple[str, int]:
        """
        Insert or update one indexed post.

        Returns ``(status, record_id)`` where status is:
        ``"added"``     - a brand new record was created,
        ``"updated"``   - the same post was edited (new caption, etc.),
        ``"duplicate"`` - the very same file is already indexed elsewhere.
        """
        search_text = normalize(f"{info['file_name']} {caption[:1000]}")
        existing = self.conn.execute(
            "SELECT id FROM files WHERE chat_id=? AND message_id=?",
            (chat_id, message_id),
        ).fetchone()
        if existing:
            self.conn.execute(
                "UPDATE files SET file_id=?, file_unique_id=?, file_name=?, caption=?, "
                "file_type=?, file_size=?, mime_type=?, search_text=? WHERE id=?",
                (info["file_id"], info["file_unique_id"], info["file_name"], caption,
                 info["file_type"], info["file_size"], info["mime_type"],
                 search_text, existing["id"]),
            )
            self._fts_replace(existing["id"], search_text)
            self.conn.commit()
            return "updated", existing["id"]

        unique_id = info["file_unique_id"]
        if unique_id:
            dup = self.conn.execute(
                "SELECT id FROM files WHERE file_unique_id=? LIMIT 1", (unique_id,)
            ).fetchone()
            if dup:
                return "duplicate", dup["id"]

        cur = self.conn.execute(
            "INSERT INTO files(chat_id, message_id, file_id, file_unique_id, file_name, "
            "caption, file_type, file_size, mime_type, search_text) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (chat_id, message_id, info["file_id"], unique_id, info["file_name"],
             caption, info["file_type"], info["file_size"], info["mime_type"], search_text),
        )
        self._fts_replace(cur.lastrowid, search_text)
        self.conn.commit()
        return "added", cur.lastrowid

    def _fts_replace(self, rowid: int, search_text: str) -> None:
        """Keep the full-text index in sync with the ``files`` table."""
        if not self.fts_enabled:
            return
        self.conn.execute("DELETE FROM files_fts WHERE rowid=?", (rowid,))
        self.conn.execute(
            "INSERT INTO files_fts(rowid, search_text) VALUES(?,?)", (rowid, search_text)
        )

    def get_file(self, record_id: int) -> Optional[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM files WHERE id=?", (record_id,)).fetchone()

    def delete_file(self, record_id: int) -> bool:
        """Remove one record (and its full-text entry).  True if it existed."""
        cur = self.conn.execute("DELETE FROM files WHERE id=?", (record_id,))
        if self.fts_enabled:
            self.conn.execute("DELETE FROM files_fts WHERE rowid=?", (record_id,))
        self.conn.commit()
        return cur.rowcount > 0

    def bump_download(self, record_id: int) -> None:
        self.conn.execute("UPDATE files SET downloads = downloads + 1 WHERE id=?", (record_id,))
        self.conn.commit()

    def popular(self, limit: int = 10) -> List[sqlite3.Row]:
        """Most downloaded files, used by the /popular command."""
        return self.conn.execute(
            "SELECT * FROM files WHERE downloads > 0 ORDER BY downloads DESC, id DESC LIMIT ?",
            (limit,),
        ).fetchall()

    def latest(self, limit: int = 20) -> List[sqlite3.Row]:
        """Newest indexed files (shown when someone opens inline mode with no text)."""
        return self.conn.execute("SELECT * FROM files ORDER BY id DESC LIMIT ?", (limit,)).fetchall()

    def vocabulary(self, limit_rows: int = 20000) -> List[str]:
        """Unique words of the newest files, used for spelling suggestions."""
        words = set()
        rows = self.conn.execute(
            "SELECT search_text FROM files ORDER BY id DESC LIMIT ?", (limit_rows,)
        )
        for row in rows:
            for word in row["search_text"].split():
                if 4 <= len(word) <= 20 and word.isascii() and not word.isdigit():
                    words.add(word)
        return sorted(words)

    # ------------------------------------------------------------------
    # Searching
    # ------------------------------------------------------------------

    def search(self, tokens: Sequence[str], ftype: str = "all",
               limit: int = 8, offset: int = 0) -> Tuple[List[sqlite3.Row], int]:
        """
        Find files whose name or caption contains every word in ``tokens``.

        Strategy:
        1. Try the fast FTS5 index (whole-word prefix match) when possible.
        2. If that finds nothing, fall back to a substring ``LIKE`` search,
           which also catches cases such as "s01 e02" -> "S01E02".

        Returns ``(rows_for_this_page, total_match_count)``.
        """
        if not tokens:
            return [], 0
        types = TYPE_GROUPS.get(ftype)

        if self.fts_enabled and all(t.isascii() for t in tokens):
            match = " ".join(f'"{t}"*' for t in tokens)
            rows, total = self._run_search(
                "FROM files f JOIN files_fts ON files_fts.rowid = f.id "
                "WHERE files_fts MATCH ?", [match], types, limit, offset,
            )
            if total:
                return rows, total

        like_sql = " AND ".join("f.search_text LIKE ? ESCAPE '\\'" for _ in tokens)
        params = [f"%{escape_like(t)}%" for t in tokens]
        return self._run_search(f"FROM files f WHERE {like_sql}", params, types, limit, offset)

    def _run_search(self, base: str, params: list, types: Optional[Sequence[str]],
                    limit: int, offset: int) -> Tuple[List[sqlite3.Row], int]:
        """Append the optional type filter, then count and fetch one page."""
        params = list(params)
        if types:
            base += f" AND f.file_type IN ({','.join('?' * len(types))})"
            params += list(types)
        total = self.conn.execute(f"SELECT COUNT(*) {base}", params).fetchone()[0]
        rows = self.conn.execute(
            f"SELECT f.* {base} ORDER BY f.id DESC LIMIT ? OFFSET ?",
            params + [limit, offset],
        ).fetchall()
        return rows, total

    # ------------------------------------------------------------------
    # Search sessions (short tokens used inside button callback data)
    # ------------------------------------------------------------------

    def create_search(self, user_id: int, query: str, ftype: str = "all") -> str:
        token = secrets.token_urlsafe(6)
        self.conn.execute(
            "INSERT INTO searches(token, user_id, query, ftype, created_at) VALUES(?,?,?,?,?)",
            (token, user_id, query[:200], ftype, int(time.time())),
        )
        self.conn.commit()
        return token

    def get_search(self, token: str) -> Optional[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM searches WHERE token=?", (token,)).fetchone()

    def set_search_type(self, token: str, ftype: str) -> None:
        self.conn.execute("UPDATE searches SET ftype=? WHERE token=?", (ftype, token))
        self.conn.commit()

    def cleanup_searches(self, max_age_seconds: int = 6 * 3600) -> None:
        self.conn.execute(
            "DELETE FROM searches WHERE created_at < ?", (int(time.time()) - max_age_seconds,)
        )
        self.conn.commit()

    def record_missed(self, query: str, user_id: int) -> None:
        self.conn.execute(
            "INSERT INTO missed_searches(query, hits, last_user, last_at) VALUES(?,1,?,?) "
            "ON CONFLICT(query) DO UPDATE SET hits = hits + 1, last_user=excluded.last_user, "
            "last_at=excluded.last_at",
            (query[:120], user_id, int(time.time())),
        )
        self.conn.commit()

    def top_missed(self, limit: int = 15) -> List[sqlite3.Row]:
        return self.conn.execute(
            "SELECT query, hits FROM missed_searches ORDER BY hits DESC, last_at DESC LIMIT ?",
            (limit,),
        ).fetchall()

    # ------------------------------------------------------------------
    # Users, chats and channels
    # ------------------------------------------------------------------

    def upsert_user(self, user_id: int, first_name: str, username: str) -> None:
        self.conn.execute(
            "INSERT INTO users(user_id, first_name, username, last_seen) VALUES(?,?,?,?) "
            "ON CONFLICT(user_id) DO UPDATE SET first_name=excluded.first_name, "
            "username=excluded.username, active=1, last_seen=excluded.last_seen",
            (user_id, first_name or "", username or "", int(time.time())),
        )
        self.conn.commit()

    def set_user_active(self, user_id: int, active: bool) -> None:
        self.conn.execute("UPDATE users SET active=? WHERE user_id=?", (int(active), user_id))
        self.conn.commit()

    def is_banned(self, user_id: int) -> bool:
        row = self.conn.execute("SELECT banned FROM users WHERE user_id=?", (user_id,)).fetchone()
        return bool(row and row["banned"])

    def set_banned(self, user_id: int, banned: bool, reason: str = "") -> None:
        # The user may never have talked to the bot; create a stub row first.
        self.conn.execute("INSERT OR IGNORE INTO users(user_id) VALUES(?)", (user_id,))
        self.conn.execute(
            "UPDATE users SET banned=?, ban_reason=? WHERE user_id=?",
            (int(banned), reason[:200], user_id),
        )
        self.conn.commit()

    # ------------------------------------------------------------------
    # Premium (time limited)
    # ------------------------------------------------------------------

    def add_premium(self, user_id: int, days: int) -> int:
        """
        Give (or extend) premium.  Remaining time is kept, so adding 30 days
        to someone who still has 10 days left results in 40 days.
        Returns the new expiry as a unix timestamp.
        """
        self.conn.execute("INSERT OR IGNORE INTO users(user_id) VALUES(?)", (user_id,))
        row = self.conn.execute(
            "SELECT premium_until FROM users WHERE user_id=?", (user_id,)).fetchone()
        start = max(int(time.time()), row["premium_until"] or 0)
        until = start + days * 86400
        self.conn.execute("UPDATE users SET premium_until=? WHERE user_id=?", (until, user_id))
        self.conn.commit()
        return until

    def remove_premium(self, user_id: int) -> None:
        self.conn.execute("UPDATE users SET premium_until=0 WHERE user_id=?", (user_id,))
        self.conn.commit()

    def premium_until(self, user_id: int) -> int:
        """Expiry timestamp, or 0 when the user is not premium (any more)."""
        row = self.conn.execute(
            "SELECT premium_until FROM users WHERE user_id=?", (user_id,)).fetchone()
        until = (row["premium_until"] or 0) if row else 0
        return until if until > time.time() else 0

    def is_premium(self, user_id: int) -> bool:
        return self.premium_until(user_id) > 0

    def premium_users(self) -> List[sqlite3.Row]:
        return self.conn.execute(
            "SELECT user_id, first_name, username, premium_until FROM users "
            "WHERE premium_until > ? ORDER BY premium_until", (int(time.time()),)).fetchall()

    def daily_count(self, user_id: int) -> int:
        """Files delivered to this user today (UTC day)."""
        row = self.conn.execute(
            "SELECT count FROM daily_usage WHERE user_id=? AND day=?",
            (user_id, time.strftime("%Y-%m-%d", time.gmtime()))).fetchone()
        return row["count"] if row else 0

    def bump_daily(self, user_id: int) -> None:
        day = time.strftime("%Y-%m-%d", time.gmtime())
        self.conn.execute(
            "INSERT INTO daily_usage(user_id, day, count) VALUES(?,?,1) "
            "ON CONFLICT(user_id, day) DO UPDATE SET count = count + 1", (user_id, day))
        self.conn.execute("DELETE FROM daily_usage WHERE day < ?",
                          (time.strftime("%Y-%m-%d", time.gmtime(time.time() - 3 * 86400)),))
        self.conn.commit()

    # ------------------------------------------------------------------
    # TMDB cache
    # ------------------------------------------------------------------

    def cache_get(self, key: str) -> Optional[str]:
        row = self.conn.execute("SELECT data FROM tmdb_cache WHERE key=?", (key,)).fetchone()
        return row["data"] if row else None

    def cache_set(self, key: str, data: str) -> None:
        self.conn.execute("INSERT OR REPLACE INTO tmdb_cache(key, data) VALUES(?,?)", (key, data))
        self.conn.commit()

    def upsert_chat(self, chat_id: int, title: str, chat_type: str, active: bool = True) -> None:
        self.conn.execute(
            "INSERT INTO chats(chat_id, title, chat_type, active) VALUES(?,?,?,?) "
            "ON CONFLICT(chat_id) DO UPDATE SET title=excluded.title, "
            "chat_type=excluded.chat_type, active=excluded.active",
            (chat_id, title or "", chat_type, int(active)),
        )
        self.conn.commit()

    def chat_autofilter(self, chat_id: int) -> bool:
        row = self.conn.execute(
            "SELECT autofilter FROM chats WHERE chat_id=?", (chat_id,)
        ).fetchone()
        return True if row is None else bool(row["autofilter"])

    def set_chat_autofilter(self, chat_id: int, enabled: bool) -> None:
        self.conn.execute("UPDATE chats SET autofilter=? WHERE chat_id=?", (int(enabled), chat_id))
        self.conn.commit()

    def mark_inactive(self, target_id: int) -> None:
        """Flag a user or a group as unreachable (blocked bot, removed, ...)."""
        self.conn.execute("UPDATE users SET active=0 WHERE user_id=?", (target_id,))
        self.conn.execute("UPDATE chats SET active=0 WHERE chat_id=?", (target_id,))
        self.conn.commit()

    def broadcast_targets(self, audience: str = "all") -> List[int]:
        """IDs that should receive a broadcast: 'users', 'groups' or 'all'."""
        targets: List[int] = []
        if audience in ("users", "all"):
            targets += [r[0] for r in self.conn.execute(
                "SELECT user_id FROM users WHERE active=1 AND banned=0")]
        if audience in ("groups", "all"):
            targets += [r[0] for r in self.conn.execute(
                "SELECT chat_id FROM chats WHERE active=1")]
        return list(dict.fromkeys(targets))

    def add_source_channel(self, chat_id: int, title: str, added_by: int) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO source_channels(chat_id, title, added_by) VALUES(?,?,?)",
            (chat_id, title, added_by),
        )
        self.conn.commit()

    def remove_source_channel(self, chat_id: int) -> bool:
        cur = self.conn.execute("DELETE FROM source_channels WHERE chat_id=?", (chat_id,))
        self.conn.commit()
        return cur.rowcount > 0

    def source_channels(self) -> List[sqlite3.Row]:
        return self.conn.execute(
            "SELECT chat_id, title FROM source_channels ORDER BY title").fetchall()

    def is_indexable_channel(self, chat_id: int) -> bool:
        """
        A channel is indexed when it is registered.  If the admin has not
        registered any channel yet, every channel the bot can see is indexed,
        which keeps the first-time setup simple.
        """
        configured = self.conn.execute("SELECT COUNT(*) FROM source_channels").fetchone()[0]
        if not configured:
            return True
        return bool(self.conn.execute(
            "SELECT 1 FROM source_channels WHERE chat_id=?", (chat_id,)).fetchone())

    # ------------------------------------------------------------------
    # Auto delete queue
    # ------------------------------------------------------------------

    def schedule_delete(self, chat_id: int, message_id: int, seconds: int) -> None:
        self.conn.execute(
            "INSERT INTO scheduled_deletes(chat_id, message_id, delete_at) VALUES(?,?,?)",
            (chat_id, message_id, int(time.time()) + max(1, seconds)),
        )
        self.conn.commit()

    def due_deletes(self) -> List[sqlite3.Row]:
        return self.conn.execute(
            "SELECT id, chat_id, message_id FROM scheduled_deletes WHERE delete_at <= ? LIMIT 100",
            (int(time.time()),),
        ).fetchall()

    def remove_scheduled(self, ids: Sequence[int]) -> None:
        self.conn.executemany("DELETE FROM scheduled_deletes WHERE id=?", [(i,) for i in ids])
        self.conn.commit()

    # ------------------------------------------------------------------
    # Counters and statistics
    # ------------------------------------------------------------------

    def bump(self, key: str, amount: int = 1) -> None:
        self.conn.execute(
            "INSERT INTO meta(key, value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value = value + excluded.value",
            (key, amount),
        )
        self.conn.commit()

    def stats(self) -> Dict[str, object]:
        q = lambda sql: self.conn.execute(sql).fetchone()[0]  # noqa: E731
        by_type = {r["file_type"]: r["c"] for r in self.conn.execute(
            "SELECT file_type, COUNT(*) AS c FROM files GROUP BY file_type ORDER BY c DESC")}
        meta = {r["key"]: r["value"] for r in self.conn.execute("SELECT key, value FROM meta")}
        return {
            "files": q("SELECT COUNT(*) FROM files"),
            "by_type": by_type,
            "downloads": q("SELECT COALESCE(SUM(downloads),0) FROM files"),
            "users": q("SELECT COUNT(*) FROM users WHERE active=1"),
            "blocked": q("SELECT COUNT(*) FROM users WHERE active=0"),
            "banned": q("SELECT COUNT(*) FROM users WHERE banned=1"),
            "groups": q("SELECT COUNT(*) FROM chats WHERE active=1"),
            "channels": q("SELECT COUNT(*) FROM source_channels"),
            "searches": meta.get("searches", 0),
            "missed": q("SELECT COUNT(*) FROM missed_searches"),
            "fts": self.fts_enabled,
            "engine": "SQLite (FTS5)" if self.fts_enabled else "SQLite (LIKE)",
        }


class AsyncAdapter:
    """
    Makes the synchronous SQLite ``Database`` look like the async MongoDB one.

    ``main.py`` always writes ``await db.some_method(...)``.  For MongoDB that
    is natural.  For SQLite this adapter wraps every method in a coroutine, so
    the rest of the bot does not care which storage engine is active.  (SQLite
    calls finish in well under a millisecond, so running them directly inside
    the coroutine is fine.)
    """

    def __init__(self, backend: Database) -> None:
        self._backend = backend
        self.name = "SQLite"
        self.fts_enabled = backend.fts_enabled

    async def init(self) -> None:
        """Nothing to prepare for SQLite (the schema is created in __init__)."""

    def __getattr__(self, attr):
        target = getattr(self._backend, attr)
        if not callable(target):
            return target

        async def call(*args, **kwargs):
            return target(*args, **kwargs)

        return call

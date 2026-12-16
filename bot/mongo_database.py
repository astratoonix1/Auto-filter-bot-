"""
MongoDB storage backend (optional).

Why use MongoDB instead of the default SQLite file?
---------------------------------------------------
* Free hosting plans (Render, Railway, Koyeb ...) often have NO persistent
  disk.  A SQLite file is wiped at every redeploy, so you lose the index,
  premium users and bans.  A free MongoDB Atlas cluster keeps the data safe.
* The data survives even if you move the bot to another server.

How it is selected
------------------
Set ``MONGO_URI`` in your ``.env``.  When it is empty the bot uses SQLite.

How it works
------------
This class offers exactly the same methods as ``database.Database`` but all
of them are ``async`` (they use the ``motor`` driver), so a slow network
never freezes the bot.  Rows are returned as plain dictionaries, which the
rest of the bot reads in the same way as SQLite rows (``row["file_name"]``).

Search note: MongoDB has no built-in "contains words" search that behaves
like our SQLite version, so every search word is matched as a case-insensitive
substring of the normalised ``search_text`` field.  This is fast enough for
tens of thousands of files.  For several hundred thousand files, consider
MongoDB Atlas Search.
"""

from __future__ import annotations

import logging
import re
import secrets
import time
from typing import Dict, List, Optional, Sequence, Tuple

from motor.motor_asyncio import AsyncIOMotorClient
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from .utils import TYPE_GROUPS, normalize

log = logging.getLogger("autofilter.mongo")


def _user_defaults() -> dict:
    """Fields every user document must have (used with $setOnInsert)."""
    return {"first_name": "", "username": "", "active": 1, "banned": 0, "ban_reason": "",
            "searches": 0, "last_seen": 0, "premium_until": 0}


class MongoDatabase:
    """Async MongoDB implementation of the bot's storage interface."""

    name = "MongoDB"
    fts_enabled = False

    def __init__(self, uri: str, db_name: str = "autofilter") -> None:
        self.client = AsyncIOMotorClient(uri, serverSelectionTimeoutMS=10000)
        self.db = self.client[db_name]

    async def init(self) -> None:
        """Check the connection and create indexes (safe to run every start)."""
        await self.client.admin.command("ping")          # Fail fast on a wrong URI.
        await self.db.files.create_index([("chat_id", 1), ("message_id", 1)], unique=True)
        await self.db.files.create_index("file_unique_id")
        await self.db.files.create_index("downloads")
        await self.db.files.create_index([("id", -1)])
        await self.db.scheduled_deletes.create_index("delete_at")
        await self.db.searches.create_index("created_at")
        await self.db.missed_searches.create_index([("hits", -1)])
        log.info("MongoDB connected, indexes ready.")

    async def _next_id(self, name: str) -> int:
        """Auto-increment integer ids (callback data and deep links need ints)."""
        doc = await self.db.counters.find_one_and_update(
            {"_id": name}, {"$inc": {"seq": 1}}, upsert=True,
            return_document=ReturnDocument.AFTER)
        return doc["seq"]

    # ------------------------------------------------------------------
    # Files
    # ------------------------------------------------------------------

    async def upsert_file(self, chat_id: int, message_id: int, info: dict,
                          caption: str) -> Tuple[str, int]:
        """Same contract as the SQLite version: added / updated / duplicate."""
        fields = {
            "file_id": info["file_id"], "file_unique_id": info["file_unique_id"],
            "file_name": info["file_name"], "caption": caption,
            "file_type": info["file_type"], "file_size": info["file_size"],
            "mime_type": info["mime_type"],
            "search_text": normalize(f"{info['file_name']} {caption[:1000]}"),
        }
        existing = await self.db.files.find_one(
            {"chat_id": chat_id, "message_id": message_id}, {"id": 1})
        if existing:
            await self.db.files.update_one({"_id": existing["_id"]}, {"$set": fields})
            return "updated", existing["id"]

        unique_id = info["file_unique_id"]
        if unique_id:
            dup = await self.db.files.find_one({"file_unique_id": unique_id}, {"id": 1})
            if dup:
                return "duplicate", dup["id"]

        new_id = await self._next_id("files")
        try:
            await self.db.files.insert_one({
                "_id": new_id, "id": new_id, "chat_id": chat_id, "message_id": message_id,
                **fields, "downloads": 0, "added_at": int(time.time())})
        except DuplicateKeyError:                       # Two updates raced each other.
            return "duplicate", 0
        return "added", new_id

    async def get_file(self, record_id: int) -> Optional[dict]:
        return await self.db.files.find_one({"_id": record_id})

    async def delete_file(self, record_id: int) -> bool:
        result = await self.db.files.delete_one({"_id": record_id})
        return result.deleted_count > 0

    async def bump_download(self, record_id: int) -> None:
        await self.db.files.update_one({"_id": record_id}, {"$inc": {"downloads": 1}})

    async def popular(self, limit: int = 10) -> List[dict]:
        cursor = self.db.files.find({"downloads": {"$gt": 0}}).sort(
            [("downloads", -1), ("id", -1)]).limit(limit)
        return await cursor.to_list(limit)

    async def latest(self, limit: int = 20) -> List[dict]:
        return await self.db.files.find().sort("id", -1).limit(limit).to_list(limit)

    async def vocabulary(self, limit_rows: int = 20000) -> List[str]:
        words = set()
        cursor = self.db.files.find({}, {"search_text": 1}).sort("id", -1).limit(limit_rows)
        async for doc in cursor:
            for word in (doc.get("search_text") or "").split():
                if 4 <= len(word) <= 20 and word.isascii() and not word.isdigit():
                    words.add(word)
        return sorted(words)

    # ------------------------------------------------------------------
    # Searching
    # ------------------------------------------------------------------

    async def search(self, tokens: Sequence[str], ftype: str = "all",
                     limit: int = 8, offset: int = 0) -> Tuple[List[dict], int]:
        """Every word must appear in ``search_text`` (substring, any order)."""
        if not tokens:
            return [], 0
        query: Dict = {"$and": [{"search_text": {"$regex": re.escape(t)}} for t in tokens]}
        types = TYPE_GROUPS.get(ftype)
        if types:
            query["file_type"] = {"$in": list(types)}
        total = await self.db.files.count_documents(query)
        cursor = self.db.files.find(query).sort("id", -1).skip(offset).limit(limit)
        return await cursor.to_list(limit), total

    # ------------------------------------------------------------------
    # Search sessions and missed searches
    # ------------------------------------------------------------------

    async def create_search(self, user_id: int, query: str, ftype: str = "all") -> str:
        token = secrets.token_urlsafe(6)
        await self.db.searches.insert_one({
            "_id": token, "user_id": user_id, "query": query[:200],
            "ftype": ftype, "created_at": int(time.time())})
        return token

    async def get_search(self, token: str) -> Optional[dict]:
        return await self.db.searches.find_one({"_id": token})

    async def set_search_type(self, token: str, ftype: str) -> None:
        await self.db.searches.update_one({"_id": token}, {"$set": {"ftype": ftype}})

    async def cleanup_searches(self, max_age_seconds: int = 6 * 3600) -> None:
        await self.db.searches.delete_many({"created_at": {"$lt": int(time.time()) - max_age_seconds}})

    async def record_missed(self, query: str, user_id: int) -> None:
        key = query[:120]
        await self.db.missed_searches.update_one(
            {"_id": key},
            {"$inc": {"hits": 1}, "$set": {"last_user": user_id, "last_at": int(time.time())},
             "$setOnInsert": {"query": key}},
            upsert=True)

    async def top_missed(self, limit: int = 15) -> List[dict]:
        cursor = self.db.missed_searches.find().sort([("hits", -1), ("last_at", -1)]).limit(limit)
        return await cursor.to_list(limit)

    # ------------------------------------------------------------------
    # Users, premium, bans
    # ------------------------------------------------------------------

    async def _ensure_user(self, user_id: int, **set_fields) -> None:
        """Create the user document if needed and apply ``set_fields``."""
        defaults = {k: v for k, v in _user_defaults().items() if k not in set_fields}
        defaults.update(user_id=user_id, joined_at=int(time.time()))
        update = {"$setOnInsert": defaults}
        if set_fields:
            update["$set"] = set_fields
        await self.db.users.update_one({"_id": user_id}, update, upsert=True)

    async def upsert_user(self, user_id: int, first_name: str, username: str) -> None:
        await self._ensure_user(user_id, first_name=first_name or "", username=username or "",
                                active=1, last_seen=int(time.time()))

    async def set_user_active(self, user_id: int, active: bool) -> None:
        await self.db.users.update_one({"_id": user_id}, {"$set": {"active": int(active)}})

    async def is_banned(self, user_id: int) -> bool:
        doc = await self.db.users.find_one({"_id": user_id}, {"banned": 1})
        return bool(doc and doc.get("banned"))

    async def set_banned(self, user_id: int, banned: bool, reason: str = "") -> None:
        await self._ensure_user(user_id, banned=int(banned), ban_reason=reason[:200])

    async def add_premium(self, user_id: int, days: int) -> int:
        doc = await self.db.users.find_one({"_id": user_id}, {"premium_until": 1})
        start = max(int(time.time()), (doc or {}).get("premium_until", 0) or 0)
        until = start + days * 86400
        await self._ensure_user(user_id, premium_until=until)
        return until

    async def remove_premium(self, user_id: int) -> None:
        await self.db.users.update_one({"_id": user_id}, {"$set": {"premium_until": 0}})

    async def premium_until(self, user_id: int) -> int:
        doc = await self.db.users.find_one({"_id": user_id}, {"premium_until": 1})
        until = (doc or {}).get("premium_until", 0) or 0
        return until if until > time.time() else 0

    async def is_premium(self, user_id: int) -> bool:
        return await self.premium_until(user_id) > 0

    async def premium_users(self) -> List[dict]:
        cursor = self.db.users.find({"premium_until": {"$gt": int(time.time())}}).sort("premium_until", 1)
        return await cursor.to_list(200)

    async def daily_count(self, user_id: int) -> int:
        doc = await self.db.daily_usage.find_one(
            {"_id": f"{user_id}:{time.strftime('%Y-%m-%d', time.gmtime())}"})
        return doc["count"] if doc else 0

    async def bump_daily(self, user_id: int) -> None:
        day = time.strftime("%Y-%m-%d", time.gmtime())
        await self.db.daily_usage.update_one(
            {"_id": f"{user_id}:{day}"},
            {"$inc": {"count": 1}, "$setOnInsert": {"user_id": user_id, "day": day}}, upsert=True)
        old = time.strftime("%Y-%m-%d", time.gmtime(time.time() - 3 * 86400))
        await self.db.daily_usage.delete_many({"day": {"$lt": old}})

    # ------------------------------------------------------------------
    # TMDB cache
    # ------------------------------------------------------------------

    async def cache_get(self, key: str) -> Optional[str]:
        doc = await self.db.tmdb_cache.find_one({"_id": key})
        return doc["data"] if doc else None

    async def cache_set(self, key: str, data: str) -> None:
        await self.db.tmdb_cache.replace_one({"_id": key}, {"_id": key, "data": data}, upsert=True)

    # ------------------------------------------------------------------
    # Chats, channels, broadcast targets
    # ------------------------------------------------------------------

    async def upsert_chat(self, chat_id: int, title: str, chat_type: str, active: bool = True) -> None:
        await self.db.chats.update_one(
            {"_id": chat_id},
            {"$set": {"chat_id": chat_id, "title": title or "", "chat_type": chat_type,
                      "active": int(active)},
             "$setOnInsert": {"autofilter": 1}}, upsert=True)

    async def chat_autofilter(self, chat_id: int) -> bool:
        doc = await self.db.chats.find_one({"_id": chat_id}, {"autofilter": 1})
        return True if doc is None else bool(doc.get("autofilter", 1))

    async def set_chat_autofilter(self, chat_id: int, enabled: bool) -> None:
        await self.db.chats.update_one({"_id": chat_id}, {"$set": {"autofilter": int(enabled)}})

    async def mark_inactive(self, target_id: int) -> None:
        await self.db.users.update_one({"_id": target_id}, {"$set": {"active": 0}})
        await self.db.chats.update_one({"_id": target_id}, {"$set": {"active": 0}})

    async def broadcast_targets(self, audience: str = "all") -> List[int]:
        targets: List[int] = []
        if audience in ("users", "all"):
            async for doc in self.db.users.find({"active": 1, "banned": {"$ne": 1}}, {"_id": 1}):
                targets.append(doc["_id"])
        if audience in ("groups", "all"):
            async for doc in self.db.chats.find({"active": 1}, {"_id": 1}):
                targets.append(doc["_id"])
        return list(dict.fromkeys(targets))

    async def add_source_channel(self, chat_id: int, title: str, added_by: int) -> None:
        await self.db.source_channels.replace_one(
            {"_id": chat_id},
            {"_id": chat_id, "chat_id": chat_id, "title": title, "added_by": added_by}, upsert=True)

    async def remove_source_channel(self, chat_id: int) -> bool:
        result = await self.db.source_channels.delete_one({"_id": chat_id})
        return result.deleted_count > 0

    async def source_channels(self) -> List[dict]:
        return await self.db.source_channels.find().sort("title", 1).to_list(500)

    async def is_indexable_channel(self, chat_id: int) -> bool:
        if await self.db.source_channels.count_documents({}) == 0:
            return True                                  # None registered -> index all.
        return await self.db.source_channels.find_one({"_id": chat_id}) is not None

    # ------------------------------------------------------------------
    # Auto delete queue
    # ------------------------------------------------------------------

    async def schedule_delete(self, chat_id: int, message_id: int, seconds: int) -> None:
        await self.db.scheduled_deletes.insert_one({
            "chat_id": chat_id, "message_id": message_id,
            "delete_at": int(time.time()) + max(1, seconds)})

    async def due_deletes(self) -> List[dict]:
        cursor = self.db.scheduled_deletes.find({"delete_at": {"$lte": int(time.time())}}).limit(100)
        return [{"id": d["_id"], "chat_id": d["chat_id"], "message_id": d["message_id"]}
                async for d in cursor]

    async def remove_scheduled(self, ids: Sequence) -> None:
        await self.db.scheduled_deletes.delete_many({"_id": {"$in": list(ids)}})

    # ------------------------------------------------------------------
    # Counters and statistics
    # ------------------------------------------------------------------

    async def bump(self, key: str, amount: int = 1) -> None:
        await self.db.meta.update_one({"_id": key}, {"$inc": {"value": amount}}, upsert=True)

    async def stats(self) -> Dict[str, object]:
        by_type = {}
        async for doc in self.db.files.aggregate(
                [{"$group": {"_id": "$file_type", "c": {"$sum": 1}}}, {"$sort": {"c": -1}}]):
            by_type[doc["_id"]] = doc["c"]
        downloads = 0
        async for doc in self.db.files.aggregate([{"$group": {"_id": None, "d": {"$sum": "$downloads"}}}]):
            downloads = doc["d"]
        searches = await self.db.meta.find_one({"_id": "searches"})
        count = lambda coll, flt: coll.count_documents(flt)  # noqa: E731
        return {
            "files": await count(self.db.files, {}),
            "by_type": by_type,
            "downloads": downloads,
            "users": await count(self.db.users, {"active": 1}),
            "blocked": await count(self.db.users, {"active": 0}),
            "banned": await count(self.db.users, {"banned": 1}),
            "groups": await count(self.db.chats, {"active": 1}),
            "channels": await count(self.db.source_channels, {}),
            "searches": searches["value"] if searches else 0,
            "missed": await count(self.db.missed_searches, {}),
            "fts": False,
            "engine": "MongoDB",
        }

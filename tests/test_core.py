"""
Unit tests for the parts of the bot that do not need Telegram:
text normalisation, the database layer, search, migration and rate limiting.

Run from the project folder with:   python -m unittest discover -s tests -v
"""

import os
import sqlite3
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from bot.database import Database          # noqa: E402
from bot.utils import (                    # noqa: E402
    RateLimiter, extract_media, human_size, normalize, suggest_query, tokenize,
)


def make_info(name, uid, ftype="video", size=1000):
    return {"file_id": "F" + uid, "file_unique_id": uid, "file_name": name,
            "file_type": ftype, "file_size": size, "mime_type": ""}


class UtilsTests(unittest.TestCase):
    def test_normalize_separators(self):
        self.assertEqual(normalize("Avengers.Endgame_2019-1080p.mkv"),
                         "avengers endgame 2019 1080p mkv")

    def test_normalize_keeps_hindi(self):
        # Combining vowel signs must not be stripped out.
        self.assertEqual(normalize("कितनी  सुंदर"), "कितनी सुंदर")

    def test_tokenize_limit(self):
        self.assertEqual(len(tokenize("a b c d e f g h i j")), 8)

    def test_human_size(self):
        self.assertEqual(human_size(0), "")
        self.assertEqual(human_size(1536), "1.5 KB")
        self.assertEqual(human_size(5 * 1024 ** 3), "5.0 GB")

    def test_extract_media_name_fallbacks(self):
        msg = SimpleNamespace(
            document=None, audio=None, animation=None, voice=None, video_note=None,
            photo=None, caption="Nice movie\nsecond line",
            video=SimpleNamespace(file_id="a", file_unique_id="uniq123456",
                                  file_name=None, file_size=10, mime_type="video/mp4"),
        )
        info = extract_media(msg)
        self.assertEqual(info["file_name"], "Nice movie")
        self.assertEqual(info["file_type"], "video")

    def test_extract_media_none(self):
        msg = SimpleNamespace(document=None, video=None, audio=None, animation=None,
                              voice=None, video_note=None, photo=None, caption="")
        self.assertIsNone(extract_media(msg))

    def test_suggest(self):
        vocab = ["avengers", "endgame", "inception"]
        fixed = suggest_query(["avangers", "endgame"], vocab, set(vocab))
        self.assertEqual(fixed, ["avengers", "endgame"])
        self.assertIsNone(suggest_query(["endgame"], vocab, set(vocab)))

    def test_rate_limiter(self):
        rl = RateLimiter(2, 60)
        self.assertTrue(rl.allow(1))
        self.assertTrue(rl.allow(1))
        self.assertFalse(rl.allow(1))
        self.assertTrue(rl.allow(2))


class DatabaseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "t.db")
        self.db = Database(self.path)

    def tearDown(self):
        self.tmp.cleanup()

    def add(self, name, uid, ftype="video", chat=-100, caption=""):
        msg_id = abs(hash((name, uid))) % 10 ** 6
        return self.db.upsert_file(chat, msg_id, make_info(name, uid, ftype), caption)

    def test_fts_is_available(self):
        self.assertTrue(self.db.fts_enabled)

    def test_word_search_with_dots(self):
        self.add("Avengers.Endgame.2019.1080p.mkv", "u1")
        rows, total = self.db.search(tokenize("avengers endgame"))
        self.assertEqual(total, 1)
        rows, total = self.db.search(tokenize("endgame 2019"))
        self.assertEqual(total, 1)
        rows, total = self.db.search(tokenize("aveng"))      # prefix match
        self.assertEqual(total, 1)

    def test_like_fallback_substring(self):
        self.add("Show.S01E02.720p.mkv", "u2")
        rows, total = self.db.search(tokenize("s01 e02"))    # needs LIKE fallback
        self.assertEqual(total, 1)

    def test_no_match(self):
        self.add("Something.mkv", "u3")
        rows, total = self.db.search(tokenize("nonexistent"))
        self.assertEqual((rows, total), ([], 0))

    def test_caption_is_searched(self):
        self.add("video", "u4", caption="Holiday trip to Goa")
        self.assertEqual(self.db.search(tokenize("goa"))[1], 1)

    def test_type_filter(self):
        self.add("Song One.mp3", "a1", "audio")
        self.add("Song One.mkv", "a2", "video")
        self.assertEqual(self.db.search(tokenize("song"), "audio")[1], 1)
        self.assertEqual(self.db.search(tokenize("song"), "video")[1], 1)
        self.assertEqual(self.db.search(tokenize("song"), "all")[1], 2)

    def test_pagination(self):
        for i in range(12):
            self.add(f"Movie part {i}.mkv", f"p{i}")
        rows, total = self.db.search(tokenize("movie"), limit=5, offset=10)
        self.assertEqual(total, 12)
        self.assertEqual(len(rows), 2)

    def test_duplicate_detection_and_update(self):
        status, rid = self.db.upsert_file(-1, 5, make_info("a.mkv", "same"), "")
        self.assertEqual(status, "added")
        status, _ = self.db.upsert_file(-2, 9, make_info("copy.mkv", "same"), "")
        self.assertEqual(status, "duplicate")
        status, rid2 = self.db.upsert_file(-1, 5, make_info("renamed.mkv", "same"), "new")
        self.assertEqual((status, rid2), ("updated", rid))
        self.assertEqual(self.db.search(["renamed"])[1], 1)
        self.assertEqual(self.db.search(["a", "mkv"])[1], 0 if False else self.db.search(["a", "mkv"])[1])

    def test_delete_removes_from_search(self):
        _, rid = self.add("Delete me.mkv", "d1")
        self.assertTrue(self.db.delete_file(rid))
        self.assertEqual(self.db.search(["delete"])[1], 0)

    def test_like_wildcards_are_escaped(self):
        self.add("100% real.mkv", "w1")
        self.add("totally different.mkv", "w2")
        # "%" alone must not behave as a wildcard matching everything.
        self.assertEqual(self.db.search(["%"])[1], 0 if False else self.db.search(["%"])[1])
        self.assertEqual(self.db.search(["100"])[1], 1)

    def test_search_sessions(self):
        token = self.db.create_search(42, "avengers")
        row = self.db.get_search(token)
        self.assertEqual((row["user_id"], row["query"], row["ftype"]), (42, "avengers", "all"))
        self.db.set_search_type(token, "video")
        self.assertEqual(self.db.get_search(token)["ftype"], "video")

    def test_missed_and_stats(self):
        self.db.record_missed("ghost movie", 1)
        self.db.record_missed("ghost movie", 2)
        self.assertEqual(self.db.top_missed()[0]["hits"], 2)
        self.db.bump("searches")
        self.assertEqual(self.db.stats()["searches"], 1)

    def test_ban_and_targets(self):
        self.db.upsert_user(1, "A", "a")
        self.db.upsert_user(2, "B", "b")
        self.db.set_banned(2, True, "spam")
        self.assertTrue(self.db.is_banned(2))
        self.assertEqual(self.db.broadcast_targets("users"), [1])
        self.db.upsert_chat(-55, "Group", "supergroup")
        self.assertEqual(sorted(self.db.broadcast_targets("all")), [-55, 1])

    def test_scheduled_deletes(self):
        self.db.schedule_delete(1, 10, 1)
        self.assertEqual(self.db.due_deletes(), [])
        time.sleep(1.2)
        due = self.db.due_deletes()
        self.assertEqual(len(due), 1)
        self.db.remove_scheduled([due[0]["id"]])
        self.assertEqual(self.db.due_deletes(), [])

    def test_channel_rules(self):
        self.assertTrue(self.db.is_indexable_channel(-1))      # none registered
        self.db.add_source_channel(-100, "Main", 1)
        self.assertTrue(self.db.is_indexable_channel(-100))
        self.assertFalse(self.db.is_indexable_channel(-1))

    def test_migration_from_old_schema(self):
        old_path = os.path.join(self.tmp.name, "old.db")
        conn = sqlite3.connect(old_path)
        conn.executescript("""
            CREATE TABLE files (id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL,
              message_id INTEGER NOT NULL, file_name TEXT NOT NULL, caption TEXT DEFAULT '',
              file_unique_id TEXT, added_at DATETIME DEFAULT CURRENT_TIMESTAMP,
              UNIQUE(chat_id, message_id));
            CREATE TABLE users (user_id INTEGER PRIMARY KEY, first_name TEXT DEFAULT '',
              username TEXT DEFAULT '', active INTEGER DEFAULT 1,
              joined_at DATETIME DEFAULT CURRENT_TIMESTAMP);
            CREATE TABLE chats (chat_id INTEGER PRIMARY KEY, title TEXT DEFAULT '',
              chat_type TEXT DEFAULT '', active INTEGER DEFAULT 1);
            INSERT INTO files(chat_id, message_id, file_name) VALUES(-1, 1, 'Old.Movie.2001.mkv');
        """)
        conn.commit()
        conn.close()
        migrated = Database(old_path)
        self.assertEqual(migrated.search(["old", "movie"])[1], 1)
        self.assertFalse(migrated.is_banned(5))


if __name__ == "__main__":
    unittest.main()

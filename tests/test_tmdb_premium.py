"""Tests for title parsing, poster captions and expiring premium."""
import os, sys, tempfile, time, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from bot.database import Database
from bot.tmdb import build_caption, detect_quality, parse_title


class TmdbTests(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(parse_title("Avengers.Endgame.2019.1080p.BluRay.x264.mkv"), ("Avengers Endgame", 2019))
        self.assertEqual(parse_title("[Site.com] Inception (2010) 720p.mp4"), ("Inception", 2010))
        self.assertEqual(parse_title("Joker.1080p.WEBRip.mkv"), ("Joker", None))
        self.assertEqual(parse_title("2012.2009.720p.mkv"), ("2012", 2009))
        self.assertIsNone(parse_title("Show.S01E02.720p.mkv"))

    def test_quality(self):
        self.assertEqual(detect_quality("A.2019.1080p.BluRay.x264.mkv"), "1080p BluRay")

    def test_caption_has_attribution_and_fits(self):
        movie = {"title": "T", "year": "2020", "rating": 7.1, "genres": ["A"], "runtime": 100,
                 "overview": "word " * 500, "poster_url": ""}
        text = build_caption(movie, "T", "720p", "1.0 GB")
        self.assertLessEqual(len(text), 1024)
        self.assertIn("TMDB", text)
        self.assertIn("Get File", build_caption(None, "Unknown (2020)", "", ""))


class PremiumTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(os.path.join(self.tmp.name, "p.db"))

    def tearDown(self):
        self.tmp.cleanup()

    def test_add_extend_remove(self):
        self.assertFalse(self.db.is_premium(7))
        first = self.db.add_premium(7, 10)
        self.assertTrue(self.db.is_premium(7))
        second = self.db.add_premium(7, 30)
        self.assertEqual(second - first, 30 * 86400)      # remaining time is kept
        self.assertEqual(len(self.db.premium_users()), 1)
        self.db.remove_premium(7)
        self.assertFalse(self.db.is_premium(7))

    def test_expiry(self):
        self.db.add_premium(8, 1)
        self.db.conn.execute("UPDATE users SET premium_until=? WHERE user_id=8", (int(time.time()) - 5,))
        self.assertFalse(self.db.is_premium(8))

    def test_daily_usage(self):
        self.assertEqual(self.db.daily_count(5), 0)
        self.db.bump_daily(5); self.db.bump_daily(5)
        self.assertEqual(self.db.daily_count(5), 2)
        self.assertEqual(self.db.daily_count(6), 0)

    def test_cache(self):
        self.assertIsNone(self.db.cache_get("k"))
        self.db.cache_set("k", "{}")
        self.assertEqual(self.db.cache_get("k"), "{}")


if __name__ == "__main__":
    unittest.main()

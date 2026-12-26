"""Every payload reader accepts plain and compressed rows, and skips damaged ones."""

import json
import sqlite3
import tempfile
import unittest
import zlib
from contextlib import closing
from pathlib import Path

from bot_app.match_cache import MatchCache
from tests.test_match_cache import _payload


class PayloadFormatTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "matches.sqlite"
        self.cache = MatchCache(self.path)
        self.addCleanup(self.cache.close)

    def rewrite(self, convert):
        with closing(sqlite3.connect(self.path)) as db:
            for table in ("matches", "match_timelines", "embed_button_states"):
                for rowid, stored in db.execute(f"SELECT rowid, payload FROM {table}").fetchall():
                    db.execute(f"UPDATE {table} SET payload = ? WHERE rowid = ?",
                               (convert(stored), rowid))
            db.commit()

    def read_all(self):
        cache = self.cache
        return (
            cache.get("NA1_1"), cache.get_timeline("NA1_1"),
            cache.load_embed_button_states(), cache.load_embed_button_state(1),
            cache.champion_match_payloads("a", "ahri"), cache.player_match_payloads("a"),
            list(cache.iter_match_payloads()),
            [row[3] for row in cache.ranked_role_matches(0, 3_000_000_000_000, {})],
        )

    def test_plain_compressed_and_damaged_rows(self):
        match, timeline = _payload(), {"info": {"frames": [{}]}, "name": "\u00e9"}
        self.cache.put("NA1_1", "NA1", match)
        self.cache.put_timeline("NA1_1", timeline)
        self.cache.remember_embed_button_state(1, 2, "match", {"text": "\u2b50"})

        def as_text(stored):
            return zlib.decompress(stored).decode() if isinstance(stored, bytes) else stored

        self.rewrite(as_text)
        plain = self.read_all()
        self.assertEqual(plain[:2], (match, timeline))
        self.assertEqual(plain[3], {"kind": "match", "payload": {"text": "\u2b50"}})
        self.assertEqual(plain[4:], ([match], [match], [match], [match["info"]]))
        self.rewrite(lambda stored: zlib.compress(stored.encode(), 6))
        self.assertEqual(self.read_all(), plain)
        self.rewrite(lambda stored: b"not compressed")
        with self.assertLogs("bot_app.match_cache", "WARNING"):
            self.assertEqual(self.read_all(), (None, None, [], None, [], [], [], [{}]))


if __name__ == "__main__":
    unittest.main()

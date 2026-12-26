"""Where the match database files live, and what happens when they are not there."""

import gzip
import sqlite3
import sys
import unittest
from contextlib import closing
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

from bot_app import daily_summary, match_cache, recap_sessions, winrate
from bot_app.match_cache import MatchCache, MatchDatabaseError

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import backup  # noqa: E402


def noon(zone, year=2027, month=1, day=6):
    return int(datetime(year, month, day, 12, tzinfo=ZoneInfo(zone)).timestamp())


NA_OPENING = noon("America/Los_Angeles")
EUW_OPENING = noon("Europe/London")
FIRST_OPENING = noon("Australia/Sydney")
DAY = 86400


def game(match_id, start, *, champion="Ahri", win=True):
    return {
        "metadata": {"matchId": match_id},
        "info": {
            "gameStartTimestamp": start * 1000, "gameEndTimestamp": (start + 1800) * 1000,
            "gameDuration": 1800, "gameVersion": "16.1", "queueId": 420,
            "participants": [
                {"puuid": "me", "teamId": 100, "championName": champion, "win": win},
                {"puuid": "friend", "teamId": 100, "championName": "Lux", "win": win},
                {"puuid": "rival", "teamId": 200, "championName": "Zed", "win": not win},
            ],
        },
    }


def tft(match_id, ended):
    return {"metadata": {"match_id": match_id},
            "info": {"game_datetime": ended * 1000, "game_length": 2000,
                     "participants": [{"puuid": "me", "placement": 1}]}}


class DatabaseFileTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.path = self.root / "season26matches.sqlite"
        self.old = self.root / "matches.sqlite"
        self.legacy = self.root / "legacy.sqlite"
        for name, value in (("MATCH_CACHE_PATH", self.path), ("LEGACY_MATCH_CACHE_PATH", self.legacy)):
            patcher = patch.object(match_cache, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def open(self):
        cache = MatchCache(self.path)
        self.addCleanup(cache.close)
        return cache

    def old_database(self, path):
        with closing(sqlite3.connect(path)) as db:
            db.execute("CREATE TABLE kept (value TEXT)")
            db.commit()

    def test_the_old_name_alone_stops_startup_and_creates_nothing(self):
        self.old_database(self.old)
        with self.assertRaisesRegex(MatchDatabaseError, "has not been renamed"):
            self.open()
        self.assertFalse(self.path.exists())

    def test_both_names_stop_startup(self):
        self.old_database(self.old)
        self.old_database(self.path)
        with self.assertRaisesRegex(MatchDatabaseError, "Both"):
            self.open()

    def test_only_the_older_json_copy_stops_startup(self):
        self.old_database(self.legacy)
        with self.assertRaisesRegex(MatchDatabaseError, "only the old"):
            self.open()
        self.assertFalse(self.path.exists())

    def test_a_first_install_creates_the_database(self):
        self.open()
        self.assertTrue(self.path.exists())

    def test_a_renamed_database_opens_unchanged(self):
        first = MatchCache(self.old)
        first.remember_embed_button_state(1, 2, "winrate", {"a": 1})
        first.close()
        self.old.rename(self.path)
        self.assertEqual(self.open().load_embed_button_state(1)["payload"], {"a": 1})


class SeasonSwitchTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.first = self.root / "season26matches.sqlite"
        self.second = self.root / "season27matches.sqlite"
        self.now = FIRST_OPENING - DAY
        patcher = patch.object(winrate, "clock", SimpleNamespace(time=lambda: self.now))
        patcher.start()
        self.addCleanup(patcher.stop)

    def open(self):
        cache = MatchCache(self.first)
        self.addCleanup(cache.close)
        return cache

    def ids(self, path, table="matches"):
        with closing(sqlite3.connect(path)) as db:
            return {row[0] for row in db.execute(f"SELECT match_id FROM {table}")}

    def both_seasons(self):
        """One game on each side of the switch."""
        cache = self.open()
        cache.put("NA1_1", "NA1", game("NA1_1", NA_OPENING - 3600))
        self.now = NA_OPENING + DAY
        cache.put("NA1_2", "NA1", game("NA1_2", NA_OPENING + 3600, win=False))
        return cache

    def test_the_new_file_appears_at_the_first_opening_without_a_restart(self):
        cache = self.open()
        self.now = FIRST_OPENING - 1
        cache.recent_match_ids("me")
        self.assertFalse(self.second.exists())
        self.now = FIRST_OPENING
        cache.recent_match_ids("me")
        self.assertTrue(self.second.exists())
        self.assertEqual(self.second.stat().st_mode & 0o777, self.first.stat().st_mode & 0o777)

        def schema(path):
            with closing(sqlite3.connect(path)) as db:
                return (db.execute("PRAGMA user_version").fetchone()[0],
                        sorted(db.execute("SELECT type, name FROM sqlite_master").fetchall()))
        self.assertEqual(schema(self.second), schema(self.first))

    def test_a_new_file_that_cannot_open_leaves_2026_working_and_is_retried(self):
        cache = self.open()
        cache.put("NA1_1", "NA1", game("NA1_1", NA_OPENING - 3600))
        self.second.mkdir()  # Stands in for a full disk or a damaged file.
        self.now = NA_OPENING + DAY
        with self.assertLogs("bot_app.match_cache", "ERROR"):
            self.assertEqual(cache.recent_match_ids("me"), ["NA1_1"])
            self.assertFalse(cache.put("NA1_2", "NA1", game("NA1_2", NA_OPENING + 3600)))
        self.assertEqual(self.ids(self.first), {"NA1_1"})
        self.second.rmdir()
        self.assertTrue(cache.put("NA1_2", "NA1", game("NA1_2", NA_OPENING + 3600)))
        self.assertEqual(self.ids(self.second), {"NA1_2"})

    def test_a_game_is_stored_by_its_own_start_and_server(self):
        self.now = NA_OPENING + DAY
        cache = self.open()
        cache.put("NA1_1", "NA1", game("NA1_1", NA_OPENING - 1))
        cache.put("NA1_2", "NA1", game("NA1_2", NA_OPENING))
        cache.put("NA1_3", "NA1", game("NA1_3", NA_OPENING + 1))
        cache.put("EUW1_4", "EUW1", game("EUW1_4", EUW_OPENING))  # Before the NA opening, after its own.
        self.assertEqual(self.ids(self.first), {"NA1_1"})
        self.assertEqual(self.ids(self.second), {"NA1_2", "NA1_3", "EUW1_4"})
        self.assertEqual(self.ids(self.second, "participants"), {"NA1_2", "NA1_3", "EUW1_4"})

    def test_a_restart_before_or_after_the_switch_loses_nothing(self):
        cache = self.open()
        cache.put("NA1_1", "NA1", game("NA1_1", NA_OPENING - 3600))
        cache.close()
        self.assertEqual(self.open().recent_match_ids("me"), ["NA1_1"])
        self.assertFalse(self.second.exists())
        self.now = NA_OPENING + DAY
        restarted = self.open()
        self.assertTrue(self.second.exists())
        restarted.put("NA1_2", "NA1", game("NA1_2", NA_OPENING + 3600))
        restarted.close()
        self.assertEqual(self.open().recent_match_ids("me"), ["NA1_2", "NA1_1"])

    def test_every_read_covers_both_files(self):
        cache = self.both_seasons()
        after = (NA_OPENING + 3 * DAY) * 1000
        self.assertEqual(cache.recent_match_ids("me"), ["NA1_2", "NA1_1"])
        self.assertEqual(cache.recent_match_ids("me", 1), ["NA1_2"])
        self.assertEqual([p["metadata"]["matchId"] for p in cache.player_match_payloads("me")], ["NA1_2", "NA1_1"])
        self.assertEqual([p["metadata"]["matchId"] for p in cache.iter_match_payloads()], ["NA1_1", "NA1_2"])
        self.assertEqual([p["metadata"]["matchId"] for p in cache.champion_match_payloads("me", "Ahri")],
                         ["NA1_1", "NA1_2"])
        stats = cache.champion_stats("me")[0]
        self.assertEqual((stats.champion, stats.games, stats.wins), ("Ahri", 2, 1))
        self.assertEqual(cache.duo_record("me", "friend"), (2, 1))
        self.assertEqual(cache.recent_team_matches("me", 420, after), {"NA1_1": 100, "NA1_2": 100})
        self.assertEqual(cache.prior_encounters("me", after), {"friend": {True}, "rival": {False}})
        self.assertEqual(cache.prior_encounters("me", (NA_OPENING + 1800) * 1000),
                         {"friend": {True}, "rival": {False}})
        self.assertEqual({row[0] for row in cache.ranked_role_matches(0, after, {})}, {"NA1_1", "NA1_2"})
        for match_id in ("NA1_1", "NA1_2"):
            self.assertEqual(cache.get(match_id)["metadata"]["matchId"], match_id)
            self.assertEqual(cache.match_queue_id(match_id), 420)
            self.assertIn(match_id, cache.game_times([match_id]))
            self.assertEqual(cache.champions_played([match_id])[match_id]["me"], "Ahri")

    def test_a_match_in_both_files_counts_once(self):
        cache = self.both_seasons()
        with closing(sqlite3.connect(self.first)) as source, closing(sqlite3.connect(self.second)) as target:
            for table in ("matches", "participants"):
                rows = source.execute(f"SELECT * FROM {table} WHERE match_id = 'NA1_1'").fetchall()
                marks = ",".join("?" * len(rows[0]))
                target.executemany(f"INSERT INTO {table} VALUES ({marks})", rows)
            target.commit()
        self.assertEqual(cache.recent_match_ids("me"), ["NA1_2", "NA1_1"])
        self.assertEqual(len(cache.player_match_payloads("me")), 2)
        self.assertEqual(len(list(cache.iter_match_payloads())), 2)
        self.assertEqual(cache.champion_stats("me")[0].games, 2)
        self.assertEqual(cache.duo_record("me", "friend"), (2, 1))

    def test_timelines_sit_beside_their_match(self):
        cache = self.both_seasons()
        for match_id in ("NA1_1", "NA1_2"):
            self.assertTrue(cache.put_timeline(match_id, {"info": {"frames": [{}]}}))
        self.assertTrue(cache.put_timeline("NA1_9", {"info": {"frames": [
            {"events": [{"realTimestamp": (NA_OPENING - 60) * 1000}]}]}}))
        self.assertEqual(self.ids(self.first, "match_timelines"), {"NA1_1", "NA1_9"})
        self.assertEqual(self.ids(self.second, "match_timelines"), {"NA1_2"})
        self.assertIsNotNone(cache.get_timeline("NA1_2"))

    def test_tft_games_follow_their_start_too(self):
        cache = self.open()
        self.now = NA_OPENING + DAY
        self.assertTrue(cache.put_tft("NA1_7", tft("NA1_7", NA_OPENING + 600)))  # Began before.
        self.assertTrue(cache.put_tft("NA1_8", tft("NA1_8", NA_OPENING + 4000)))
        self.assertEqual(self.ids(self.first, "post_matches"), {"NA1_7"})
        self.assertEqual(self.ids(self.second, "post_matches"), {"NA1_8"})
        self.assertEqual([p["metadata"]["match_id"] for p in cache.player_tft_payloads("me")], ["NA1_8", "NA1_7"])
        self.assertIsNotNone(cache.get_tft("NA1_8"))

    def test_live_lobbies_count_across_the_switch(self):
        cache = self.open()
        lobby = {"me": {"teamId": 100}}
        cache.remember_live_team_games("NA1_1", 420, (NA_OPENING - 60) * 1000, lobby)
        self.now = NA_OPENING + DAY
        found = cache.remember_live_team_games("NA1_2", 420, (NA_OPENING + 60) * 1000, lobby)
        self.assertEqual(found, {"me": {"NA1_2": 100, "NA1_1": 100}})
        self.assertEqual(self.ids(self.second, "live_teammate_history"), {"NA1_2"})

    def test_saved_controls_stay_in_the_first_file_and_expire_into_the_right_one(self):
        cache = self.open()
        cache.remember_embed_button_state(1, 2, "winrate", {"a": 1})
        self.now = NA_OPENING + 2 * DAY
        payload = {"game_type": "lol", "match": game("NA1_5", NA_OPENING + 60)}
        cache.remember_embed_button_state(3, 2, "match", payload)
        self.assertEqual(cache.load_embed_button_state(1)["payload"], {"a": 1})
        self.assertEqual(self.ids(self.second, "post_matches"), {"NA1_5"})
        with closing(sqlite3.connect(self.second)) as db:
            db.execute("DELETE FROM post_matches")
            db.commit()
        self.assertEqual(cache.expire_post_records(10).saved, 1)
        self.assertEqual(self.ids(self.second, "post_matches"), {"NA1_5"})
        self.assertIsNone(cache.load_embed_button_state(3))
        self.assertTrue(cache.has_embed_button_states())

    def test_a_failed_write_across_both_files_leaves_neither(self):
        cache = self.both_seasons()
        with self.assertRaises(RuntimeError):
            with cache._database() as db:
                db.execute("DELETE FROM main.matches")
                db.execute("DELETE FROM s27.matches")
                raise RuntimeError("crash")
        self.assertEqual(cache.recent_match_ids("me"), ["NA1_2", "NA1_1"])

    def test_a_missing_first_file_with_a_later_one_stops_startup(self):
        self.both_seasons().close()
        self.first.unlink()
        with self.assertRaisesRegex(MatchDatabaseError, "is missing although"):
            self.open()
        self.assertFalse(self.first.exists())

    def test_the_backup_holds_both_files(self):
        self.both_seasons().close()
        folder = backup.run(self.root, self.root / "backups")
        for name, match_id in (("season26matches", "NA1_1"), ("season27matches", "NA1_2")):
            restored = self.root / f"{name}.restored"
            restored.write_bytes(gzip.decompress((folder / f"{name}.sqlite.gz").read_bytes()))
            self.assertEqual(self.ids(restored), {match_id})

    def test_a_recap_and_a_session_that_cross_the_switch(self):
        cache = self.open()
        before, after = NA_OPENING - 1200, NA_OPENING + 900
        cache.put("NA1_1", "NA1", game("NA1_1", before - 600, champion="Ahri"))
        self.now = NA_OPENING + DAY
        cache.put("NA1_2", "NA1", game("NA1_2", after, champion="Jinx"))
        self.assertEqual((self.ids(self.first), self.ids(self.second)), ({"NA1_1"}, {"NA1_2"}))
        events = {f"lol:NA1_{n}": {"posted_ms": NA_OPENING * 1000 + n, "players": [{"puuid": "me"}]}
                  for n in (1, 2)}
        with patch.object(daily_summary, "get_match_cache", return_value=cache):
            self.assertTrue(daily_summary._add_game_times(events))
            solo = daily_summary.recap_events(events)["solo"]
        self.assertEqual([(e["match_id"], e["queue_id"], e["players"][0]["champion"]) for e in solo],
                         [("NA1_1", 420, "Ahri"), ("NA1_2", 420, "Jinx")])
        days = recap_sessions.game_days(events)
        self.assertEqual(len(days), 2)
        self.assertEqual(len(set(days.values())), 1)  # One sitting, so one recap day.

    def test_a_lobby_and_its_result_on_opposite_sides_are_one_game(self):
        cache = self.open()
        cache.put("NA1_1", "NA1", game("NA1_1", NA_OPENING - 7200))
        lobby = {puuid: {"teamId": 200} for puuid in ("me", "stranger")}
        cache.remember_live_team_games("NA1_2", 420, (NA_OPENING - 5) * 1000, lobby)
        self.now = NA_OPENING + DAY
        cache.put("NA1_2", "NA1", game("NA1_2", NA_OPENING + 5))
        self.assertEqual(self.ids(self.first, "live_teammate_history"), {"NA1_2"})
        # Looking back from that game finds the one before it, not its own lobby.
        self.assertEqual(cache.prior_encounters("me", (NA_OPENING + 5) * 1000),
                         {"friend": {True}, "rival": {False}})
        self.assertEqual(cache.prior_encounters("me", (NA_OPENING + DAY) * 1000),
                         {"friend": {True}, "rival": {False}})


if __name__ == "__main__":
    unittest.main()

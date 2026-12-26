"""Games without a tracked player stay in memory, and commands about such players still work."""

import asyncio
import random
import sqlite3
import tempfile
import threading
import unittest
from collections import Counter
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from bot_app import match_cache, premades, winrate
from bot_app.commands import champ_builds, champ_roles, matchup_report
from bot_app.commands import winrate as winrate_command
from bot_app.fetch_share import SingleFlight
from bot_app.match_cache import MatchCache
from bot_app.match_history import saved_match_ids
from bot_app.players import Target
from bot_app.store import Account, save_accounts
from tests.support import temporary_state
from tests.test_player_queue import FakeRiot, payload

ME, STRANGER = "tracked", "stranger"
TABLES = ("matches", "participants", "match_timelines", "post_matches", "live_teammate_history")


def track(*puuids):
    save_accounts({str(10**17 + i): Account(str(10**17 + i), puuid, "NA1", f"P{i}#NA1")
                   for i, puuid in enumerate(puuids)})


class Base(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = self.enterContext(temporary_state()) if hasattr(self, "enterContext") else self._state()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "matches.sqlite"
        track(ME)
        self.cache = MatchCache(self.path)
        self.addCleanup(self.cache.close)
        self.riot = FakeRiot(self.cache, {})
        self.riot.client._flights = SingleFlight()
        for module in ("commands.champ_builds", "commands.champ_roles", "commands.matchup_report",
                       "commands.winrate", "match_history", "premades", "lp_history"):
            self.use(f"bot_app.{module}.get_match_cache", return_value=self.cache)
        for module in ("champ_builds", "champ_roles", "matchup_report", "winrate"):
            self.use(f"bot_app.commands.{module}.get_client", return_value=self.riot.client)
        self.use("bot_app.ddragon.item_metadata", return_value={})

    def _state(self):
        context = temporary_state()
        self.addCleanup(context.__exit__, None, None, None)
        return context.__enter__()

    def use(self, target, **options):
        patcher = patch(target, **options)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def disk(self):
        """Every game row in the file, read the way another program would."""
        with closing(sqlite3.connect(self.path)) as db:
            return {table: sorted({row[0] for row in db.execute(f"SELECT match_id FROM {table}")})
                    for table in TABLES}

    def put(self, match_id, *puuids):
        return self.cache.put(match_id, "NA1", payload(match_id, *puuids))


class SavingTests(Base):
    def test_only_games_with_a_tracked_player_reach_the_file(self):
        self.assertTrue(self.put("NA1_1", STRANGER, ME))
        self.assertTrue(self.put("NA1_2", STRANGER, "other"))
        for match_id in ("NA1_1", "NA1_2"):
            self.riot.games[match_id] = (STRANGER,)
            self.riot.client.match_timeline(match_id, "NA1")
        self.assertEqual(self.disk()["matches"], ["NA1_1"])
        self.assertEqual(self.disk()["participants"], ["NA1_1"])
        self.assertEqual(self.disk()["match_timelines"], ["NA1_1"])
        self.assertEqual(set(saved_match_ids(STRANGER)), {"NA1_1", "NA1_2"})
        self.assertIsNotNone(self.cache.get_timeline("NA1_2"))

    def test_an_alt_counts_as_tracked(self):
        save_accounts({"1" * 18: Account("1" * 18, ME, "NA1", "Main#NA1"),
                       "0" * 17 + "1": Account("0" * 17 + "1", "alt", "NA1", "Alt#NA1", "1" * 18, False)})
        self.put("NA1_1", STRANGER, "alt")
        self.assertEqual(self.disk()["matches"], ["NA1_1"])

    def test_a_game_is_saved_when_the_account_list_cannot_be_trusted(self):
        from bot_app import store_accounts
        path = store_accounts.DATA_PATH
        good = path.read_text()
        for number, text in enumerate(("{damaged", "{}", good.replace(ME, "", 1), None)):
            with self.subTest(text=text):
                if text is None:
                    path.unlink()
                else:
                    path.write_text(text)
                store_accounts._tracked_puuid_cache.invalidate()
                self.put(f"NA1_{number}", STRANGER)
                self.assertIn(f"NA1_{number}", self.disk()["matches"])

    def test_a_timeline_that_names_its_players_is_judged_by_them(self):
        frames = {"frames": [{"events": []}]}
        self.cache.put_timeline("NA1_1", {"metadata": {"matchId": "NA1_1", "participants": [ME]}, "info": frames})
        self.cache.put_timeline("NA1_2", {"metadata": {"matchId": "NA1_2", "participants": [STRANGER]}, "info": frames})
        self.assertEqual(self.disk()["match_timelines"], ["NA1_1"])
        self.assertIsNotNone(self.cache.get_timeline("NA1_2"))

    def test_an_added_account_gets_its_looked_up_games_saved_without_another_request(self):
        self.riot.games = {"NA1_1": (STRANGER,), "NA1_2": ("other",)}
        for match_id in self.riot.games:
            self.riot.client.match(match_id, "NA1")
            self.riot.client.match_timeline(match_id, "NA1")
        self.assertEqual(self.disk()["matches"], [])
        asked = sum(self.riot.requests.values())
        track(ME, STRANGER)
        self.riot.client.match("NA1_1", "NA1")
        self.assertEqual(sum(self.riot.requests.values()), asked)
        self.assertEqual(self.disk()["matches"], ["NA1_1"])
        self.assertEqual(self.disk()["participants"], ["NA1_1"])
        self.assertEqual(self.disk()["match_timelines"], ["NA1_1"])
        self.assertEqual(saved_match_ids(STRANGER), ["NA1_1"])

    def test_many_looked_up_games_are_all_saved_after_adding_the_account(self):
        for number in range(250):
            self.put(f"NA1_{number}", STRANGER)
        track(ME, STRANGER)
        for _ in range(4):
            self.assertEqual(len(saved_match_ids(STRANGER)), 250)
        self.assertEqual(len(self.disk()["matches"]), 250)

    def test_removing_an_account_keeps_its_games_and_saves_no_more(self):
        track(ME, "friend")
        self.put("NA1_1", "friend")
        track(ME)
        self.put("NA1_2", "friend")
        self.assertEqual(self.disk()["matches"], ["NA1_1"])
        track(ME, "friend")
        self.assertEqual(len(saved_match_ids("friend")), 2)
        self.assertEqual(self.disk()["matches"], ["NA1_1", "NA1_2"])

    def test_games_saved_earlier_without_a_tracked_player_stay_readable_and_unchanged(self):
        track(STRANGER)
        self.put("NA1_1", STRANGER)
        track(ME)
        before = self.path.read_bytes()
        self.assertIsNotNone(self.cache.get("NA1_1"))
        self.assertEqual(saved_match_ids(STRANGER), ["NA1_1"])
        self.assertEqual(self.path.read_bytes(), before)

    def test_a_damaged_saved_game_is_repaired_in_its_file(self):
        track(STRANGER)
        self.put("NA1_1", STRANGER)
        track(ME)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE matches SET payload = 'broken'")
        self.assertIsNone(self.cache.get("NA1_1"))
        self.put("NA1_1", STRANGER)
        self.assertIsNotNone(self.cache.get("NA1_1"))

    def test_an_expired_post_about_untracked_players_is_not_copied(self):
        for message, puuid in ((1, STRANGER), (2, ME)):
            game = payload(f"NA1_{message}", puuid)
            for offset, record in enumerate((
                ("match", {"game_type": "lol", "match": game}),
                ("live_game", {"game_type": "lol", "game": {
                    "platformId": "NA1", "gameId": 10 + message, "participants": [{"puuid": puuid}]}}),
            )):
                self.cache.remember_embed_button_state(message * 10 + offset, 5, *record)
        batch = self.cache.expire_post_records(1000)
        self.assertEqual(batch.removed, 4)
        self.assertEqual(self.disk()["post_matches"], ["NA1_12", "NA1_2"])

    def test_a_lobby_without_a_tracked_player_is_remembered_in_memory_only(self):
        def lobby(number, *puuids):
            premades.remember_game_partymates({
                "platformId": "NA1", "gameId": number, "gameQueueConfigId": 420, "gameStartTime": 1_790_000_000_000,
                "participants": [{"puuid": p, "teamId": 100} for p in puuids]}, live=True)
        lobby(1, STRANGER, "other")
        lobby(2, ME, "other")
        self.assertEqual(self.disk()["live_teammate_history"], ["NA1_2"])
        self.assertEqual(set(self.cache.recent_live_team_games("other", 420, 1_790_000_000_000)), {"NA1_1", "NA1_2"})

    def test_statistics_over_every_saved_game_leave_out_games_in_memory(self):
        self.put("NA1_1", ME)
        self.put("NA1_2", STRANGER)
        self.assertEqual([p["metadata"]["matchId"] for p in self.cache.iter_match_payloads()], ["NA1_1"])
        found = self.cache.ranked_role_matches(0, 2_000_000_000_000, {})
        self.assertEqual([row[0] for row in found], ["NA1_1"])


class SeasonFileTests(unittest.TestCase):
    def test_each_season_saves_only_tracked_games_and_promotes_into_its_own_file(self):
        opening = winrate.season_year
        with temporary_state(), tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "season26matches.sqlite"
            track(ME)
            with patch.object(match_cache, "MATCH_CACHE_PATH", path), \
                    patch.object(match_cache, "LEGACY_MATCH_CACHE_PATH", Path(folder) / "none"), \
                    patch.object(match_cache, "opened_ranked_years", return_value=(2026, 2027)):
                cache = MatchCache(path)
                try:
                    late = 1_801_000_000_000
                    self.assertEqual((opening("NA1", 1_790_000_000), opening("NA1", late / 1000)), (2026, 2027))
                    for match_id, start in (("NA1_1", 1_790_000_000_000), ("NA1_2", late)):
                        for name, player in (("", ME), ("9", STRANGER)):
                            game = payload(match_id + name, player)
                            game["info"].update(gameStartTimestamp=start, gameEndTimestamp=start + 1_800_000)
                            cache.put(match_id + name, "NA1", game)

                    def files():
                        found = []
                        for year in (26, 27):
                            with closing(sqlite3.connect(Path(folder) / f"season{year}matches.sqlite")) as db:
                                found.append(sorted(row[0] for row in db.execute("SELECT match_id FROM matches")))
                        return found
                    self.assertEqual(files(), [["NA1_1"], ["NA1_2"]])
                    self.assertEqual(len(cache.recent_match_ids(STRANGER)), 2)
                    track(ME, STRANGER)
                    self.assertEqual(cache.recent_match_ids(STRANGER), ["NA1_29", "NA1_19"])
                    self.assertEqual(files(), [["NA1_1", "NA1_19"], ["NA1_2", "NA1_29"]])
                finally:
                    cache.close()


class MemoryTests(Base):
    def held(self):
        return set(self.cache.recent_match_ids(STRANGER))

    def test_games_leave_memory_after_the_time_limit_unless_used(self):
        now = [1000.0]
        with patch.object(match_cache.time, "monotonic", lambda: now[0]):
            self.put("NA1_1", STRANGER)
            self.put("NA1_2", STRANGER)
            now[0] += match_cache.LOOKUP_SECONDS - 1
            self.assertIsNotNone(self.cache.get("NA1_1"))
            now[0] += 2
            self.assertIsNone(self.cache.get("NA1_2"))
            self.assertIsNotNone(self.cache.get("NA1_1"))

    def test_memory_stays_under_the_limit_and_drops_the_longest_unused_first(self):
        def big(number):
            game = payload(f"NA1_{number}", STRANGER)
            game["noise"] = "%x" % random.Random(number).getrandbits(80_000)
            return game
        with patch.object(match_cache, "LOOKUP_BYTES", 400_000):
            for number in range(60):
                self.cache.put(f"NA1_{number}", "NA1", big(number))
                self.assertIsNotNone(self.cache.get("NA1_0"))
            held = self.held()
            self.assertIn("NA1_0", held)
            self.assertIn("NA1_59", held)
            self.assertNotIn("NA1_1", held)
            self.assertLess(self.cache.lookup_bytes(), 450_000)
        self.assertEqual(self.disk()["matches"], [])

    def test_saving_goes_on_when_memory_cannot_be_set_up(self):
        self.cache.close()
        for number in range(10):  # SQLite's limit.
            self.cache._connect().execute(f"ATTACH DATABASE ':memory:' AS full{number}")
        with self.assertLogs("bot_app.match_cache", "ERROR"):
            self.assertTrue(self.put("NA1_1", ME))
            self.assertFalse(self.put("NA1_2", STRANGER))
            self.assertIsNotNone(self.cache.get("NA1_1"))
        self.assertEqual(self.disk()["matches"], ["NA1_1"])

    def test_a_restart_empties_memory(self):
        self.put("NA1_1", STRANGER)
        self.cache.close()
        again = MatchCache(self.path)
        self.addCleanup(again.close)
        self.assertIsNone(again.get("NA1_1"))


class CommandTests(Base):
    """Each report twice: the repeat asks Riot only for the match list."""

    def setUp(self):
        super().setUp()
        self.riot.games = {f"NA1_{n}": (STRANGER, "other") for n in range(1, 13)}

    def details(self):
        return sum(n for path, n in self.riot.requests.items() if not path.endswith("/ids"))

    def check(self, run, games, requests):
        before = self.disk()
        self.assertEqual(run(), games)
        self.assertEqual(self.details(), requests)
        self.riot.requests.clear()
        self.assertEqual(run(), games)
        self.assertEqual(self.details(), 0)
        self.assertEqual(self.disk(), before)
        self.assertEqual(self.disk()["matches"], [])

    def test_winrate(self):
        target = Target(STRANGER, "NA1", "S#1")
        self.check(lambda: winrate_command.load_record(target, None, "All Games", "All Roles", None, None, None)[0], 12, 12)

    def test_roles(self):
        self.check(lambda: len(champ_roles._load_matches(STRANGER, "NA1")[0]), 12, 12)

    def test_builds(self):
        self.use("bot_app.commands.champ_builds.is_boot_item", return_value=False)
        self.check(lambda: champ_builds._load_report(STRANGER, "NA1", "Ashe", "All Games").games, 12, 24)

    def test_laning(self):
        def run():
            games = matchup_report._load_payloads(STRANGER, "NA1", scan_riot=True)
            return len(matchup_report._load_timelines(
                games, STRANGER, "Ashe", "All Games", "ADC", "NA1", fetch_missing=True))
        self.check(run, 12, 24)

    def test_two_people_looking_up_one_player_share_every_download(self):
        results = []
        threads = [threading.Thread(target=lambda: results.append(
            len(champ_roles._load_matches(STRANGER, "NA1")[0]))) for _ in range(3)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(results, [12, 12, 12])
        self.assertEqual(self.details(), 12)

    def test_the_file_is_not_written_at_all_by_a_lookup(self):
        before, stamp = self.path.read_bytes(), self.path.stat().st_mtime_ns
        champ_roles._load_matches(STRANGER, "NA1")
        for match_id in self.riot.games:
            self.riot.client.match_timeline(match_id, "NA1")
        self.assertEqual((self.path.read_bytes(), self.path.stat().st_mtime_ns), (before, stamp))


class RestoredButtonTests(Base):
    """A matchup table clicked after a restart fetches an untracked player's games again."""

    def view(self, puuid=STRANGER, laning=False):
        view = matchup_report.CounterStatsView(
            None, puuid, "Ashe", "All Games", "ADC", False, "S#1", 1, laning=laning, server="NA1")
        view.add_role_buttons()
        return view

    def click(self, events):
        edit = AsyncMock(side_effect=lambda **_: events.append("edit"))
        message = SimpleNamespace(id=5, channel=SimpleNamespace(
            id=6, get_partial_message=Mock(return_value=SimpleNamespace(edit=edit))))
        return SimpleNamespace(
            message=message, edit=edit, user=SimpleNamespace(id=1),
            response=SimpleNamespace(defer=AsyncMock(side_effect=lambda **_: events.append("ack"))),
            followup=SimpleNamespace(send=AsyncMock(side_effect=lambda *_, **__: events.append("told"))),
            edit_original_response=AsyncMock(side_effect=lambda **_: events.append("edit")))

    async def test_an_untracked_players_table_is_fetched_again_after_the_acknowledgement(self):
        self.riot.games = {"NA1_1": (STRANGER,), "NA1_2": (STRANGER,)}
        self.use("bot_app.commands.matchup_report.remember_view_state", new_callable=AsyncMock)
        events = []
        original = self.riot.client._get
        self.riot.client._get = lambda *a, **k: (events.append("riot"), original(*a, **k))[1]
        view, click = self.view(laning=True), self.click(events)
        await view._select_role("ADC")(click)
        self.assertEqual(events[0], "ack")
        self.assertEqual(events[-1], "edit")
        self.assertEqual(len(view.payloads), 2)
        self.assertEqual(set(view.timelines), {"NA1_1", "NA1_2"})
        # The interaction may be over after a long scan, so the post is edited through its channel.
        click.edit.assert_awaited_once()
        click.edit_original_response.assert_not_awaited()

    async def test_simultaneous_clicks_share_one_scan(self):
        self.riot.games = {"NA1_1": (STRANGER,)}
        self.use("bot_app.commands.matchup_report.remember_view_state", new_callable=AsyncMock)
        view = self.view()
        await asyncio.gather(*(view._select_role(role)(self.click([])) for role in ("Top", "ADC", "Mid")))
        self.assertEqual(Counter(self.riot.requests.values()), Counter({1: 2}))

    async def test_a_failed_fetch_leaves_the_post_alone_and_can_be_tried_again(self):
        self.riot.games = {"NA1_1": (STRANGER,)}
        self.use("bot_app.commands.matchup_report.remember_view_state", new_callable=AsyncMock)
        listing = f"/lol/match/v5/matches/by-puuid/{STRANGER}/ids"
        self.riot.failures[listing] = 1
        view, first, second = self.view(), self.click([]), self.click([])
        await view._go_next(first)
        first.edit.assert_not_awaited()
        first.edit_original_response.assert_not_awaited()
        self.assertIn("again", first.followup.send.await_args.args[0])
        await view._go_next(second)
        second.edit.assert_awaited_once()

    async def test_a_tracked_players_table_still_reads_saved_games_only(self):
        self.put("NA1_1", ME)
        self.use("bot_app.commands.matchup_report.remember_view_state", new_callable=AsyncMock)
        view, click = self.view(ME), self.click([])
        await view._select_role("ADC")(click)
        self.assertEqual(sum(self.riot.requests.values()), 0)
        self.assertEqual(len(view.payloads), 1)
        click.edit_original_response.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()

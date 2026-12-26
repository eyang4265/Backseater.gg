"""After time off, every missed game is posted once, in order, and nothing older is."""

import asyncio
import json
import random
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, Mock, patch

import discord

from bot_app import catch_up, daily_summary as daily, deliveries, recap_sessions, tracker
from bot_app import tracker_league, tracker_missed
from bot_app.match_cache import MatchCache
from bot_app.queues import FLEX_QUEUE_ID, SOLO_QUEUE_ID
from bot_app.ranks import RankSnapshot
from bot_app.riot import RiotAPIError
from bot_app.store import (
    Account, PlayerState, TftPlayerState, load_processed_match_ids, load_tracker_state,
    remember_processed_match_ids, save_accounts, save_tft_accounts, save_tft_tracker_state,
    save_tracker_state,
)
from tests.support import patch_all, temporary_state

MINUTE = 60_000
HOUR = 60 * MINUTE
CLIENT_USERS = ("tracker_league", "tracker_tft", "tracker_missed", "tracker_ranks", "ranks", "streaks")


class Crash(BaseException):
    """The process dies here."""


class FakeRiot:
    """Match lists, results and ranks, with the real saved-match database in front."""

    def __init__(self, cache):
        self.cache = cache
        self.games, self.tft = {}, {}
        self.ranks = {}
        self.broken, self.broken_lists = set(), set()
        self.fetched, self.pages = [], []

    @staticmethod
    def _page(games, puuid, start, count, start_time=None, end_time=None):
        mine = [(began, match_id) for match_id, (began, puuids, _payload) in games.items()
                if puuid in puuids and began >= (start_time or 0) * 1000
                and (end_time is None or began < end_time * 1000)]
        return [match_id for _began, match_id in sorted(mine, reverse=True)][start:start + count]

    def match_ids(self, puuid, server, *, start=0, count=20, start_time=None, end_time=None):
        if puuid in self.broken_lists:
            raise RiotAPIError("HTTP 503", status_code=503)
        self.pages.append((puuid, start, count))
        return self._page(self.games, puuid, start, count, start_time, end_time)

    def match(self, match_id, server):
        saved = self.cache.get(match_id)
        if saved is not None:
            return saved
        if match_id in self.broken:
            raise RiotAPIError("HTTP 503", status_code=503)
        self.fetched.append(match_id)
        payload = self.games[match_id][2]
        self.cache.put(match_id, server, payload)
        return payload

    def tft_match_ids(self, puuid, server, *, start=0, count=20):
        return self._page(self.tft, puuid, start, count)

    def tft_match(self, match_id, server):
        return self.tft[match_id][2]

    def league_entries(self, puuid, server):
        rank = self.ranks.get(puuid)
        return [] if rank is None else [{
            "queueType": "RANKED_SOLO_5x5", "tier": rank.tier, "rank": rank.division,
            "leaguePoints": rank.lp, "wins": rank.wins, "losses": rank.losses}]

    def tft_league_entries(self, puuid, server):
        return []


class MissedGamesCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        state = temporary_state()
        self.root = state.__enter__()
        self.addCleanup(state.__exit__, None, None, None)
        self.cache = MatchCache(self.root / "season26matches.sqlite")
        self.addCleanup(self.cache.close)
        self.cache._connect().execute("PRAGMA synchronous = OFF")  # Thousands of saves, no crash safety needed.
        self.riot = FakeRiot(self.cache)
        self.now = int(time.time() * 1000)
        self.stop = self.now - 30 * HOUR
        self.posts, self.texts, self.events = [], {}, []
        self.channel = Mock(id=1, guild=None, send=AsyncMock(side_effect=self.send))
        self.bot = Mock(get_channel=Mock(return_value=self.channel))
        self.pause = AsyncMock()
        for patcher in (
            patch_all("get_client", CLIENT_USERS, return_value=self.riot),
            patch.object(daily, "get_match_cache", return_value=self.cache),
            patch.object(daily, "get_settings", return_value=Mock(announcement_channel_id=1)),
            patch.object(daily, "load_guild_channels", return_value={}),
            patch("bot_app.announce.load_guild_channels", return_value={}),
            patch.object(tracker, "resolve_announcement_channel", AsyncMock(return_value=self.channel)),
            patch_all("build_announcement_embed", ("announce_views", "announce"), self.build),
            patch("bot_app.announce.remember_match_view_state", AsyncMock()),
            patch("bot_app.announce_formatting.ddragon.catalog", return_value=None),
            patch.object(tracker.asyncio, "sleep", self.pause),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        for clear in (tracker_league._LOBBIES.clear, tracker_missed.forget_details,
                      recap_sessions.CHECKS.clear):
            clear()
            self.addCleanup(clear)
        save_accounts({str(n): Account(str(n), f"p{n}", "NA1", f"P{n}#NA1") for n in (1, 2, 3)})
        catch_up.MISSED_PATH.write_text(json.dumps({"ended_after_ms": self.stop}))

    async def build(self, announcement):
        return discord.Embed(title=announcement.match["metadata"].get("matchId")
                             or announcement.match["metadata"]["match_id"], description=announcement.text), None

    async def send(self, **options):
        title = options["embed"].title
        self.posts.append(title)
        self.texts[title] = options["embed"].description
        return Mock(id=10 ** 6 + len(self.posts))

    def play(self, match_id, ended_ms, *puuids, queue=SOLO_QUEUE_ID, win=True, remake=False,
             saved=False, minutes=30):
        """Add one finished game; ``saved`` puts it in the database like the download does."""
        puuids = puuids or ("p1",)
        payload = {"metadata": {"matchId": match_id}, "info": {
            "queueId": queue, "platformId": match_id.partition("_")[0], "gameVersion": "16.24.1",
            "gameDuration": minutes * 60, "gameStartTimestamp": ended_ms - minutes * MINUTE,
            "gameEndTimestamp": ended_ms,
            "participants": [{"puuid": puuid, "teamId": 100, "win": win, "championName": "Jinx",
                              "gameEndedInEarlySurrender": remake} for puuid in puuids]}}
        self.riot.games[match_id] = (ended_ms - minutes * MINUTE, set(puuids), payload)
        if saved:
            self.assertTrue(self.cache.put(match_id, "NA1", payload))

    async def poll(self):
        await tracker.poll_and_announce(self.bot)

    def finished(self):
        return "finished_ms" in json.loads(catch_up.MISSED_PATH.read_text())


class PostingTests(MissedGamesCase):
    async def test_thousands_of_saved_old_games_are_never_posted(self):
        for index in range(3000):
            self.play(f"NA1_{index}", self.stop - (index + 1) * 40 * MINUTE,
                      f"p{index % 3 + 1}", saved=True)
        # Handled before the stop: only a few of the saved games.
        remember_processed_match_ids(f"NA1_{index}" for index in range(5))
        self.play("NA1_9001", self.stop + HOUR, "p1", saved=True)
        self.play("NA1_9002", self.stop + 2 * HOUR, "p2")
        await self.poll()
        self.assertEqual(self.posts, ["NA1_9001", "NA1_9002"])
        self.assertTrue(self.finished())
        for _ in range(3):  # Nor by the regular checks afterwards.
            await self.poll()
        self.assertEqual(self.posts, ["NA1_9001", "NA1_9002"])
        self.play("NA1_9003", self.now, "p3")
        await self.poll()
        self.assertEqual(self.posts[2:], ["NA1_9003"])

    async def test_every_missed_game_is_posted_once_oldest_first(self):
        chance = random.Random(4)
        expected = []
        for index in range(260):  # Far more than one page for the first player.
            match_id = f"{chance.choice(('NA1', 'EUW1'))}_{chance.randrange(10**6)}{index:03}"
            self.play(match_id, self.stop + (index + 1) * 6 * MINUTE, "p1",
                      *(["p2"] if index % 2 else []), *(["p3"] if index % 5 == 0 else []),
                      queue=chance.choice((420, 440, 450, 400)), saved=index % 3 == 0, minutes=5)
            expected.append(match_id)
        await self.poll()
        self.assertEqual(self.posts, expected)
        self.assertIn(("p1", 200, 100), self.riot.pages)
        self.assertEqual(self.pause.await_count, 260)
        self.assertTrue(self.finished())
        self.assertLessEqual(set(expected), load_processed_match_ids())
        self.assertEqual(self.texts[expected[5]].count("op.gg"), 3)  # One post names all three.

    async def test_a_crash_anywhere_never_repeats_or_loses_a_post(self):
        expected = [f"NA1_{index}" for index in range(12)]
        for index, match_id in enumerate(expected):
            self.play(match_id, self.stop + (index + 1) * HOUR, "p1", "p2", saved=index % 2 == 0)
        real = {name: getattr(target, name) for target, name in (
            (deliveries, "queue"), (deliveries, "sent"), (deliveries, "close"),
            (tracker_league, "remember_processed_match_ids"))}

        def dies_after(name, calls):
            count = iter(range(calls))

            def run(*args, **kwargs):
                result = real[name](*args, **kwargs)
                if next(count, None) is None:
                    raise Crash()
                return result
            return run

        for target, name in ((deliveries, "queue"), (tracker_league, "remember_processed_match_ids"),
                             (deliveries, "sent"), (deliveries, "close")):
            with patch.object(target, name, dies_after(name, 1)), self.assertRaises(Crash):
                await self.poll()
            self.assertFalse(self.finished())
            tracker_missed.forget_details()  # A new process remembers nothing.
            tracker_league._LOBBIES.clear()
        await self.poll()
        self.assertEqual(self.posts, expected)
        self.assertTrue(self.finished())

    async def test_a_game_riot_does_not_return_is_retried_and_the_rest_go_out(self):
        for index in range(3):
            self.play(f"NA1_{index}", self.stop + (index + 1) * HOUR, "p1")
        self.riot.broken = {"NA1_1"}
        await self.poll()
        self.assertEqual(self.posts, ["NA1_0", "NA1_2"])
        self.assertFalse(self.finished())
        self.riot.broken = set()
        await self.poll()
        self.assertEqual(self.posts, ["NA1_0", "NA1_2", "NA1_1"])
        self.assertTrue(self.finished())

    async def test_it_gives_up_on_a_game_after_an_hour(self):
        self.play("NA1_1", self.stop + HOUR, "p1")
        self.riot.broken = {"NA1_1"}
        await self.poll()
        saved = json.loads(catch_up.MISSED_PATH.read_text())
        saved["failing_since_ms"] -= HOUR
        catch_up.MISSED_PATH.write_text(json.dumps(saved))
        self.assertFalse(self.finished())
        await self.poll()
        self.assertTrue(self.finished())

    async def test_nothing_is_given_up_while_riot_is_down(self):
        self.play("NA1_1", self.stop + HOUR, "p1")
        self.riot.broken_lists = {"p1", "p2", "p3"}
        await self.poll()
        self.assertNotIn("failing_since_ms", catch_up.MISSED_PATH.read_text())
        self.assertIsNone(recap_sessions.CHECKS.seen_ms())
        self.riot.broken_lists = set()
        await self.poll()
        self.assertEqual(self.posts, ["NA1_1"])

    async def test_a_discord_failure_stops_the_queue_and_keeps_the_order(self):
        for index in range(3):
            self.play(f"NA1_{index}", self.stop + (index + 1) * HOUR, "p1")
        self.channel.send.side_effect = discord.HTTPException(Mock(status=429, reason="x"), "x")
        await self.poll()
        self.assertEqual(self.channel.send.await_count, 1)
        self.channel.send.side_effect = self.send
        with patch.object(deliveries, "_now_ms", return_value=self.now + HOUR):
            await self.poll()
        self.assertEqual(self.posts, ["NA1_0", "NA1_1", "NA1_2"])

    async def test_a_game_that_ends_during_the_catch_up_is_posted_last(self):
        self.play("NA1_1", self.stop + HOUR, "p1")

        async def send(**options):
            if not self.posts:
                self.play("NA1_2", self.now, "p1")
            return await self.send(**options)

        self.channel.send.side_effect = send
        await self.poll()
        self.assertEqual(self.posts, ["NA1_1", "NA1_2"])

    async def test_the_quiet_file_is_ignored_beside_the_missed_one(self):
        catch_up.PATH.write_text("{}")
        self.play("NA1_1", self.stop + HOUR, "p1")
        await self.poll()
        self.assertEqual(self.posts, ["NA1_1"])
        self.assertEqual(catch_up.PATH.read_text(), "{}")

    async def test_a_damaged_file_posts_nothing(self):
        self.play("NA1_1", self.stop + HOUR, "p1")
        for text in ("{", "{}", "[]", '{"ended_after_ms": "x"}'):
            catch_up.MISSED_PATH.write_text(text)
            with self.assertRaises(catch_up.StateFileError):
                await self.poll()
        self.assertEqual(self.posts, [])


class RankTests(MissedGamesCase):
    def setUp(self):
        super().setUp()
        self.before = RankSnapshot("GOLD", "II", 20, 5, 4)

    async def run_with(self, now, *, history=()):
        save_tracker_state({"1": PlayerState(ranks={SOLO_QUEUE_ID: self.before},
                                             history={SOLO_QUEUE_ID: list(history)})})
        self.riot.ranks["p1"] = now
        await self.poll()
        return load_tracker_state()["1"]

    async def test_one_game_with_one_more_result_gets_its_lp(self):
        self.play("NA1_1", self.stop + HOUR, "p1")
        state = await self.run_with(RankSnapshot("GOLD", "II", 41, 6, 4))
        self.assertIn("+21 LP", self.texts["NA1_1"])
        self.assertEqual(state.history[SOLO_QUEUE_ID][-1]["d"], 21)

    async def test_several_games_show_no_lp_and_only_the_last_shows_the_rank(self):
        for index in range(3):
            self.play(f"NA1_{index}", self.stop + (index + 1) * HOUR, "p1")
        state = await self.run_with(RankSnapshot("GOLD", "I", 15, 8, 4))
        self.assertNotIn("LP", "".join(self.texts[f"NA1_{index}"] for index in (0, 1)))
        self.assertNotIn("+", self.texts["NA1_2"])
        self.assertIn("15 LP", self.texts["NA1_2"])
        self.assertEqual([(e["s"], e["d"]) for e in state.history[SOLO_QUEUE_ID]], [("NA1_2", None)])
        self.assertEqual(state.ranks[SOLO_QUEUE_ID].games, 12)

    async def test_nothing_is_shown_when_the_counts_do_not_match(self):
        self.play("NA1_1", self.stop + HOUR, "p1")
        for now in (RankSnapshot("GOLD", "I", 15, 9, 4), RankSnapshot("GOLD", "II", 41, 5, 4)):
            with self.subTest(now=now):
                self.posts.clear()
                state = await self.run_with(now)
                self.assertNotIn("LP", self.texts["NA1_1"])
                self.assertEqual(state.history.get(SOLO_QUEUE_ID, []), [])
                self.assertEqual(state.ranks[SOLO_QUEUE_ID].games, now.games)

    async def test_a_remake_beside_a_game_leaves_both_without_lp(self):
        self.play("NA1_1", self.stop + HOUR, "p1", remake=True)
        self.play("NA1_2", self.stop + 2 * HOUR, "p1")
        state = await self.run_with(RankSnapshot("GOLD", "II", 30, 6, 4))
        self.assertEqual([e["d"] for e in state.history[SOLO_QUEUE_ID]], [None])
        self.assertNotIn("+", self.texts["NA1_2"])

    async def test_diamond_and_up_get_no_lp_because_it_also_decays(self):
        self.before = RankSnapshot("DIAMOND", "II", 20, 5, 4)
        self.play("NA1_1", self.stop + HOUR, "p1")
        state = await self.run_with(RankSnapshot("DIAMOND", "II", 41, 6, 4))
        self.assertEqual([e["d"] for e in state.history[SOLO_QUEUE_ID]], [None])

    async def test_an_unread_game_means_no_lp(self):
        self.play("NA1_1", self.stop + HOUR, "p1")
        self.play("NA1_2", self.stop + 2 * HOUR, "p1")
        self.riot.broken = {"NA1_1"}
        state = await self.run_with(RankSnapshot("GOLD", "II", 41, 6, 4))
        self.assertNotIn("LP", self.texts["NA1_2"])
        self.assertEqual(state.history.get(SOLO_QUEUE_ID, []), [])

    async def test_the_first_game_after_the_catch_up_does_not_get_the_gap(self):
        """A rank that could not be read leaves an old baseline behind."""
        for index in range(2):
            self.play(f"NA1_{index}", self.stop + (index + 1) * HOUR, "p1")
        with patch.object(self.riot, "league_entries", return_value=None):
            await self.run_with(None)
        self.assertTrue(self.finished())
        self.riot.ranks["p1"] = RankSnapshot("GOLD", "I", 60, 8, 4)
        self.play("NA1_9", self.now, "p1")
        await self.poll()
        self.assertEqual(self.posts[-1], "NA1_9")
        self.assertNotIn("+", self.texts["NA1_9"])
        self.play("NA1_10", self.now + MINUTE, "p1")
        self.riot.ranks["p1"] = RankSnapshot("GOLD", "I", 80, 9, 4)
        await self.poll()
        self.assertIn("+20 LP", self.texts["NA1_10"])

    async def test_a_teammate_gets_lp_only_for_exactly_one_more_game(self):
        from bot_app.tracker_missed import teammate_change_is_certain as certain

        one, two = RankSnapshot("GOLD", "II", 40, 6, 4), RankSnapshot("GOLD", "II", 60, 7, 4)
        self.assertTrue(certain(False, self.before, one))
        for case in ((True, self.before, one), (False, self.before, two), (False, None, one),
                     (False, self.before, None), (False, self.before, self.before)):
            self.assertFalse(certain(*case))


class StreakTests(MissedGamesCase):
    async def test_streaks_use_only_games_before_the_posted_one(self):
        for index, win in enumerate((True, True, True, False)):
            self.play(f"NA1_{index}", self.stop + (index + 1) * HOUR, "p1", queue=400, win=win)
        await self.poll()
        self.assertEqual(["🔥" in self.texts[f"NA1_{index}"] for index in range(4)],
                         [False, False, True, False])


class TftTests(MissedGamesCase):
    def setUp(self):
        super().setUp()
        save_tft_accounts({"1": Account("1", "t1", "NA1", "T1#NA1")})
        for index in range(70):  # Fifty after the stop, twenty before it.
            ended = self.stop + (index - 19) * 20 * MINUTE - MINUTE
            match_id = f"NA1_T{index:02}"
            self.riot.tft[match_id] = (ended, {"t1"}, {"metadata": {"match_id": match_id}, "info": {
                "game_datetime": ended, "queue_id": 1090, "participants": [{"puuid": "t1", "placement": 1}]}})

    async def test_every_missed_tft_game_and_nothing_older(self):
        save_tft_tracker_state({"1": TftPlayerState(["NA1_T18", "NA1_T19"], True)})
        await self.poll()
        self.assertEqual(self.posts, [f"NA1_T{index:02}" for index in range(20, 70)])
        await self.poll()
        self.assertEqual(len(self.posts), 50)
        self.assertTrue(self.finished())

    async def test_an_unread_tft_game_keeps_the_catch_up_open(self):
        save_tft_tracker_state({"1": TftPlayerState(["NA1_T19"], True)})
        real = self.riot.tft_match

        def broken(match_id, server):
            if match_id == "NA1_T35":
                raise RiotAPIError("HTTP 503", status_code=503)
            return real(match_id, server)

        with patch.object(self.riot, "tft_match", broken):
            await self.poll()
        self.assertFalse(self.finished())
        await self.poll()
        self.assertEqual((len(self.posts), self.posts[-1]), (50, "NA1_T35"))
        self.assertTrue(self.finished())


class RecapTests(MissedGamesCase):
    """The bot stops on the 12th; its recap and later ones wait for the missed games."""

    def at(self, day, hour, minute=0):
        return datetime(2026, 10, day, hour, minute, tzinfo=daily.PACIFIC)

    def setUp(self):
        super().setUp()
        self.stop = int(self.at(12, 18).timestamp() * 1000)
        catch_up.MISSED_PATH.write_text(json.dumps({"ended_after_ms": self.stop}))
        started = int(self.at(12, 5).timestamp() * 1000)
        daily.write_json(daily.STATE_PATH, {"started_ms": started, "channels": {
            "1": {"events": {}, "sent": {}, "started_ms": started}}})
        self.recaps = []

    def game(self, match_id, ended, *puuids):
        self.play(match_id, int(ended.timestamp() * 1000), *puuids, queue=FLEX_QUEUE_ID)

    async def send(self, **options):
        if "nonce" in options:
            return await super().send(**options)
        embed = options["embed"]
        view = options.get("view")
        embeds = view.items if view else [embed]
        self.recaps.append((embed.title.rsplit(" — ", 1)[1], {
            field.name.split(" · ")[0]: field.value.split(" · ")[-1]
            for item in embeds for field in item.fields}))
        return Mock(id=5)

    async def recap(self, now):
        with patch.object(recap_sessions.CHECKS, "missing", return_value=None), \
             patch.object(recap_sessions.CHECKS, "seen_ms", return_value=int(now.timestamp() * 1000)):
            await daily.poll_daily_summary(self.bot, now=now)

    async def test_recaps_wait_and_include_every_missed_game_once(self):
        self.game("NA1_1", self.at(12, 20), "p1", "p2")
        self.game("NA1_2", self.at(13, 2), "p1")     # Still the 12th.
        self.game("NA1_3", self.at(13, 12), "p1")
        now = self.at(14, 18)  # Past the deadline that normally ends every wait.
        for minute in (0, 11, 30):
            await self.recap(now + timedelta(minutes=minute))
        self.assertEqual(self.recaps, [])
        await self.poll()
        for hours in (1, 2):
            await self.recap(now + timedelta(hours=hours))
        self.assertEqual([(day, games) for day, games in self.recaps], [
            ("Oct 12", {"P1": "2 games", "P2": "1 game"}), ("Oct 13", {"P1": "1 game"})])

    async def test_a_day_longer_ago_than_the_usual_limit_still_gets_its_recap(self):
        for day in (12, 13, 31):
            self.game(f"NA1_{day}", self.at(day, 20), "p1")
        now = datetime(2026, 11, 5, 18, tzinfo=daily.PACIFIC)
        await self.poll()
        await self.recap(now)
        self.assertEqual(len(self.recaps), 24)  # Oct 12 to Nov 4.
        self.assertEqual({day: games for day, games in self.recaps if games}, {
            "Oct 12": {"P1": "1 game"}, "Oct 13": {"P1": "1 game"}, "Oct 31": {"P1": "1 game"}})


if __name__ == "__main__":
    unittest.main()

"""Recap sessions: which day a game counts for, holding the post, and counting every game once."""

from collections import Counter
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import discord

from bot_app import daily_summary as daily, recap_sessions as sessions, tracker, tracker_league
from bot_app.announcement_models import MatchAnnouncement
from bot_app.history import game_span
from bot_app.match_cache import MatchCache
from bot_app.store import Account, save_accounts, save_live_game_state
from tests.support import temporary_state

MINUTE = 60_000


def at(day, hour=12, minute=0, second=0, month=10):
    """A Pacific time in 2026."""
    return datetime(2026, month, day, hour, minute, second, tzinfo=daily.PACIFIC)


def ms(moment):
    return int(moment.timestamp() * 1000)


def finished(match_id, start, end, *players, queue=420, times=True):
    """One finished match with (puuid, LP) players."""
    info = {"queueId": queue, "participants": [
        {"puuid": puuid, "riotIdGameName": puuid.upper(), "riotIdTagline": "NA1", "win": True} for puuid, _lp in players]}
    if times:
        info.update(gameStartTimestamp=ms(start), gameEndTimestamp=ms(end))
    return MatchAnnouncement("", None, {"metadata": {"matchId": match_id}, "info": info},
                             {puuid for puuid, _lp in players}, game_type="lol",
                             lp_changes={puuid: f"{lp:+d} LP" for puuid, lp in players if lp is not None})


class SessionDayTests(unittest.TestCase):
    def days(self, *games):
        """Return the recap day of each (start, end) game of one player, as days of the month."""
        events = {f"lol:{index}": {"posted_ms": ms(end) + MINUTE, "start_ms": ms(start), "end_ms": ms(end),
                                   "players": [{"puuid": "a"}]} for index, (start, end) in enumerate(games)}
        found = sessions.game_days(events)
        return [found[(f"lol:{index}", "a")].day for index in range(len(games))]

    def test_the_start_of_the_session_picks_the_day(self):
        for start, day in ((at(13, 2, 59), 12), (at(13, 2, 59, 59), 12), (at(13, 3), 13), (at(13, 3, 59), 13),
                           (at(13, 4), 13), (at(12, 23), 12), (at(13, 0, 5), 12)):
            with self.subTest(start=start):
                self.assertEqual(self.days((start, start + timedelta(minutes=30))), [day])

    def test_a_session_crossing_four_am_stays_whole(self):
        self.assertEqual(self.days((at(13, 2, 30), at(13, 3)), (at(13, 3, 30), at(13, 4, 10)),
                                   (at(13, 5), at(13, 5, 30))), [12, 12, 12])

    def test_only_a_break_under_an_hour_keeps_a_session_going(self):
        first = (at(13, 2), at(13, 2, 30))
        self.assertEqual(self.days(first, (at(13, 3, 29, 59), at(13, 4))), [12, 12])
        self.assertEqual(self.days(first, (at(13, 3, 30), at(13, 4))), [12, 13])

    def test_games_saved_out_of_order_or_without_times_are_still_grouped(self):
        self.assertEqual(self.days((at(13, 3, 20), at(13, 3, 50)), (at(13, 2, 30), at(13, 3))), [12, 12])
        self.assertEqual(sessions.game_days({"lol:1": {"posted_ms": ms(at(13, 2)), "players": [{"puuid": "a"}]}}),
                         {("lol:1", "a"): at(12).date()})

    def test_tft_is_never_part_of_a_session(self):
        self.assertEqual(sessions.game_days({"tft:1": {"posted_ms": 1, "players": [{"puuid": "a"}]}}), {})

    def test_daylight_saving_changes_keep_local_times(self):
        for month, day in ((3, 8), (11, 1)):
            for hour, minute, expected in ((1, 30, day - 1 or 31), (3, 0, day), (4, 0, day)):
                start = at(day, hour, minute, month=month)
                self.assertEqual(self.days((start, start + timedelta(minutes=20))), [expected])
        # 1:50 to 3:10 is only 20 minutes on the night clocks go forward, and 2 h 20 min in autumn.
        spring = [datetime.fromtimestamp(at(8, 1, 50, month=3).timestamp() + 60 * m, timezone.utc) for m in (-30, 0, 20, 50)]
        self.assertEqual(self.days(tuple(spring[:2]), tuple(spring[2:])), [7, 7])
        self.assertEqual(self.days((at(1, 1, 20, month=11), at(1, 1, 50, month=11)),
                                   (at(1, 3, 10, month=11), at(1, 3, 40, month=11))), [31, 1])


class GameSpanTests(unittest.TestCase):
    def test_times_come_from_the_result_the_lobby_or_the_estimated_length(self):
        for match, span in (
            ({"info": {"gameStartTimestamp": 5, "gameEndTimestamp": 9}}, (5, 9)),
            ({"info": {"gameEndTimestamp": 9000}, "liveGameSnapshot": {"game": {"gameStartTime": 4000}}}, (4000, 9000)),
            ({"info": {"gameEndTimestamp": 9000, "estimatedGameDuration": 3}}, (6000, 9000)),
            ({"info": {"gameEndTimestamp": 9000}}, (9000, 9000)), ({"info": {}}, None), ({}, None),
        ):
            self.assertEqual(game_span(match), span)

    def test_saved_matches_and_posts_supply_times_for_older_events(self):
        with temporary_state() as root:
            cache = MatchCache(root / "matches.sqlite")
            self.addCleanup(cache.close)
            cache.put("NA1_1", "NA1", {"metadata": {"matchId": "NA1_1"}, "info": {
                "gameStartTimestamp": 5, "gameEndTimestamp": 9, "participants": [{"puuid": "a"}]}})
            with cache._database() as db:
                cache._keep_post_match(db, "match", {"game_type": "lol", "match": {
                    "metadata": {"matchId": "NA1_2"}, "info": {"gameEndTimestamp": 9000, "participants": [{"puuid": "a"}]},
                    "liveGameSnapshot": {"game": {"gameStartTime": 4000}}}})
            self.assertEqual(cache.game_times(["NA1_1", "NA1_2", "NA1_3"]), {"NA1_1": (5, 9), "NA1_2": (4000, 9000)})


class RecapPollCase(unittest.IsolatedAsyncioTestCase):
    """A bot with one default channel (1) and one server route (2)."""

    def setUp(self):
        state = temporary_state()
        self.root = state.__enter__()
        self.addCleanup(state.__exit__, None, None, None)
        self.cache = Mock()
        self.cache.remake_match_ids.return_value = set()
        self.cache.match_queue_id.return_value = None
        self.cache.champions_played.return_value = {}
        self.cache.game_times.return_value = {}
        self.routes = {}
        for target, value in (("get_match_cache", lambda: self.cache), ("remember_recap_view", AsyncMock()),
                              ("get_settings", lambda: SimpleNamespace(announcement_channel_id=1)),
                              ("load_guild_channels", lambda: self.routes)):
            patcher = patch.object(daily, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        sessions.CHECKS.clear()
        self.addCleanup(sessions.CHECKS.clear)
        self.channels = {i: SimpleNamespace(id=i, send=AsyncMock()) for i in (1, 2)}
        self.bot = SimpleNamespace(get_channel=self.channels.get, fetch_channel=AsyncMock())

    def play(self, match_id, start, end, *players, channel=1, posted=None, **options):
        """Post one finished match a minute after its end."""
        daily.record_announcement(channel, finished(match_id, start, end, *players, **options),
                                  now=posted or end + timedelta(minutes=1))

    def live(self, now, **lobbies):
        """Finish a live-game check that saw these lobbies: match ID to (players, start)."""
        daily.note_live_games({key: {"players": players, "start_ms": start and ms(start)}
                               for key, (players, start) in lobbies.items()}, now)

    async def poll(self, now, *, check=True, **lobbies):
        """Run the recap poll, after both checks unless told otherwise."""
        if check:
            self.live(now, **lobbies)
            sessions.CHECKS.note("matches", now)
        await daily.poll_daily_summary(self.bot, now=now)

    def posts(self, channel=1):
        """Return {title date: {page: [(name, value)]}} for everything posted, in order."""
        found = []
        for call in self.channels[channel].send.await_args_list:
            pages = {}
            for embed in filter(lambda embed: embed.fields, call.kwargs["view"].items):
                pages.setdefault(daily._recap_page(embed).key, []).extend((f.name, f.value) for f in embed.fields)
            found.append((call.kwargs["embed"].title.split(" — ")[1], pages))
        return found


class HoldTests(RecapPollCase):
    async def asyncSetUp(self):
        await self.poll(at(12, 6))
        self.play("one", at(13, 2, 50), at(13, 3, 20), ("a", 20))

    async def assert_posts_first_at(self, moments, release):
        for now, lobbies in moments:
            await self.poll(now, **lobbies)
            self.assertEqual(self.posts(), [], now)
        await self.poll(release)
        self.assertEqual([day for day, _pages in self.posts()], ["Oct 12"])

    async def test_waits_until_an_hour_after_the_last_game(self):
        await self.assert_posts_first_at([(at(13, 4), {}), (at(13, 4, 19, 59), {})], at(13, 4, 20))
        await self.poll(at(13, 6))
        self.assertEqual(self.channels[1].send.await_count, 1)

    async def test_the_hour_must_have_passed_when_the_last_check_began(self):
        """A game begun just before the hour is up may only show in the next check."""
        self.live(at(13, 4, 19))
        sessions.CHECKS.note("matches", at(13, 4, 19))
        await self.poll(at(13, 4, 20, 30), check=False)
        self.assertEqual(self.posts(), [])
        await self.poll(at(13, 4, 21))
        self.assertEqual(len(self.posts()), 1)

    async def test_waits_during_a_game_and_for_its_result(self):
        game = {"two": (["a"], at(13, 3, 40))}
        await self.poll(at(13, 4), **game)
        await self.poll(at(13, 4, 40), **game)
        await self.poll(at(13, 4, 42))  # The game is over, but its result is not in yet.
        await self.poll(at(13, 5, 50))
        self.assertEqual(self.posts(), [])
        self.play("two", at(13, 3, 40), at(13, 4, 41), ("a", 21), posted=at(13, 5, 51))
        await self.poll(at(13, 5, 51))
        self.assertEqual(self.posts(), [("Oct 12", {"solo": [("A · 🟦 +41 LP", "2W 0L · 2 games")]})])

    async def test_a_result_that_never_comes_stops_holding_after_two_hours(self):
        await self.poll(at(13, 4), two=(["a"], at(13, 3, 40)))
        await self.assert_posts_first_at([(at(13, 4, 30), {}), (at(13, 6, 29), {})], at(13, 6, 30))

    async def test_a_session_of_the_next_day_never_holds(self):
        self.play("late", at(13, 3, 5), at(13, 3, 55), ("b", 10))
        await self.poll(at(13, 4, 20), next=(["b"], at(13, 4, 5)), new=(["c"], None))
        self.assertEqual(self.posts(), [("Oct 12", {"solo": [("A · 🟦 +20 LP", "1W 0L · 1 game")]})])
        self.live(at(13, 5))
        await self.poll(at(14, 4))
        self.assertEqual(self.posts()[1], ("Oct 13", {"solo": [("B · 🟦 +10 LP", "1W 0L · 1 game")]}))

    async def test_a_restart_during_a_hold_waits_for_both_checks(self):
        await self.poll(at(13, 4), two=(["a"], at(13, 3, 40)))
        sessions.CHECKS.clear()  # Everything held in memory is lost.
        await self.poll(at(13, 4, 50), check=False)
        self.live(at(13, 4, 51))
        await self.poll(at(13, 4, 52), check=False)
        self.assertEqual(self.posts(), [])
        sessions.CHECKS.note("matches", at(13, 4, 52))
        await self.poll(at(13, 4, 53), check=False)
        self.assertEqual(self.posts(), [], "the game that ended during the restart still has no result")
        self.play("two", at(13, 3, 40), at(13, 4, 45), ("a", 21), posted=at(13, 4, 54))
        await self.poll(at(13, 5, 44))
        self.assertEqual(self.posts(), [])
        await self.poll(at(13, 5, 45))
        await self.poll(at(13, 5, 46))
        self.assertEqual(self.posts(), [("Oct 12", {"solo": [("A · 🟦 +41 LP", "2W 0L · 2 games")]})])

    async def test_unreadable_data_and_stuck_games_hold_only_until_the_limit(self):
        await self.poll(at(13, 4), stuck=(["a"], at(13, 3, 40)))
        await self.poll(at(13, 9), check=False)  # No check for hours.
        await self.poll(at(13, 15, 59), stuck=(["a"], at(13, 3, 40)))
        with patch.object(daily, "_mid_session", side_effect=OSError), self.assertLogs(daily.LOGGER, "ERROR"):
            await self.poll(at(13, 15, 59))
        self.assertEqual(self.posts(), [])
        await self.poll(at(13, 16), stuck=(["a"], at(13, 3, 40)))
        self.assertEqual(self.posts(), [("Oct 12", {"solo": [("A · 🟦 +20 LP", "1W 0L · 1 game")]})])
        self.play("stuck", at(13, 3, 40), at(13, 16, 10), ("a", 5))
        await self.poll(at(14, 4))
        self.assertEqual(self.posts()[1], ("Oct 13", {"solo": [("A · 🟦 +5 LP", "1W 0L · 1 game")]}))

    async def test_a_late_start_gives_the_first_checks_ten_minutes(self):
        sessions.CHECKS.clear()
        await self.poll(at(13, 18), check=False)
        await self.poll(at(13, 18, 9), check=False)
        self.assertEqual(self.posts(), [])
        await self.poll(at(13, 18, 10), check=False)
        self.assertEqual(len(self.posts()), 1)

    async def test_each_channel_waits_only_for_its_own_players(self):
        self.routes = {"9": 2}
        await self.poll(at(12, 6))
        self.play("two", at(12, 9), at(12, 10), ("b", 3), channel=2)
        with patch("bot_app.announce.resolve_announcement_channels", new=AsyncMock(return_value=[])) as resolve:
            await self.poll(at(13, 4, 30), other=(["a"], at(13, 2, 45)))
        self.assertEqual((len(self.posts(1)), len(self.posts(2))), (0, 1))
        self.assertEqual(resolve.await_args.args[1], {"a"})
        self.channels[2].send.reset_mock()
        self.play("four", at(14, 2), at(14, 2, 30), ("b", 3), channel=2)
        with patch("bot_app.announce.resolve_announcement_channels", new=AsyncMock(return_value=[self.channels[2]])):
            await self.poll(at(14, 4), five=(["b"], at(14, 3)))
        self.assertEqual(len(self.posts(2)), 0)


class CountOnceTests(RecapPollCase):
    async def test_players_of_one_match_count_in_their_own_day(self):
        await self.poll(at(12, 6))
        self.play("early", at(13, 2, 10), at(13, 2, 50), ("a", 10))
        self.play("shared", at(13, 3, 5), at(13, 3, 35), ("a", 20), ("b", 30))
        await self.poll(at(13, 4, 35))
        await self.poll(at(14, 4))
        self.assertEqual(self.posts(), [
            ("Oct 12", {"solo": [("A · 🟦 +30 LP", "2W 0L · 2 games")]}),
            ("Oct 13", {"solo": [("B · 🟦 +30 LP", "1W 0L · 1 game")]})])
        self.assertEqual(self.channels[1].send.await_args_list[1].kwargs["embed"].description, "**1 game** · **+30 LP**")

    async def test_modes_share_one_session(self):
        await self.poll(at(12, 6))
        self.play("aram", at(13, 2, 30), at(13, 2, 50), ("a", None), queue=450)
        self.play("flex", at(13, 3, 10), at(13, 3, 40), ("a", 8), queue=440)
        await self.poll(at(13, 4, 40))
        self.assertEqual(self.posts(), [("Oct 12", {"flex": [("A · 🟦 +8 LP", "1W 0L · 1 game")],
                                                    "other": [("A · 1 game", "1 ARAM")]})])

    async def test_a_result_after_its_recap_goes_into_the_next(self):
        await self.poll(at(12, 6))
        await self.poll(at(13, 4))
        self.play("lost", at(12, 20), at(12, 20, 30), ("a", 7), posted=at(13, 9))
        await self.poll(at(14, 4))
        await self.poll(at(15, 4))
        self.assertEqual([pages for _day, pages in self.posts()], [{}, {"solo": [("A · 🟦 +7 LP", "1W 0L · 1 game")]}, {}])

    async def test_a_failed_day_keeps_its_games_and_goes_first(self):
        await self.poll(at(12, 6))
        self.play("one", at(12, 9), at(12, 10), ("a", 1))
        self.play("two", at(13, 9), at(13, 10), ("a", 2))
        self.channels[1].send.side_effect = discord.HTTPException(Mock(status=500, reason="x"), "x")
        with self.assertLogs(daily.LOGGER, "ERROR"):
            await self.poll(at(14, 4))
        self.assertEqual(self.channels[1].send.await_count, 1)
        self.channels[1].send = AsyncMock()
        await self.poll(at(14, 4, 1))
        self.assertEqual(self.posts(), [("Oct 12", {"solo": [("A · 🟦 +1 LP", "1W 0L · 1 game")]}),
                                        ("Oct 13", {"solo": [("A · 🟦 +2 LP", "1W 0L · 1 game")]})])

    async def test_every_game_lands_exactly_once_in_each_channel_over_days_and_clock_changes(self):
        self.routes = {"9": 2}
        start = at(28, 6).astimezone(timezone.utc)  # Clocks go back on Nov 1.
        await self.poll(start)
        played, minute, index = Counter(), 0, 0
        while minute < 6 * 24 * 60:
            minute += 23 + (index * 37) % 140
            begin = start + timedelta(minutes=minute)
            players = [("a", 1)] + [("b", 1)] * (index % 3 == 0)
            for channel in (1, 2):
                self.play(f"m{index}", begin, begin + timedelta(minutes=20), *players, channel=channel)
            played.update(puuid for puuid, _lp in players)
            index += 1
        with patch("bot_app.announce.resolve_announcement_channels", new=AsyncMock(return_value=[])):
            for hours in range(24, 9 * 24, 1):
                await self.poll(start + timedelta(hours=hours))
        for channel in (1, 2):
            posts = self.posts(channel)
            self.assertEqual(len({day for day, _pages in posts}), len(posts))
            counted = Counter()
            for _day, pages in posts:
                for name, value in pages.get("solo", []):
                    counted[name[0].lower()] += int(value.split(" · ")[1].split()[0])
            self.assertEqual(counted, played)


class ChangeoverTests(RecapPollCase):
    async def test_games_of_recaps_posted_by_posting_time_never_repeat(self):
        """The old rule counted games by posting time; what it left out comes next."""
        self.play("before", at(13, 3, 20), at(13, 3, 50), ("a", 1))  # Counted then, though a 3:20 start.
        self.play("crossing", at(13, 3, 55), at(13, 4, 30), ("a", 2))
        state = daily._state(0)
        saved = state["channels"]["1"]
        saved["started_ms"] = state["started_ms"] = ms(at(11, 5))
        saved["sent"] = {"2026-10-11": "done", "2026-10-12": "done"}
        for event in saved["events"].values():
            event.pop("start_ms"), event.pop("end_ms")
        daily.write_json(daily.STATE_PATH, state)
        self.cache.game_times.return_value = {"crossing": (ms(at(13, 3, 55)), ms(at(13, 4, 30)))}
        await self.poll(at(14, 4))
        self.assertEqual(self.posts(), [("Oct 13", {"solo": [("A · 🟦 +2 LP", "1W 0L · 1 game")]})])
        events = daily._state(0)["channels"]["1"]["events"]
        self.assertEqual([events[f"lol:{key}"]["players"][0]["recap"] for key in ("before", "crossing")],
                         ["2026-10-12", "2026-10-13"])

    def test_recaps_saved_with_the_old_footer_keep_their_pages(self):
        embed = daily._page_embed(daily.FLEX_PAGE, at(12), "x", discord.Color.gold())
        self.assertEqual(embed.footer.text, "Ranked Flex · 4 AM Pacific reset")
        self.assertIs(daily._recap_page(embed), daily.FLEX_PAGE)
        embed.set_footer(text="Ranked Flex · 4 AM–4 AM Pacific · Page 1/2")
        self.assertIs(daily._recap_page(embed), daily.FLEX_PAGE)


class LiveCheckTests(RecapPollCase):
    async def run_check(self, answered=True):
        with patch.object(tracker, "resolve_announcement_channel", new=AsyncMock(return_value=object())), \
             patch.object(tracker, "publish_live_games", new=AsyncMock()), \
             patch.object(tracker, "collect_new_live_games", return_value=[]), \
             patch.object(tracker, "riot_answered", return_value=answered):
            await tracker.poll_live_games_and_announce(self.bot)

    async def test_a_live_check_saves_lobbies_and_their_end(self):
        save_accounts({"1": Account("1", "a", "NA1", "A#NA1")})
        save_live_game_state({"1": "NA1:7"})
        await self.run_check(answered=False)
        self.assertIsNone(sessions.CHECKS.seen_ms())
        self.assertEqual(daily._live_games(), {})
        await self.run_check()
        self.assertEqual(daily._live_games()["NA1_7"]["players"], ["a"])
        self.assertIsNone(daily._live_games()["NA1_7"]["ended_ms"])
        save_live_game_state({})
        await self.run_check()
        ended = daily._live_games()["NA1_7"]["ended_ms"]
        self.assertIsInstance(ended, int)
        with patch.object(daily, "write_json") as write:
            await self.run_check()
        write.assert_not_called()

    def test_only_a_total_failure_leaves_a_check_unanswered(self):
        account = Account("1", "a", "NA1", "A#NA1")
        save_accounts({"1": account})
        for answers, expected in (([(account, None, False)], False),
                                  ([(account, None, False), (account, None, True)], True)):
            with patch.object(tracker_league, "_fetch_live_games", return_value=answers):
                tracker_league.collect_new_live_games()
            self.assertIs(tracker_league.riot_answered("live"), expected)
        for failed, expected in ((True, False), (False, True)):
            poll = tracker_league._AccountPoll(account, Mock(ranks={}, matches=[]), history_failed=failed)
            with patch.object(tracker_league, "_poll_accounts", return_value=[poll]):
                tracker_league.collect_new_matches()
            self.assertIs(tracker_league.riot_answered("matches"), expected)


if __name__ == "__main__":
    unittest.main()

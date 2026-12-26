"""A second /player command waits for the running scan, and nothing is fetched twice."""

import asyncio
import tempfile
import threading
import time
import unittest
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import discord

from bot_app.commands import champ_builds, champ_roles, history_scan_limit, matchup_report
from bot_app.fetch_share import SingleFlight, keeping
from bot_app.match_cache import MatchCache
from bot_app.players import Target
from bot_app.request_priority import background_requests, run_background
from bot_app.riot import RiotAPIError, RiotClient, TTLCache

OWNER, USER, OTHER = 99, 1, 2


def payload(match_id, *puuids):
    return {"metadata": {"matchId": match_id}, "info": {
        "gameStartTimestamp": 1_790_000_000_000, "gameEndTimestamp": 1_790_001_800_000,
        "gameDuration": 1800, "gameVersion": "16.1", "queueId": 420,
        "participants": [
            {"puuid": puuid, "teamId": 100, "championName": "Ashe", "teamPosition": "BOTTOM",
             "win": True, "item0": 3006} for puuid in puuids]}}


class FakeRiot:
    """A real RiotClient and match cache over a fake transport that counts requests."""

    def __init__(self, cache, games):
        self.games, self.requests, self.failures = games, Counter(), Counter()
        self.client = RiotClient.__new__(RiotClient)
        self.client._match_cache = cache
        self.client._timeline_cache = TTLCache(ttl_seconds=60)
        self.client._get = self.get

    def get(self, _route, path, params=None, **_options):
        self.requests[path] += 1
        time.sleep(0.01)  # Long enough for another scan to want the same thing.
        if self.failures[path]:
            self.failures[path] -= 1
            raise RiotAPIError("Riot is down")
        if path.endswith("/ids"):
            puuid = path.split("/")[-2]
            return [match_id for match_id, players in self.games.items() if puuid in players]
        if path.endswith("/timeline"):
            return {"metadata": {"matchId": path.split("/")[-2]}, "info": {"frames": [{"events": []}]}}
        match_id = path.split("/")[-1]
        return payload(match_id, *self.games[match_id])


class Base(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.cache = MatchCache(Path(folder.name) / "m.sqlite")
        self.addCleanup(self.cache.close)
        self.riot = FakeRiot(self.cache, {"NA1_1": ("p", "q"), "NA1_2": ("p", "q"), "NA1_3": ("q",)})
        self.limiter = history_scan_limit.HistoryScanLimiter()
        patches = [
            patch.object(history_scan_limit, "_LIMITER", self.limiter),
            patch.object(history_scan_limit, "get_settings",
                         return_value=SimpleNamespace(discord_owner_id=OWNER)),
        ]
        for module in (champ_builds, champ_roles, matchup_report):
            patches += [patch.object(module, "get_client", return_value=self.riot.client),
                        patch.object(module, "get_match_cache", return_value=self.cache)]
        patches.append(patch.object(champ_builds.ddragon, "item_metadata", return_value={}))
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def context(self, user=USER):
        waiting = SimpleNamespace(edit=AsyncMock(), id=7)
        channel = SimpleNamespace(get_partial_message=Mock(return_value=waiting))
        waiting.channel = channel
        return SimpleNamespace(author=SimpleNamespace(id=user), channel=channel, defer=AsyncMock(),
                               respond=AsyncMock(return_value=SimpleNamespace(id=7)), waiting=waiting)

    def command(self, work, **options):
        @history_scan_limit.queue_player_scan(**options)
        async def run(_cog, ctx):
            await ctx.defer()
            found = await run_background(work)
            await ctx.respond(f"result {found}")
            return True
        return lambda ctx: run(None, ctx)

    def builds(self, puuid="p"):
        return lambda: champ_builds._load_report(puuid, "NA1", "Ashe", "All Games").games

    def laning(self, puuid="p"):
        def load():
            payloads = matchup_report._load_payloads(puuid, "NA1", scan_riot=True)
            return len(matchup_report._load_timelines(
                payloads, puuid, "Ashe", "All Games", "ADC", "NA1", fetch_missing=True))
        return load

    def roles(self, puuid="p"):
        return lambda: champ_roles._load_matches(puuid, "NA1")[1]

    def assert_each_fetched_once(self):
        self.assertEqual({path: n for path, n in self.riot.requests.items() if n > 1}, {})


class PlayerQueueTests(Base):
    async def test_the_same_player_twice_fetches_once_and_answers_both(self):
        first, second = self.context(), self.context()
        run = self.command(self.builds())
        await asyncio.gather(run(first), run(second))
        self.assert_each_fetched_once()
        self.assertEqual(first.respond.await_args.args, ("result 2",))
        self.assertEqual(second.respond.await_count, 1)  # Only the waiting notice.
        self.assertIn("Fetching matches", second.respond.await_args.kwargs["embed"].description)
        self.assertEqual(second.waiting.edit.await_args.kwargs["content"], "result 2")
        self.assertEqual(self.limiter.active, {})

    async def test_builds_then_laning_only_adds_the_timelines(self):
        await asyncio.gather(self.command(self.builds())(self.context()),
                             self.command(self.laning())(self.context()),
                             self.command(self.roles())(self.context()))
        self.assert_each_fetched_once()
        self.assertEqual(sum(path.endswith("/timeline") for path in self.riot.requests), 2)

    async def test_two_people_with_shared_games_share_each_download(self):
        await asyncio.gather(self.command(self.builds("p"))(self.context(USER)),
                             self.command(self.builds("q"))(self.context(OTHER)),
                             self.command(self.builds("p"))(self.context(OWNER)))
        self.assert_each_fetched_once()

    async def test_the_waiting_command_fetches_what_a_failed_one_left(self):
        path = "/lol/match/v5/matches/NA1_1"
        self.riot.failures[path] = 1
        first, second = self.context(), self.context()
        run = self.command(self.builds())
        with self.assertLogs("bot_app.match_history", "WARNING"):
            await asyncio.gather(run(first), run(second))
        self.assertEqual(first.respond.await_args.args, ("result 1",))
        self.assertEqual(second.waiting.edit.await_args.kwargs["content"], "result 2")
        self.assertEqual(self.riot.requests[path], 2)

    async def test_a_first_command_that_raises_does_not_block_the_next(self):
        def broken():
            raise RuntimeError("boom")

        results = await asyncio.wait_for(asyncio.gather(
            self.command(broken)(self.context()), self.command(self.builds())(self.context()),
            return_exceptions=True), 5)
        self.assertIsInstance(results[0], RuntimeError)
        self.assertIsNone(results[1])
        self.assertEqual(self.limiter.active, {})

    async def test_many_at_once_run_one_at_a_time_and_none_is_refused(self):
        running, most = [], []

        def work():
            running.append(1)
            most.append(len(running))
            found = self.builds()()
            running.pop()
            return found

        contexts = [self.context() for _ in range(12)]
        await asyncio.gather(*(self.command(work)(ctx) for ctx in contexts))
        self.assertEqual(max(most), 1)
        self.assertEqual(len(most), 12)
        self.assert_each_fetched_once()
        self.assertFalse(any(c.respond.await_args.kwargs.get("ephemeral") for c in contexts))

    async def test_a_restart_during_a_wait_leaves_nothing_held(self):
        gate = threading.Event()
        tasks = [asyncio.create_task(self.command(lambda: gate.wait(2))(self.context())) for _ in range(3)]
        await asyncio.sleep(0.05)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        gate.set()
        self.assertEqual(self.limiter.active, {})

    async def test_a_deleted_waiting_message_skips_its_scan(self):
        first, second = self.context(), self.context()
        second.waiting.edit.side_effect = discord.NotFound(Mock(status=404, reason="x"), "x")
        calls = []
        run = self.command(lambda: calls.append(1))
        await asyncio.gather(run(first), run(second))
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.limiter.active, {})

    async def test_a_waiting_command_that_fails_says_so_in_its_message(self):
        def broken():
            raise RiotAPIError("Riot is down")

        second = self.context()
        results = await asyncio.gather(self.command(self.builds())(self.context()),
                                       self.command(broken)(second), return_exceptions=True)
        self.assertIsInstance(results[1], RiotAPIError)
        self.assertEqual(second.waiting.edit.await_args.kwargs["embed"].description, "Riot is down")

    async def test_cooldown_spares_waiting_commands_but_not_later_ones(self):
        run = self.command(self.builds())
        await asyncio.gather(run(self.context()), run(self.context()))
        later = self.context()
        await run(later)
        self.assertIn("Please wait", later.respond.await_args.args[0])
        for _ in range(2):
            owner = self.context(OWNER)
            await run(owner)
            self.assertEqual(owner.respond.await_args.args, ("result 2",))
        self.assertNotIn(OWNER, self.limiter.next_start)

    async def test_a_command_without_a_cooldown_cannot_be_used_to_skip_one(self):
        run, free = self.command(self.builds()), self.command(self.builds(), cooldown=False)
        await run(self.context())
        blocked = self.context()
        await asyncio.gather(free(self.context()), run(blocked))
        self.assertIn("Please wait", blocked.respond.await_args.args[0])

    async def test_player_commands_wait_behind_winrate_and_winrate_is_still_refused(self):
        gate, order = threading.Event(), []

        @history_scan_limit.limit_history_scan
        async def winrate(_cog, _ctx):
            await run_background(gate.wait, 2)
            order.append("winrate")
            return True

        first = asyncio.create_task(winrate(None, self.context()))
        await asyncio.sleep(0)
        second = asyncio.create_task(self.command(lambda: order.append("player"))(self.context()))
        await asyncio.sleep(0.02)
        refused = self.context()
        await winrate(None, refused)
        self.assertIn("still running", refused.respond.await_args.args[0])
        gate.set()
        await asyncio.gather(first, second)
        self.assertEqual(order, ["winrate", "player"])


class SingleFlightTests(unittest.TestCase):
    def test_an_interaction_does_not_wait_behind_a_background_request(self):
        flights, gate, calls = SingleFlight(), threading.Event(), []

        def slow():
            calls.append("background")
            gate.wait(2)
            return 1

        def background():
            with background_requests():
                flights.run("k", slow)

        thread = threading.Thread(target=background)
        thread.start()
        while not calls:
            time.sleep(0.001)
        self.assertEqual(flights.run("k", lambda: 2), 2)
        gate.set()
        thread.join()

    def test_a_kept_match_list_is_not_asked_for_again(self):
        riot = FakeRiot(None, {"NA1_1": ("p",)})
        with keeping({}):
            riot.client.match_ids("p", "NA1")
            riot.client.match_ids("p", "NA1")
        self.assertEqual(sum(riot.requests.values()), 1)
        riot.client.match_ids("p", "NA1")  # Outside a scan the list is always fresh.
        self.assertEqual(sum(riot.requests.values()), 2)


if __name__ == "__main__":
    unittest.main()

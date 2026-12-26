"""/player laning: same table as /player matchups, scored by 15-minute gold."""

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import discord

from bot_app import command_views, match_history
from bot_app.commands import history_scan_limit, matchup_report
from bot_app.commands.champ_laning import ChampLaningCommands
from bot_app.commands.champ_matchups import CounterStatsCommands
from bot_app.players import Target
from bot_app.riot import RiotAPIError
from tests.test_counterstats import _match, _timeline

GAMES = [_match("1", win=True), _match("2", win=False)]
# Behind in the game that was won, ahead in the game that was lost, then ahead again.
TIMELINES = {"1": _timeline(4_000, 5_000), "2": _timeline(6_000, 5_000), "3": _timeline(6_000, 5_000)}


class LaningCommandTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.limiter = history_scan_limit.HistoryScanLimiter()
        self.cache = Mock()
        self.cache.player_match_payloads.side_effect = lambda _puuid: list(GAMES)
        self.cache.get_timeline.side_effect = {"1": TIMELINES["1"]}.get
        self.client = Mock()
        self.client.match.side_effect = lambda match_id, _server: _match(match_id, win=False)
        self.client.match_timeline.side_effect = lambda match_id, _server: TIMELINES[match_id]
        self.lookup = AsyncMock(return_value=Target("me", "NA1", "Player#NA1"))
        self.remember = AsyncMock()
        catalog = Mock()
        catalog.return_value.by_query.side_effect = lambda name: SimpleNamespace(name=name) if name == "Garen" else None
        for patcher in (
            patch.object(history_scan_limit, "_LIMITER", self.limiter),
            patch.object(history_scan_limit, "get_settings", return_value=SimpleNamespace(discord_owner_id=99)),
            patch.object(matchup_report, "get_match_cache", return_value=self.cache),
            patch.object(matchup_report, "get_client", return_value=self.client),
            patch.object(match_history, "history_pages", side_effect=lambda *_: iter([["3"]])),
            patch.object(matchup_report, "remake_lp_changes", return_value={}),
            patch.object(matchup_report, "target_or_reply", self.lookup),
            patch.object(matchup_report, "remember_view_state", self.remember),
            patch.object(matchup_report, "log_command"),
            patch.object(matchup_report.ddragon, "catalog", catalog),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def context(self):
        order = Mock(defer=AsyncMock(), respond=AsyncMock())
        message = MagicMock(id=5)
        self.edit = message.channel.get_partial_message.return_value.edit = AsyncMock()
        order.respond.return_value = message
        return SimpleNamespace(author=SimpleNamespace(id=1), defer=order.defer, respond=order.respond, order=order)

    async def run_laning(self, champion="Garen"):
        ctx = self.context()
        await ChampLaningCommands.champ_laning.callback(
            ChampLaningCommands(Mock()), ctx, champion, "Top", None, False, None, None)
        return ctx

    async def run_matchups(self):
        ctx, cog = self.context(), CounterStatsCommands(Mock())
        await CounterStatsCommands.champ_matchups.callback(cog, ctx, "Garen", "Top", None, False, None, None)
        await asyncio.gather(*cog._scan_tasks)
        return ctx

    async def test_it_scores_games_by_gold_at_15_minutes(self):
        ctx = await self.run_laning()
        self.assertEqual([call[0] for call in ctx.order.mock_calls][:2], ["defer", "respond"])
        first = ctx.respond.await_args.kwargs["embed"].description
        self.assertIn("1 15m gold leads · 0W–1L", first)
        self.assertIn("Scanning match history…", first)
        final = self.edit.await_args.kwargs["embed"].description
        self.assertIn("3 15m gold leads · 2W–1L", final)
        self.assertNotIn("…", final)
        self.assertTrue(self.remember.await_args.args[2]["laning"])

    async def test_matchups_never_reads_a_timeline(self):
        await self.run_matchups()
        self.cache.get_timeline.assert_not_called()
        self.client.match_timeline.assert_not_called()
        self.assertIn("3 games · 1W–2L", self.edit.await_args.kwargs["embed"].description)
        self.assertFalse(self.remember.await_args.args[2]["laning"])

    async def test_only_missing_timelines_are_downloaded(self):
        await self.run_laning()
        self.assertEqual([call.args[0] for call in self.client.match_timeline.call_args_list], ["2", "3"])

    async def test_a_timeline_riot_lacks_leaves_that_game_out(self):
        self.client.match_timeline.side_effect = RiotAPIError("HTTP 404")
        with self.assertLogs(matchup_report.LOGGER, "WARNING"):
            await self.run_laning()
        self.assertIn("1 15m gold leads · 0W–1L", self.edit.await_args.kwargs["embed"].description)

    async def test_a_scan_that_misses_games_says_so_and_a_missing_timeline_does_not(self):
        await self.run_matchups()
        self.assertNotIn("Partial", self.edit.await_args.kwargs["embed"].description)
        self.client.match_timeline.side_effect = RiotAPIError("gone", status_code=404)
        await self.run_laning()
        self.assertNotIn("Partial", self.edit.await_args.kwargs["embed"].description)
        self.client.match.side_effect = RiotAPIError("down")
        await self.run_matchups()
        self.assertIn("2 games · 1W–1L · 50.0% WR · Partial history", self.edit.await_args.kwargs["embed"].description)
        self.assertTrue(self.remember.await_args.args[2]["partial"])

    async def test_a_second_scan_waits_but_matchups_does_not(self):
        await self.run_laning()
        self.lookup.reset_mock()
        blocked = await self.run_laning()
        self.assertTrue(blocked.respond.await_args.kwargs["ephemeral"])
        self.assertIn("seconds", blocked.respond.await_args.args[0])
        blocked.defer.assert_not_awaited()
        self.lookup.assert_not_awaited()
        await self.run_matchups()
        self.lookup.assert_awaited_once()

    async def test_no_result_starts_no_cooldown(self):
        await self.run_laning("Nobody")
        self.lookup.return_value = None
        await self.run_laning()
        self.lookup.return_value = Target("me", "NA1", "Player#NA1")
        with patch.object(match_history, "history_pages", side_effect=RuntimeError("scan failed")), \
                self.assertLogs(matchup_report.LOGGER, "ERROR"):
            await self.run_laning()
        self.assertEqual((self.limiter.active, self.limiter.next_start), ({}, {}))
        self.assertIn("scan failed", self.edit.await_args.kwargs["embed"].description)

    async def test_a_removed_post_still_counts_as_a_result(self):
        with patch.object(ChampLaningCommands, "_follow", AsyncMock(side_effect=discord.NotFound(
                Mock(status=404, reason="Not Found"), "Unknown Message"))):
            await self.run_laning()
        self.assertIn(1, self.limiter.next_start)

    async def test_a_long_download_shows_progress(self):
        async def slow(_load, *_args, progress=None, **_kwargs):
            progress(1, 3)
            await asyncio.sleep(0.05)
            return TIMELINES

        view = matchup_report.CounterStatsView(
            GAMES, "me", "Garen", "All Games", "Top", False, "Player#NA1", 1, laning=True)
        message = self.context().respond.return_value
        with patch.object(matchup_report, "run_background", slow), \
                patch.object(history_scan_limit, "_PROGRESS_SECONDS", 0.01):
            found = await ChampLaningCommands(Mock())._follow(
                message, view, "Loading lane data", matchup_report._load_timelines, GAMES, "me")
        self.assertEqual(found, TIMELINES)
        self.edit.assert_awaited_once()
        self.assertIn("1/3 games", self.edit.await_args.kwargs["embed"].description)

    async def test_buttons_on_older_laning_posts_still_answer(self):
        """A post made by matchups laning:true before the split, after a restart."""
        import time
        state = {"message_id": (int(time.time() * 1000) - 1420070400000) << 22, "kind": "counterstats", "payload": {
            "puuid": "me", "server": "NA1", "champion": "Garen", "queue_scope": "All Games",
            "player_role": "Top", "usage_filter": False, "player_name": "Player#NA1",
            "author_id": 1, "laning": True, "enemy_role": "All Roles", "page": 0}}
        for laning, expected in ((True, "1 15m gold leads · 0W–1L"), (False, "2 games · 1W–1L")):
            with self.subTest(laning=laning):
                state["payload"]["laning"] = laning
                bot = Mock()
                with patch.object(command_views, "load_embed_button_states", return_value=[state]):
                    self.assertEqual(command_views.register_persistent_command_views(bot), 1)
                view = bot.add_view.call_args.args[0]
                click = SimpleNamespace(
                    message=Mock(), response=Mock(defer=AsyncMock()), edit_original_response=AsyncMock())
                await next(b for b in view.children if b.label == "Top").callback(click)
                click.response.defer.assert_awaited_once()
                self.assertIn(expected, click.edit_original_response.await_args.kwargs["embed"].description)
        self.client.match_timeline.assert_not_called()


if __name__ == "__main__":
    unittest.main()

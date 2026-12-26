"""Ensure repeated champion reports cannot start overlapping history work."""

import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from bot_app.commands import history_scan_limit
from bot_app.commands.champ_roles import ChampionPoolCommands
from bot_app.commands.champ_builds import ChampStatsCommands
from bot_app.commands.winrate import WinrateCommands
from bot_app.players import Target
from bot_app.riot import RiotAPIError, RiotUnavailableError


def context(user_id=1):
    return SimpleNamespace(
        author=SimpleNamespace(id=user_id), defer=AsyncMock(), respond=AsyncMock(),
    )


class HistoryScanLimitTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        settings_patch = patch.object(history_scan_limit, "get_settings", return_value=SimpleNamespace(discord_owner_id=99))
        settings_patch.start()
        self.addCleanup(settings_patch.stop)
        self.limiter = history_scan_limit.HistoryScanLimiter()
        self.guard_patch = patch.object(history_scan_limit, "_LIMITER", self.limiter)
        self.guard_patch.start()
        self.addCleanup(self.guard_patch.stop)

    async def test_cooldown_shared_between_actual_commands_before_lookup(self):
        first, second = context(), context()
        first.respond.return_value = message = MagicMock(id=5)
        message.channel.get_partial_message.return_value.edit = AsyncMock()
        target = Target("p", "NA1", "Player#NA1")
        with patch("bot_app.commands.champ_roles.log_command"), patch(
            "bot_app.commands.champ_roles.target_or_reply", new=AsyncMock(return_value=target)
        ) as pool_lookup, patch(
            "bot_app.commands.champ_roles.run_background", new=AsyncMock(return_value=([], 0, 0, False))
        ), patch(
            "bot_app.commands.champ_builds.target_or_reply", new=AsyncMock()
        ) as stats_lookup:
            await ChampionPoolCommands.champ_roles.callback(MagicMock(), first)
            await ChampStatsCommands.champ_builds.callback(
                MagicMock(), second, "Garen", None, None, None, False, None, None, True,
            )
        pool_lookup.assert_awaited_once()
        stats_lookup.assert_not_awaited()
        second.defer.assert_not_awaited()
        self.assertTrue(second.respond.call_args.kwargs["ephemeral"])
        self.assertIn("seconds", second.respond.call_args.args[0])

    async def test_riot_trouble_during_a_lookup_starts_no_cooldown(self):
        for _attempt in range(2):
            with patch("bot_app.commands.champ_roles.log_command"), patch(
                "bot_app.commands.shared.target_for", new=AsyncMock(side_effect=RiotUnavailableError())
            ), self.assertRaises(RiotUnavailableError):
                await ChampionPoolCommands.champ_roles.callback(MagicMock(), context())
        self.assertEqual((self.limiter.active, self.limiter.next_start), ({}, {}))

    async def test_stats_scan_remains_blocked_after_minute_until_finished(self):
        started, finish = asyncio.Event(), asyncio.Event()

        async def scan(*args):
            started.set()
            await finish.wait()

        target = SimpleNamespace(puuid="p", server="NA", riot_id="Player#NA")
        cog = ChampStatsCommands(MagicMock())
        with patch("bot_app.commands.champ_builds.log_command"), patch(
            "bot_app.commands.shared.target_for", new=AsyncMock(return_value=target)
        ), patch("bot_app.commands.champ_builds.ddragon.catalog") as catalog, patch.object(
            cog, "_finish_scan", side_effect=scan
        ), patch.object(history_scan_limit, "monotonic", return_value=100) as now:
            catalog.return_value.by_query.return_value = SimpleNamespace(name="Garen")
            task = asyncio.create_task(ChampStatsCommands.champ_builds.callback(
                cog, context(), "Garen", None, None, None, False, None, None, True,
            ))
            try:
                await asyncio.wait_for(started.wait(), 2)
                now.return_value = 161
                self.assertIn("still running", self.limiter.acquire(1))  # What /winrate is told.
                self.assertIsNone(self.limiter.acquire(2))
            finally:
                finish.set()
                await task
            self.assertIsNone(self.limiter.acquire(1))

    async def test_only_a_result_keeps_the_cooldown(self):
        """An error or a scan without a result frees the user at once."""
        outcome = AsyncMock()

        @history_scan_limit.limit_history_scan
        async def scan(self, ctx):
            return await outcome()

        with patch.object(history_scan_limit, "monotonic", return_value=100) as now:
            outcome.side_effect = RuntimeError("scan failed")
            with self.assertRaises(RuntimeError):
                await scan(None, context())
            outcome.side_effect = asyncio.CancelledError
            with self.assertRaises(asyncio.CancelledError):
                await scan(None, context())
            outcome.side_effect, outcome.return_value = None, False
            await scan(None, context())
            self.assertEqual((self.limiter.active, self.limiter.next_start), ({}, {}))
            outcome.return_value = True
            await scan(None, context())
            self.assertNotIn(1, self.limiter.active)
            self.assertIn("60 seconds", self.limiter.acquire(1))
            now.return_value = 160
            self.assertIsNone(self.limiter.acquire(1))

    async def run_command(self, name, *, target=None, scan=None):
        """Run one real scan command and return whether the user must now wait."""
        message = MagicMock(id=5)
        message.edit = AsyncMock()
        message.channel.fetch_message = AsyncMock(return_value=message)
        message.channel.get_partial_message.return_value.edit = AsyncMock()
        ctx = context()
        ctx.respond.return_value = message
        module = f"bot_app.commands.{name}"
        view = MagicMock()
        view.return_value.render.return_value = (MagicMock(), None)
        with patch(f"{module}.log_command"), patch(
            f"{module}.target_or_reply", new=AsyncMock(return_value=target)
        ), patch(f"{module}.run_background", new=AsyncMock(side_effect=scan)), patch(
            "bot_app.ddragon.catalog"
        ) as catalog, patch(f"{module}.remember_view_state", new=AsyncMock(), create=True), patch(
            f"{module}.WinrateView", view, create=True
        ), patch(f"{module}.ChampStatsView", view, create=True), patch(
            f"{module}._stats_embed", create=True
        ):
            catalog.return_value.by_query.return_value = SimpleNamespace(name="Garen")
            if name == "champ_roles":
                await ChampionPoolCommands.champ_roles.callback(MagicMock(), ctx)
            elif name == "winrate":
                await WinrateCommands.winrate.callback(None, ctx)
            else:
                await ChampStatsCommands.champ_builds.callback(
                    ChampStatsCommands(MagicMock()), ctx, "Garen", None, None, None, False, None, None, True)
        self.assertEqual(self.limiter.active, {})
        waiting = 1 in self.limiter.next_start
        self.limiter.next_start.clear()
        return waiting

    async def test_each_command_keeps_the_cooldown_only_after_a_result(self):
        target = Target("p", "NA1", "Player#NA1")
        reports = {"champ_roles": ([], 0, 0, False), "champ_builds": MagicMock(), "winrate": {}}
        for name, report in reports.items():
            with self.subTest(name):
                self.assertFalse(await self.run_command(name))
                with patch(f"bot_app.commands.{name}.LOGGER"):
                    self.assertFalse(await self.run_command(
                        name, target=target, scan=RiotAPIError("Riot is down")))
                self.assertTrue(await self.run_command(name, target=target, scan=[report]))

    async def test_owner_bypasses_cooldown_but_not_active_scan(self):
        started, finish = asyncio.Event(), asyncio.Event()
        calls = []
        @history_scan_limit.limit_history_scan
        async def scan(self, ctx):
            calls.append(ctx.author.id)
            if len(calls) == 1:
                started.set()
                await finish.wait()
        with patch.object(history_scan_limit, "monotonic", return_value=100):
            task = asyncio.create_task(scan(None, context(99)))
            try:
                await asyncio.wait_for(started.wait(), 2)
                blocked = context(99)
                await scan(None, blocked)
                self.assertIn("still running", blocked.respond.call_args.args[0])
                self.assertEqual(calls, [99])
            finally:
                finish.set()
                await task
            await scan(None, context(99))
            await scan(None, context(99))
            self.assertEqual(calls, [99, 99, 99])
            self.assertNotIn(99, self.limiter.next_start)

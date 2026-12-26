"""Regression cases for TFT rank history and the slash-command response."""

import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from bot_app.charts import LP_CHART_FILENAME, _lp_point_labels
from bot_app.commands.tft_lp_graph import TftLpGraphCommands
from bot_app.ranks import RankSnapshot
from bot_app.store import Account, TftPlayerState, save_tft_accounts, save_tft_tracker_state
from tests.support import temporary_state


class HistoryTests(unittest.TestCase):
    def test_dated_legacy_baseline_survives_first_update_and_reload(self):
        rank = RankSnapshot("GRANDMASTER", "", 511, updated_at=100)
        state = TftPlayerState.from_json({"rank": rank.to_state()})
        state.record_rank(RankSnapshot("CHALLENGER", "", 550, updated_at=200))
        state = TftPlayerState.from_json(state.to_json())
        self.assertEqual([p["t"] for p in state.history], [100, 200])
        self.assertEqual(_lp_point_labels(state.history[0]["v"], state.history[0]["tier"]), ("GM", "511LP"))
        self.assertEqual(TftPlayerState.from_json({"rank": {"tier": "GOLD"}}).history, [])


class CommandTests(unittest.IsolatedAsyncioTestCase):
    async def test_default_account_and_window_share_the_same_chart_and_summary(self):
        now = int(time.time())
        state = TftPlayerState()
        for age, lp in ((31, 5), (4, 53), (0, 81)):
            state.record_rank(RankSnapshot("GOLD", "II", lp, updated_at=now - age * 86400))
        ctx = SimpleNamespace(author=SimpleNamespace(id=1), defer=AsyncMock(), respond=AsyncMock())
        cog = TftLpGraphCommands()
        with temporary_state(), patch("bot_app.commands.tft_lp_graph.render_lp_chart") as render:
            save_tft_accounts({"1": Account("1", "tft-player", "NA1", "Tactician#TAG")})
            save_tft_tracker_state({"1": state})
            await cog.tft_lp_graph.callback(cog, ctx, None, None)
        ctx.defer.assert_awaited_once()
        render.assert_called_once_with(state.history[1:], show_scale=True)
        reply = ctx.respond.call_args.kwargs
        self.assertIn("Tactician#TAG", reply["embed"].title)
        self.assertIn("+28 LP", reply["embed"].description)
        self.assertIn("2 recorded standings", reply["embed"].description)
        self.assertEqual(reply["embed"].image.url, f"attachment://{LP_CHART_FILENAME}")
        self.assertIs(reply["file"], render.return_value)

    async def test_empty_window_skips_chart(self):
        ctx = SimpleNamespace(author=SimpleNamespace(id=1), defer=AsyncMock(), respond=AsyncMock())
        cog = TftLpGraphCommands()
        with temporary_state(), patch("bot_app.commands.tft_lp_graph.render_lp_chart") as render:
            save_tft_accounts({"1": Account("1", "tft-player", "NA1", "Tactician#TAG")})
            await cog.tft_lp_graph.callback(cog, ctx, None, None)
        render.assert_not_called()
        self.assertIn("No recorded standings", ctx.respond.call_args.kwargs["embed"].description)

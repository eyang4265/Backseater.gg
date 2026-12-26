"""The ``/tft-match-history`` command's row formatting and queue filter."""

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from bot_app.commands.shared import Target
from bot_app.commands.tft_match_history import TftMatchHistoryCommands, _history_line


def _match(match_id: str, *, placement: int, queue_id: int = 1100, puuid: str = "me") -> dict:
    return {
        "metadata": {"match_id": match_id},
        "info": {
            "queue_id": queue_id,
            "game_length": 1800.0,
            "game_datetime": 1_700_000_000_000,
            "participants": [
                {
                    "puuid": puuid,
                    "placement": placement,
                    "level": 8,
                    "players_eliminated": placement % 3,
                },
                {"puuid": "other", "placement": 1 if placement != 1 else 2},
            ],
        },
    }


class HistoryLineTests(unittest.TestCase):
    def test_top_four_and_first_place_markers(self) -> None:
        line, top = _history_line(_match("NA1_1", placement=1), "me")
        self.assertEqual(top, 1)
        self.assertIn("🥇", line)
        self.assertIn("#1", line)
        self.assertNotIn("elim", line)
        self.assertIn("TFT Ranked", line)

        line, top = _history_line(_match("NA1_2", placement=6), "me")
        self.assertEqual(top, 6)
        self.assertIn("❌", line)

    def test_missing_participant_is_dropped(self) -> None:
        self.assertIsNone(_history_line(_match("NA1_3", placement=2), "absent"))

    def test_row_timestamp_is_game_datetime_not_future(self) -> None:
        line, _ = _history_line(_match("NA1_4", placement=3), "me")
        self.assertIn("<t:1700000000:R>", line)
        self.assertNotIn("<t:1700001800:R>", line)


class CommandTests(unittest.IsolatedAsyncioTestCase):
    async def _run(self, *, queue=None, ids, matches, deltas=None):
        ctx = SimpleNamespace(
            author=SimpleNamespace(id=1),
            defer=AsyncMock(),
            respond=AsyncMock(),
        )
        client = Mock()
        client.tft_match_ids.return_value = ids
        client.tft_match.side_effect = lambda match_id, server: matches[match_id]
        cog = TftMatchHistoryCommands(Mock())
        with patch(
            "bot_app.commands.tft_match_history.tft_target_for",
            AsyncMock(return_value=Target("me", "NA1", "Me#NA1")),
        ), patch(
            "bot_app.commands.tft_match_history.get_client", return_value=client
        ), patch(
            "bot_app.commands.tft_match_history.riot_to_thread",
            lambda fn, *a, **k: _immediate(fn, *a, **k),
        ), patch(
            "bot_app.commands.tft_match_history.set_tft_player_author"
        ), patch(
            "bot_app.commands.tft_match_history.tft_match_lp_changes", return_value=deltas or {}
        ):
            await cog.tft_match_history.callback(cog, ctx, None, None, queue)
        return ctx

    async def test_lists_recent_placements_with_score(self) -> None:
        ids = ["NA1_1", "NA1_2", "NA1_3"]
        matches = {
            "NA1_1": _match("NA1_1", placement=1),
            "NA1_2": _match("NA1_2", placement=7),
            "NA1_3": _match("NA1_3", placement=3),
        }
        ctx = await self._run(ids=ids, matches=matches)
        embed = ctx.respond.call_args.kwargs["embed"]
        self.assertEqual(embed.title, "TFT Match History (2 top 4 · 1 bottom 4 · Avg placement 3.67)")
        self.assertEqual(embed.description.count("\n\n"), 2)

    async def test_ranked_placements_get_the_change_for_the_exact_match(self) -> None:
        ids = ["1", "2", "3", "4"]
        matches = {
            "1": _match("1", placement=2), "2": _match("2", placement=7),
            "3": _match("3", placement=1, queue_id=1160), "4": _match("4", placement=4),
        }
        ctx = await self._run(ids=ids, matches=matches, deltas={"1": 21, "2": -31, "3": 50})
        rows = ctx.respond.call_args.kwargs["embed"].description.split("\n\n")
        self.assertIn("**#2** · +21 LP", rows[0])
        self.assertIn("**#7** · -31 LP", rows[1])
        self.assertNotIn(" LP", rows[2])
        self.assertNotIn(" LP", rows[3])

    async def test_queue_filter_excludes_other_modes(self) -> None:
        ids = ["NA1_1", "NA1_2"]
        matches = {
            "NA1_1": _match("NA1_1", placement=2, queue_id=1100),
            "NA1_2": _match("NA1_2", placement=4, queue_id=1130),
        }
        ctx = await self._run(queue="TFT Ranked", ids=ids, matches=matches)
        embed = ctx.respond.call_args.kwargs["embed"]
        self.assertIn("1 top 4 · 0 bottom 4 · Avg placement 2.00", embed.title)


async def _immediate(fn, *args, **kwargs):
    return fn(*args, **kwargs)


if __name__ == "__main__":
    unittest.main()

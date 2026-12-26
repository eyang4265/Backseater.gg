"""Compact League match history and role filtering."""

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from bot_app.commands import shared
from bot_app.commands.player import match_history
from bot_app.commands.shared import Target
from bot_app.history import format_match_history_line, match_history_score


class MatchHistoryLineTests(unittest.TestCase):
    def setUp(self) -> None:
        """Prepare fixtures for the test case."""
        self.info = {"queueId": 420, "gameDuration": 1_505}
        self.participant = {
            "win": True,
            "kills": 8,
            "deaths": 2,
            "assists": 6,
            "totalMinionsKilled": 180,
            "neutralMinionsKilled": 12,
        }

    def test_includes_the_players_result_and_game_summary(self) -> None:
        """Verify that includes the players result and game summary."""
        self.assertEqual(
            format_match_history_line(
                self.info,
                self.participant,
                champion_label="Wukong",
                time_label="3 hours ago",
            ),
            "🟦 **Wukong** — Victory\n"
            "Ranked Solo/Duo · 8/2/6 · 192 CS · 25:05 · 3 hours ago",
        )

    def test_only_solo_rows_show_an_attributed_lp_change(self) -> None:
        for queue, delta, expected in ((420, -18, "-18 LP"), (420, 0, "+0 LP"),
                                       (420, None, None), (440, 24, None), (450, 12, None)):
            with self.subTest(queue=queue, delta=delta):
                row = format_match_history_line(
                    {**self.info, "queueId": queue}, self.participant,
                    champion_label="Wukong", time_label="now", lp_change=delta,
                )
                if expected:
                    self.assertIn(expected, row.splitlines()[0])
                else:
                    self.assertNotIn(" LP", row)

    def test_a_loss_uses_a_red_result_marker(self) -> None:
        """Verify that a loss uses a red result marker."""
        self.participant["win"] = False
        self.assertTrue(
            format_match_history_line(
                self.info, self.participant, champion_label="Wukong", time_label="now"
            ).startswith("🟥 **Wukong** — Defeat")
        )

    def test_score_counts_the_displayed_player_results(self) -> None:
        """Verify that the history score counts wins and losses."""
        matches = [
            {"info": {"participants": [{"puuid": "p", "win": True}]}},
            {"info": {"participants": [{"puuid": "p", "win": False}]}},
            {"info": {"participants": [{"puuid": "p", "win": True}]}},
        ]
        self.assertEqual(match_history_score(matches, "p"), (2, 1))


class MatchHistoryRoleTests(unittest.IsolatedAsyncioTestCase):
    async def test_shows_latest_ten_role_matches_across_pages(self) -> None:
        """Match the selected player's role and honor the other active filters."""
        client = Mock()
        first_page = [f"wrong-role-{index}" for index in range(100)]
        expected = [f"match-{index}" for index in range(10)]
        client.match_ids.side_effect = [
            first_page,
            [first_page[-1], "aram", "flex", "other-champion", *expected, "too-old"],
        ]

        def payload(match_id, server):
            player = {"puuid": "me", "championName": "Ashe", "win": True}
            if match_id in expected:
                player["kills"] = 10 - expected.index(match_id)
            if match_id in first_page:
                player.update(teamPosition="TOP", individualPosition="BOTTOM")
            else:
                player["individualPosition"] = "BOTTOM"
            if match_id == "other-champion":
                player["championName"] = "Jinx"
            return {
                "info": {
                    "queueId": 440 if match_id == "flex" else 420,
                    "mapId": 12 if match_id == "aram" else 11,
                    "gameDuration": 1800,
                    "gameEndTimestamp": 1_700_000_000_000,
                    "participants": [player, {"puuid": "other", "teamPosition": "BOTTOM"}],
                },
            }

        client.match.side_effect = payload
        ctx = SimpleNamespace(defer=AsyncMock(), respond=AsyncMock())
        cog = match_history.MatchHistoryCommands()
        with patch.object(
            shared, "target_for", AsyncMock(return_value=Target("me", "NA1", "Me#NA1"))
        ), patch.object(
            match_history, "get_client", return_value=client
        ), patch.object(
            match_history.ddragon, "catalog", return_value=None
        ), patch.object(
            match_history, "ranked_match_lp_changes", return_value={expected[0]: 21}
        ) as lp_lookup, patch.object(match_history, "set_player_author"):
            await cog.match_history.callback(cog, ctx, None, None, "Ranked Solo/Duo", "Ashe", "ADC")

        ctx.defer.assert_awaited_once()
        ctx.respond.assert_awaited_once()
        requests = [call.kwargs for call in client.match_ids.call_args_list]
        self.assertEqual([request["start"] for request in requests], [0, 100])
        self.assertEqual(requests[0]["end_time"], requests[1]["end_time"])
        self.assertEqual([call.args[0] for call in client.match.call_args_list].count(first_page[-1]), 1)
        lp_lookup.assert_called_once_with("me", expected)
        embed = ctx.respond.call_args.kwargs["embed"]
        self.assertEqual(embed.footer.text, "ADC · Ranked Solo/Duo · Ashe")
        self.assertEqual(embed.title, "Match History (10W 0L)")
        rows = embed.description.split("\n\n")
        self.assertEqual(len(rows), 10)
        self.assertIn("+21 LP", rows[0])
        for index, row in enumerate(rows):
            self.assertIn(f" · {10 - index}/0/0 · ", row)


if __name__ == "__main__":
    unittest.main()

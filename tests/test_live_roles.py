"""Live role training and saved prediction regressions."""

import asyncio
import unittest
from unittest.mock import patch

from bot_app.announce import build_live_game_embed, format_live_game
from bot_app.announcement_models import (
    LiveGameAnnouncement,
    TrackedPlayer,
    live_game_announcement_from_payload,
    live_game_announcement_payload,
)
from bot_app.live_roles import DAY_MS, LiveRoleModel, log_live_role_result, ranked_role_labels
from bot_app.match_cache import MatchCache
from bot_app.render import TeamColumns
from bot_app.positions import POSITION_LABELS, ROLE_ORDER, assign_team_positions

NOW = 2_000_000_000_000


def _match(end_ms, queue=420):
    return {
        "queueId": queue,
        "gameEndTimestamp": end_ms,
        "participants": [
            {
                "puuid": f"{team}-{champion}",
                "teamId": team,
                "championId": champion,
                "teamPosition": role,
            }
            for team in (100, 200)
            for champion, role in enumerate(POSITION_LABELS, start=1)
        ],
    }


class LiveRoleTests(unittest.TestCase):
    def test_model_refresh_learns_once_per_match_and_weights_recent_games(self):
        cache = MatchCache(":memory:")
        self.addCleanup(cache.close)
        cache.put("NA1_1", "NA1", {"info": _match(NOW - 30 * DAY_MS)})
        cache.put("NA1_2", "NA1", {"info": _match(NOW - 91 * DAY_MS)})
        cache.put("NA1_3", "NA1", {"info": _match(NOW - DAY_MS, queue=450)})
        model = LiveRoleModel()

        with (
            patch("bot_app.live_roles.get_match_cache", return_value=cache),
            patch("bot_app.live_roles.time.time", return_value=NOW / 1000),
            patch("bot_app.live_roles.time.monotonic") as clock,
        ):
            clock.return_value = 10
            self.assertEqual(model.counts()[1]["Top"], 1.0)
            newer = {"info": _match(NOW, queue=440)}
            cache.put("NA1_4", "NA1", newer)
            cache.put("NA1_4", "NA1", newer)
            self.assertEqual(model.counts()[1]["Top"], 1.0)
            clock.return_value = 311
            self.assertEqual(model.counts()[1]["Top"], 3.0)
            clock.return_value = 612
            self.assertEqual(model.counts()[1]["Top"], 3.0)

    def test_labels_reject_remakes_and_duplicate_lanes(self):
        remake = _match(NOW)
        remake["participants"][0]["gameEndedInEarlySurrender"] = True
        self.assertEqual(ranked_role_labels(remake), {})
        duplicate = _match(NOW)
        duplicate["participants"][0]["teamPosition"] = "MIDDLE"
        self.assertEqual(ranked_role_labels(duplicate), {})

    def test_learned_roles_can_override_tags_but_keep_smite(self):
        players = [{"championId": index} for index in range(1, 6)]
        players[1]["spell1Id"] = 11
        champions = ["First", "Second", "Third", "Fourth", "Fifth"]
        tags = {"First": ("Mage",), "Third": ("Fighter",),
                "Fourth": ("Marksman",), "Fifth": ("Support",)}
        self.assertEqual(
            assign_team_positions(players, champions, tags),
            ["Mid", "Jungle", "Top", "Bottom", "Support"],
        )
        self.assertEqual(
            assign_team_positions(players, champions, tags, role_counts={
                1: {"Top": 40}, 2: {"Support": 40}, 3: {"Mid": 40},
            }),
            list(ROLE_ORDER),
        )

    def test_saved_prediction_is_compared_by_roster_and_survives_restore(self):
        info = _match(NOW)
        roster = list(reversed(info["participants"]))
        positions = tuple(POSITION_LABELS[p["teamPosition"]] for p in roster)
        game = LiveGameAnnouncement("Live", {"participants": roster}, set(),
                                    predicted_positions=positions)
        snapshot = live_game_announcement_payload(game)
        self.assertEqual(live_game_announcement_from_payload(snapshot), game)
        with self.assertLogs("bot_app.live_roles", level="INFO") as logs:
            log_live_role_result("NA1_1", snapshot, info)
        self.assertIn("matched 10/10", logs.output[0])

    def test_shared_live_embed_receives_original_prediction_in_every_view(self):
        roster = _match(NOW)["participants"]
        game = {"participants": roster, "gameQueueConfigId": 440, "platformId": "NA1"}
        tracked = [TrackedPlayer(roster[0]["puuid"], "Player#NA1")]
        weights = {
            champion: {role: 40}
            for champion, role in enumerate(reversed(ROLE_ORDER), start=1)
        }
        with (
            patch("bot_app.ddragon.catalog", return_value=None),
            patch("bot_app.announce.streak_marker", return_value=""),
            patch("bot_app.announce.remember_game_partymates"),
            patch("bot_app.render.live_role_model.counts", return_value=weights) as counts,
            patch("bot_app.announce.build_lobby_columns", return_value=TeamColumns()) as columns,
        ):
            announcement = format_live_game(game, tracked)
            self.assertEqual(announcement.predicted_positions, tuple(reversed(ROLE_ORDER)) * 2)
            for opts in ({}, {"show_rank_names": True}, {"show_mastery": True}):
                asyncio.run(build_live_game_embed(announcement, **opts))
                self.assertEqual(
                    columns.call_args.kwargs["predicted_positions"],
                    announcement.predicted_positions,
                )
            counts.assert_called_once()

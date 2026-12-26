"""Live role training and saved prediction regressions."""

import asyncio
import re
import unittest
from contextlib import contextmanager
from unittest.mock import Mock, patch

from bot_app.announce import build_live_game_embed, format_live_game
from bot_app.announcement_models import (
    LiveGameAnnouncement,
    TrackedPlayer,
    live_game_announcement_from_payload,
    live_game_announcement_payload,
)
from bot_app.live_roles import DAY_MS, LiveRoleModel, log_live_role_result, ranked_role_labels
from bot_app.match_cache import MatchCache
from bot_app.render import TeamColumns, build_lobby_columns
from bot_app.render_lookups import _PlayerLookup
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
            patch("bot_app.announce_formatting.streak_marker", return_value=""),
            patch("bot_app.announce_formatting.remember_game_partymates"),
            patch("bot_app.render_lookups.live_role_model.counts", return_value=weights) as counts,
            patch("bot_app.announce_embeds.build_lobby_columns", return_value=TeamColumns()) as columns,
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

    def test_tracked_list_follows_the_team_columns_role_order(self):
        """A Flex lineup lists players in role order, whatever order they arrive in."""
        # Champion IDs, spells, and roster order come from a real Ranked Flex lobby.
        blue = [("Blytee", 19, 11), ("cosmaster23", 48, 14), ("SeaSaltCaramel", 51, 21),
                ("kiwizzz", 267, 7), ("StealthSwifter", 84, 14)]
        roles = {19: "Jungle", 48: "Top", 51: "Bottom", 267: "Support", 84: "Mid"}
        game = {
            "gameQueueConfigId": 440, "platformId": "NA1", "mapId": 11, "gameMode": "CLASSIC",
            "participants": [
                {"puuid": name, "teamId": 100, "championId": champion, "spell1Id": spell}
                for name, champion, spell in blue
            ] + [{"puuid": f"red-{index}", "teamId": 200, "championId": index} for index in range(1, 6)],
        }
        names = ["StealthSwifter", "SeaSaltCaramel", "kiwizzz", "Blytee"]
        with self._live_patches(), patch(
            "bot_app.render_lookups.live_role_model.counts",
            return_value={champion: {role: 40} for champion, role in roles.items()},
        ) as counts:
            for order in (names, names[::-1]):
                live = format_live_game(game, [TrackedPlayer(n, f"{n}#NA1", "NA1") for n in order])
                self.assertEqual(
                    self._listed(live), ["Blytee", "StealthSwifter", "SeaSaltCaramel", "kiwizzz"]
                )
                self.assertEqual(live.highlight_puuids, set(names))
                restored = live_game_announcement_from_payload(live_game_announcement_payload(live))
                self.assertEqual(restored, live)
            self.assertEqual(counts.call_count, 2)

    def test_tracked_list_matches_columns_in_every_mode_with_roles(self):
        """Blue comes before red, each in the order its column shows."""
        tags = {f"C{champion}": tag for champion, tag in enumerate(
            (("Support",), ("Marksman",), ("Mage",), ("Fighter",), ("Tank", "Fighter")), start=1)}
        catalog = Mock(by_key=lambda key: Mock(internal_id=f"C{key}", **{"name": f"C{key}"}))
        roster = [
            {"puuid": f"{team}-{champion}", "teamId": team, "championId": champion,
             "spell1Id": 11 if champion == 5 else 4}
            for team in (200, 100) for champion in range(1, 6)
        ]
        tracked = [TrackedPlayer(p["puuid"], f"{p['puuid']}#NA1", "NA1") for p in roster]
        by_role = [f"{team}-{champion}" for team in (100, 200) for champion in (4, 5, 3, 2, 1)]
        given = [p["puuid"] for p in roster]
        with (
            self._live_patches(catalog, tags),
            patch("bot_app.render_lookups.live_role_model.counts", return_value={}),
            patch("bot_app.render._lookup_player",
                  side_effect=lambda puuid, *_: _PlayerLookup(f"{puuid}#NA1", None, True)),
            patch("bot_app.render._partymate_puuids", return_value=set()),
            patch("bot_app.render.tracked_puuids", return_value=[]),
            patch("bot_app.render.teammate_puuids", return_value=[]),
            patch("bot_app.render._five_stack_puuids", return_value=set()),
            patch("bot_app.render._repeat_encounter_markers", return_value={}),
        ):
            for queue, map_id, mode, ordered in (
                (420, 11, "CLASSIC", True), (440, 11, "CLASSIC", True), (400, 11, "CLASSIC", True),
                (700, 11, "CLASSIC", True), (710, 11, "CLASSIC", True), (3100, 11, "CLASSIC", True),
                (480, 11, "SWIFTPLAY", True), (900, 11, "URF", False), (450, 12, "ARAM", False),
                (720, 12, "ARAM", False), (2400, 12, "KIWI", False), (1750, 30, "CHERRY", False),
            ):
                with self.subTest(queue=queue):
                    game = {"gameQueueConfigId": queue, "mapId": map_id, "gameMode": mode,
                            "platformId": "NA1", "participants": roster}
                    live = format_live_game(game, tracked)
                    self.assertEqual(self._listed(live), by_role if ordered else given)
                    if ordered:
                        columns = build_lobby_columns(
                            game, "NA1", predicted_positions=live.predicted_positions)
                        shown = [re.search(r"\d00-\d", row).group()
                                 for row in columns.blue_names + columns.red_names]
                        self.assertEqual(shown, by_role)

    @staticmethod
    def _listed(announcement):
        """Names in the summary under the header, in order."""
        return [re.search(r"\[(.+?)#", line).group(1) for line in announcement.text.splitlines()[1:]]

    @contextmanager
    def _live_patches(self, catalog=None, tags=None):
        """Format live games without stored data, champion metadata, or Riot."""
        with (
            patch("bot_app.ddragon.catalog", return_value=catalog),
            patch("bot_app.ddragon.champion_tags_by_internal_id", return_value=tags or {}),
            patch("bot_app.emoji.champion_emoji", return_value=""),
            patch("bot_app.announce_formatting.fetch_rank", return_value=None),
            patch("bot_app.announce_formatting.streak_marker", return_value=""),
            patch("bot_app.announce_formatting.remember_game_partymates"),
        ):
            yield

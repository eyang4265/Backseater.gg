"""Announcement presentation helpers."""

import asyncio
import io
import re
import unittest
from itertools import product
from unittest.mock import AsyncMock, Mock, patch
from urllib.parse import quote

import discord

from bot_app.announce import (
    MatchAnnouncement,
    LiveGameAnnouncement,
    LiveGameAnnouncementView,
    TrackedPlayer,
    _ChartSelect,
    _InventoryChartSelect,
    _MatchDisplaySelect,
    _MatchInventoryView,
    _MatchRatingView,
    _RatingChartSelect,
    _LiveDisplaySelect,
    _CHART_CACHE,
    _build_match_chart,
    _fetch_match_timeline,
    build_live_game_embed,
    build_announcement_embed,
    build_rating_embed,
    format_live_game,
    format_match,
    gold_embed,
    publish_live_games,
    remember_match_view_state,
    MatchAnnouncementView,
)
from bot_app.ranks import RankSnapshot
from bot_app.store import Account, PlayerState
from bot_app.queues import FLEX_QUEUE_ID, SOLO_QUEUE_ID
from bot_app.rating import PlayerRating, RatingBuckets
from bot_app.render import TeamColumns
from bot_app.riot import RiotAPIError

from tests.support import patch_all


class CompletedSummaryTests(unittest.IsolatedAsyncioTestCase):
    """The tracked-player lines above the completed-match team columns."""

    ROLES = ("TOP", "JUNGLE", "MIDDLE", "BOTTOM", "UTILITY")
    SHUFFLED = ("UTILITY", "MIDDLE", "TOP", "BOTTOM", "JUNGLE")

    def setUp(self) -> None:
        for name, value in (
            ("bot_app.announce_formatting.ddragon.catalog", None),
            ("bot_app.render_details.ddragon.champion_tags_by_internal_id", {}),
            ("bot_app.announce_formatting.remember_game_partymates", None),
            ("bot_app.announce_formatting.streak_marker", ""),
        ):
            patcher = patch(name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _match(self, queue_id=420, *, roles=True, red=()):
        """A finished game whose participants are named after their roles."""
        return {"info": {
            "gameEndTimestamp": 1_700_000_000_000, "gameDuration": 1500,
            "queueId": queue_id, "platformId": "NA1",
            "participants": [{
                "puuid": role, "teamId": 200 if role in red else 100, "win": role not in red,
                "championName": "Ahri", "championId": 103,
                "kills": 5, "deaths": 2, "assists": 6,
                "pentaKills": int(role == "MIDDLE"),
                "teamPosition": role if roles else "",
                "individualPosition": role if roles else "Invalid",
            } for role in self.ROLES],
        }}

    def _lines(self, match):
        players = [
            TrackedPlayer(role, f"{role}#NA1", "NA1", rank=RankSnapshot("GOLD", "II", 37), lp_change="+25 LP")
            for role in self.SHUFFLED
        ]
        return format_match(match, players).text.splitlines()[1:]

    def _order(self, lines):
        return tuple(next(role for role in self.ROLES if f"[{role}]" in line) for line in lines)

    def test_players_follow_role_order_without_kda(self) -> None:
        lines = self._lines(self._match())
        self.assertEqual(self._order(lines), self.ROLES)
        for role, line in zip(self.ROLES, lines):
            self.assertNotIn("5/2/6", line)
            self.assertRegex(line, r"\) 🖐️ \| Gold II" if role == "MIDDLE" else r"\) \| Gold II")
            self.assertTrue(line.endswith(" | +25 LP"))

    def test_opposing_players_keep_their_result_labels(self) -> None:
        lines = self._lines(self._match(red=("TOP", "BOTTOM")))
        self.assertEqual(self._order(lines), self.ROLES)
        for role, line in zip(self.ROLES, lines):
            self.assertTrue(line.startswith("**Defeat** — " if role in ("TOP", "BOTTOM") else "**Victory** — "))

    def test_modes_without_roles_keep_the_given_order(self) -> None:
        for queue_id in (450, 2400, 1750):
            with self.subTest(queue_id=queue_id):
                self.assertEqual(self._order(self._lines(self._match(queue_id, roles=False))), self.SHUFFLED)

    def _saved_lines(self, state, *, players=None, key="1", queue_id=440):
        """Summary lines for ``/match``-style players with no rank supplied."""
        match = self._match(queue_id)
        match["metadata"] = {"matchId": "NA1_5"}
        accounts = {"1": Account("1", "TOP", "NA1", "TOP#NA1")} if key == "1" else {}
        with patch_all("load_accounts", ("announce_formatting", "announce"), return_value=accounts), \
                patch("bot_app.announce_formatting.load_tracker_state", return_value={key: state}):
            players = players or [TrackedPlayer("TOP", "TOP#NA1", "NA1")]
            announcement = format_match(match, players)
        return announcement, announcement.text.splitlines()[1]

    def _state(self, *entries, rank=RankSnapshot("PLATINUM", "III", 72, wins=56, losses=44)):
        return PlayerState(ranks={440: rank}, history={440: list(entries)})

    def test_missing_standings_come_from_the_saved_match(self) -> None:
        """/match supplies no rank, so the line uses what was recorded for that game."""
        entry = {"m": "NA1_5", "s": "NA1_5", "v": 1772, "d": 25}
        for key in ("1", "teammate:TOP"):
            with self.subTest(key=key):
                announcement, line = self._saved_lines(self._state(entry), key=key)
                self.assertRegex(line, r"Plat III \(72 LP\) · 56% \| \+25 LP$")
                self.assertEqual(announcement.lp_changes, {"TOP": "+25 LP"})

    def test_older_matches_show_their_own_rank_without_a_win_rate(self) -> None:
        old = {"m": "NA1_5", "s": "NA1_5", "v": 1747, "d": -15}
        _, line = self._saved_lines(self._state(old, {"m": "NA1_6", "s": "NA1_6", "v": 1772, "d": 25}))
        self.assertRegex(line, r"Plat III \(47 LP\) \| -15 LP$")

    def test_older_matches_show_their_own_saved_win_rate(self) -> None:
        old = {"m": "NA1_5", "s": "NA1_5", "v": 1747, "d": -15, "wins": 11, "games": 20}
        new = {"m": "NA1_6", "s": "NA1_6", "v": 1772, "d": 25, "wins": 56, "games": 100}
        for key in ("1", "teammate:TOP"):
            _, line = self._saved_lines(self._state(old, new), key=key)
            self.assertRegex(line, r"Plat III \(47 LP\) · 55% \| -15 LP$")
        for wins, games in ((0, 0), (5, 3), (None, 20), ("11", "20"), (-1, 4)):
            with self.subTest(wins=wins, games=games):
                _, line = self._saved_lines(self._state({**old, "wins": wins, "games": games}, new))
                self.assertRegex(line, r"Plat III \(47 LP\) \| -15 LP$")

    def test_nothing_is_invented_without_saved_evidence(self) -> None:
        other = {"m": "NA1_6", "s": "NA1_6", "v": 1772, "d": 25}
        batch = {"m": None, "s": "NA1_5", "v": 1772, "d": None}
        apex = {"m": "NA1_5", "s": "NA1_5", "v": 9000, "d": 20}
        self.assertNotIn(" | ", self._saved_lines(self._state(other))[1])
        self.assertRegex(self._saved_lines(self._state(batch))[1], r"\| [^|]*Plat III \(72 LP\) · 56%$")
        self.assertRegex(self._saved_lines(self._state(apex, other))[1], r"\) \| \+20 LP$")
        self.assertNotIn(" | ", self._saved_lines(self._state(other), queue_id=400)[1])

    def test_supplied_standings_are_never_replaced(self) -> None:
        entry = {"m": "NA1_5", "s": "NA1_5", "v": 1772, "d": 25}
        given = TrackedPlayer("TOP", "TOP#NA1", "NA1", rank=RankSnapshot("GOLD", "II", 37))
        missing = TrackedPlayer("JUNGLE", "JUNGLE#NA1", "NA1")
        _, line = self._saved_lines(self._state(entry), players=[given, missing])
        self.assertRegex(line, r"Gold II \(37 LP\)$")

    def _fitted(self, players, **changes):
        """Summary lines, without link targets, for ``(riot_id, rank, lp_change)`` rows."""
        match = self._match()
        for participant in match["info"]["participants"]:
            participant["pentaKills"] = 0
            participant.update(changes)
        tracked = [
            TrackedPlayer(role, riot_id, "NA1", rank=rank, lp_change=lp)
            for role, (riot_id, rank, lp) in zip(self.ROLES, players)
        ]
        markers = {"TOP": " 🎉", "MIDDLE": " 🎉"}
        with patch("bot_app.announce_formatting._rank_change_markers", return_value=markers), \
                patch("bot_app.announce_formatting.emoji_lookup.champion_emoji", return_value="<:champ:1>"), \
                patch("bot_app.render_text.emoji_lookup.rank_emoji", return_value="<:rank:2>"):
            text = format_match(match, tracked).text
        lines = text.splitlines()[1:]
        shown = [re.sub(r"\]\([^)]*\)", "", line).replace("<:champ:1> [", "").replace("<:rank:2> ", "") for line in lines]
        return shown, lines

    GAME = (
        ("SeaSaltCaramel#janna", RankSnapshot("DIAMOND", "IV", 22, 53, 47), "+24 LP"),
        ("electriql#emsee", RankSnapshot("PLATINUM", "III", 72, 56, 44), "+25 LP"),
        ("jisiyi2005#NA1", RankSnapshot("EMERALD", "III", 13, 51, 49), "+23 LP"),
        ("PollosHermanos28#Rose1", RankSnapshot("SILVER", "IV", 61, 54, 46), "+30 LP"),
        ("kiwizzz#green", RankSnapshot("SILVER", "III", 99, 48, 52), "+23 LP"),
    )

    def test_tags_are_dropped_but_links_keep_the_full_riot_id(self) -> None:
        shown, lines = self._fitted(self.GAME)
        self.assertEqual(shown, [
            "SeaSaltCaramel 🎉 | Diamond IV (22 LP) · 53% | +24 LP",
            "electriql | Plat III (72 LP) · 56% | +25 LP",
            "jisiyi2005 🎉 | Em III (13 LP) · 51% | +23 LP",
            "PollosHermanos28 | Silver IV (61 LP) · 54% | +30 LP",
            "kiwizzz | Silver III (99 LP) · 48% | +23 LP",
        ])
        for (riot_id, _, _), line in zip(self.GAME, lines):
            self.assertIn(riot_id.replace("#", "-"), line)

    def test_short_lines_and_shared_names_never_show_tags(self) -> None:
        twins = (("kiwizzz#one", *self.GAME[1][1:]), ("kiwizzz#two", *self.GAME[2][1:]))
        shown, lines = self._fitted(twins)
        self.assertEqual([line.split(" ")[0] for line in shown], ["kiwizzz", "kiwizzz"])
        self.assertIn("kiwizzz-one", lines[0])
        self.assertIn("kiwizzz-two", lines[1])

    def test_widest_line_shortens_only_the_name(self) -> None:
        name = "北區粉嶺米津玄師北區粉嶺米津玄師"
        widest = (f"{name}#TW2", RankSnapshot("DIAMOND", "IV", 100, 9, 0), "+100 LP")
        shown, lines = self._fitted((widest, self.GAME[1]), pentaKills=1)
        self.assertEqual(shown[0], "北區粉嶺… 🖐️ 🎉 | Diamond IV (100 LP) · 100% | +100 LP")
        self.assertTrue(shown[1].startswith("electriql 🖐️ | Plat III (72 LP)"))
        self.assertIn(quote(name), lines[0])

    def test_long_master_plus_line_keeps_its_four_digit_lp(self) -> None:
        apex = ("PollosHermanos28#Rose1", RankSnapshot("CHALLENGER", "", 1234, 60, 40), "+24 LP")
        shown, _ = self._fitted((apex,))
        self.assertEqual(shown[0], "PollosHermano… 🎉 | Challenger (1234 LP) · 60% | +24 LP")

    async def test_team_columns_share_the_order_and_keep_kda(self) -> None:
        announcement = format_match(self._match(), [TrackedPlayer("TOP", "TOP#NA1", "NA1")])
        lookup = lambda puuid, *_: Mock(riot_id=f"{puuid}#NA1", rank=None)
        with patch("bot_app.render._lookup_player", side_effect=lookup):
            embed, _ = await build_announcement_embed(
                announcement, existing_chart_url="https://example.com/chart.png")
        rows = embed.fields[0].value.splitlines()[:5]
        for role, row in zip(self.ROLES, rows):
            self.assertIn(role, row)
            self.assertIn("(5/2/6)", row)


class LiveDisplaySelectTests(unittest.IsolatedAsyncioTestCase):
    """The live lobby uses one Display dropdown for its name-column modes."""

    async def test_ranks_option_replaces_names_and_keeps_rank_queue(self) -> None:
        """Verify that the live Ranks option uses the shared rank-column renderer."""
        announcement = LiveGameAnnouncement(
            "text",
            {"gameQueueConfigId": 420, "participants": []},
            set(),
        )
        select = _LiveDisplaySelect(
            announcement,
            active_mode="players",
            is_flex_lobby=False,
        )
        interaction = _select_with_value(select, "ranks")
        with patch_all("build_live_game_embed", ("announce_views", "announce"), AsyncMock(return_value=discord.Embed())) as build:
            await select.callback(interaction)

        build.assert_awaited_once_with(
            announcement,
            rank_queue_id=None,
            show_rank_names=True,
            show_mastery=False,
        )
        view = interaction.edit_original_response.call_args.kwargs["view"]
        self.assertIsInstance(view.children[0], _LiveDisplaySelect)

    async def test_clash_has_flex_options_live_and_after_unavailable_result(self):
        """Both Clash queues offer working Flex/Solo ranks after game end too."""
        for queue in (700, 720):
            live = LiveGameAnnouncement("text", {"gameQueueConfigId": queue}, set())
            self.assertEqual(
                {o.value for o in LiveGameAnnouncementView(live).children[0].options},
                {"players", "flex_rank", "solo_rank", "mastery"})
            finished = MatchAnnouncement("finished", None, {"info": {"queueId": queue}},
                                         set(), result_unavailable=True)
            select = MatchAnnouncementView(finished).children[0]
            self.assertEqual({o.value for o in select.options},
                             {"players", "flex_rank", "solo_rank", "mastery"})
            for value, rank in (("flex_rank", 440), ("solo_rank", 420)):
                interaction = _select_with_value(select, value)
                with patch_all("build_announcement_embed", ("announce_views", "announce"),
                           AsyncMock(return_value=(discord.Embed(), None))) as build:
                    await select.callback(interaction)
                build.assert_awaited_once_with(finished, rank_queue_id=rank,
                                              show_rank_names=True, show_mastery=False)
                interaction.response.defer.assert_awaited_once()

    async def test_flex_lobby_offers_flex_and_solo_rank_options(self) -> None:
        """Verify that a Flex lobby's dropdown offers Flex Rank and Solo Rank instead of Ranks."""
        announcement = LiveGameAnnouncement(
            "text",
            {"gameQueueConfigId": FLEX_QUEUE_ID, "participants": []},
            set(),
        )
        select = _LiveDisplaySelect(
            announcement,
            active_mode="players",
            is_flex_lobby=True,
        )
        values = {option.value for option in select.options}
        self.assertEqual(values, {"players", "flex_rank", "solo_rank", "mastery"})

    async def test_flex_rank_option_uses_flex_queue_id(self) -> None:
        """Verify that picking Flex Rank on a Flex lobby requests the Flex queue's standings."""
        announcement = LiveGameAnnouncement(
            "text",
            {"gameQueueConfigId": FLEX_QUEUE_ID, "participants": []},
            set(),
        )
        select = _LiveDisplaySelect(
            announcement,
            active_mode="players",
            is_flex_lobby=True,
        )
        interaction = _select_with_value(select, "solo_rank")
        with patch_all("build_live_game_embed", ("announce_views", "announce"), AsyncMock(return_value=discord.Embed())) as build:
            await select.callback(interaction)

        build.assert_awaited_once_with(
            announcement,
            rank_queue_id=SOLO_QUEUE_ID,
            show_rank_names=True,
            show_mastery=False,
        )

    async def test_live_rank_mode_uses_name_column_without_bottom_rank_rows(self) -> None:
        """Verify that live ranks replace names and are not rendered below the teams."""
        announcement = LiveGameAnnouncement(
            "text",
            {"gameQueueConfigId": 420, "participants": []},
            set(),
        )
        columns = Mock()
        with (
            patch("bot_app.announce_embeds.build_lobby_columns", return_value=columns),
            patch("bot_app.announce_embeds.add_team_columns") as add_columns,
        ):
            await build_live_game_embed(announcement, show_rank_names=True)

        self.assertFalse(add_columns.call_args.kwargs["include_rank_rows"])


class GoldEmbedTests(unittest.TestCase):
    def test_shows_blue_red_and_per_row_gold_difference(self) -> None:
        """Verify that shows blue red and per row gold difference."""
        embed = gold_embed(
            {
                "info": {
                    "participants": [
                        {"participantId": 1, "teamId": 100, "goldEarned": 22_459},
                        {"participantId": 2, "teamId": 100, "goldEarned": 16_830},
                        {"participantId": 6, "teamId": 200, "goldEarned": 13_202},
                        {"participantId": 7, "teamId": 200, "goldEarned": 17_832},
                    ]
                }
            }
        )

        self.assertEqual(
            [field.name for field in embed.fields], ["Blue", "Red", "Diff"]
        )
        self.assertEqual(embed.fields[0].value, "22,459 gold\n16,830 gold")
        self.assertEqual(embed.fields[1].value, "13,202 gold\n17,832 gold")
        self.assertEqual(embed.fields[2].value, "+9,257 gold\n-1,002 gold")


class RelativeTimestampTests(unittest.TestCase):
    def setUp(self) -> None:
        """Keep formatting tests independent of live Data Dragon metadata."""
        catalog = patch("bot_app.announce_formatting.ddragon.catalog", return_value=None)
        catalog.start()
        self.addCleanup(catalog.stop)

    def test_unavailable_mayhem_and_clash_results_post_finished_notices(self) -> None:
        """A permanent 403 produces no invented result or statistics."""
        match = {
            "metadata": {"matchId": "NA1_123"},
            "liveGameSnapshot": {
                "text": (
                    "**ARAM: Mayhem — Live Game** (12:34)\n"
                    "Player#NA1 — Ashe"
                ),
                "game": {
                    "platformId": "NA1",
                    "gameId": 123,
                    "gameQueueConfigId": 2400,
                    "participants": [{"puuid": "p1", "championId": 22}],
                },
            },
            "info": {
                "gameEndTimestamp": 1_700_000_000_000,
                "estimatedGameDuration": 754,
                "queueId": 2400,
                "resultUnavailable": True,
                "participants": [{"puuid": "p1"}],
            },
        }

        for queue_id, name in ((2400, "ARAM: Mayhem"), (700, "Clash"), (720, "ARAM Clash")):
            with self.subTest(queue_id=queue_id):
                match["info"]["queueId"] = queue_id
                match["liveGameSnapshot"]["game"]["gameQueueConfigId"] = queue_id
                match["liveGameSnapshot"]["text"] = (
                    f"**{name} — Live Game** (12:34)\nPlayer#NA1 — Ashe"
                )
                announcement = format_match(match, [TrackedPlayer("p1", "Player#NA1")])

                self.assertIsNotNone(announcement)
                self.assertTrue(announcement.result_unavailable)
                self.assertIn(f"{name} — Game Finished", announcement.text)
                self.assertIn("(~12min) • <t:1700000000:R>", announcement.text)
                self.assertNotIn("12:34", announcement.text)
                self.assertIn("Player#NA1 — Ashe", announcement.text)
                self.assertNotIn("started", announcement.text)
                self.assertNotIn("Victory", announcement.text)
                self.assertNotIn("Defeat", announcement.text)
                self.assertIn("Detailed results are unavailable from Riot", announcement.text)

    def test_unavailable_result_without_live_text_has_relative_end_timestamp(self) -> None:
        """The fallback player summary retains the saved completion timestamp."""
        match = {"info": {
            "gameEndTimestamp": 1_700_000_000_000,
            "queueId": 2400, "resultUnavailable": True,
            "participants": [{"puuid": "p1"}],
        }}
        announcement = format_match(match, [TrackedPlayer("p1", "Player#NA1")])
        self.assertIn("Game Finished** • <t:1700000000:R>", announcement.text)
        self.assertIn("Player#NA1", announcement.text)

    def test_unavailable_result_embed_reuses_live_player_champion_columns(self) -> None:
        """The finished notice reuses stored live rows without post-game controls."""
        game = {
            "platformId": "NA1",
            "gameId": 123,
            "gameQueueConfigId": 2400,
            "participants": [{"puuid": "p1", "championId": 22}],
        }
        announcement = MatchAnnouncement(
            "**ARAM: Mayhem — Game Finished**\nPlayer#NA1 — Ashe",
            None,
            {
                "info": {"resultUnavailable": True},
                "liveGameSnapshot": {"game": game},
            },
            {"p1"},
            result_unavailable=True,
        )

        async def render():
            embed, chart = await build_announcement_embed(announcement)
            return embed, chart, MatchAnnouncementView(announcement)

        for queue_id in (2400, 700, 720):
            game["gameQueueConfigId"] = queue_id
            columns = Mock()
            with (
                self.subTest(queue_id=queue_id),
                patch("bot_app.announce_embeds.build_lobby_columns", return_value=columns) as build,
                patch("bot_app.announce_embeds.add_team_columns") as add_columns,
            ):
                embed, chart, view = asyncio.run(render())

                self.assertEqual(embed.description, announcement.text)
                self.assertEqual(embed.color, discord.Color.purple())
                self.assertIsNone(chart)
                self.assertEqual(view.children, [])
                build.assert_called_once_with(game, "NA1", highlight_puuids={"p1"}, queue_id=None, show_rank_names=False, show_mastery=False)
                add_columns.assert_called_once_with(
                    embed, columns, include_rank_rows=False
                )

    def test_scoreline_uses_blue_red_order_for_either_tracked_side(self) -> None:
        """Header scores follow team columns even when the tracked player is red."""
        match = {"info": {
            "gameDuration": 1642, "queueId": 420, "gameEndTimestamp": 1700000000000,
            "participants": [
                {"puuid": "red", "teamId": 200, "win": False, "kills": 16},
                {"puuid": "blue", "teamId": 100, "win": True, "kills": 32},
            ],
        }}
        for puuids in (("red",), ("blue",), ("red", "blue")):
            with self.subTest(puuids=puuids):
                announcement = format_match(
                    match, [TrackedPlayer(puuid, puuid) for puuid in puuids]
                )
                self.assertIsNotNone(announcement)
                self.assertIn(" • 32-16", announcement.text.split("\n")[0])

    def test_arena_header_has_no_blue_red_score(self) -> None:
        """Arena sides add several teams together, so their kill split is left out."""
        for queue_id in (1700, 1710, 1740, 1750):
            match = {"info": {
                "gameDuration": 1339, "queueId": queue_id, "gameEndTimestamp": 1700000000000,
                "participants": [
                    {"puuid": "p1", "teamId": 200, "win": False, "kills": 30},
                    {"puuid": "p2", "teamId": 100, "win": True, "kills": 79},
                ],
            }}
            with self.subTest(queue_id=queue_id):
                header = format_match(match, [TrackedPlayer("p1", "p1")]).text.split("\n")[0]
                self.assertTrue(header.endswith("(22:19) • <t:1700000000:R>"), header)

    def test_unknown_queue_is_not_filtered_even_with_legacy_ranked_flag(self) -> None:
        """Completed announcements never apply a queue allowlist."""
        match = {
            "info": {
                "gameEndTimestamp": 1_700_000_000_000,
                "gameDuration": 900,
                "queueId": 9999,
                "participants": [
                    {
                        "puuid": "p1",
                        "win": True,
                        "championName": "Ahri",
                        "championId": 103,
                        "kills": 1,
                        "deaths": 0,
                        "assists": 2,
                        "teamId": 100,
                    }
                ],
            }
        }
        with patch("bot_app.announce_formatting.ddragon.catalog", return_value=None):
            announcement = format_match(
                match,
                [TrackedPlayer("p1", "Player#NA1")],
                require_ranked_queue=True,
            )

        self.assertIsNotNone(announcement)
        self.assertIn("Queue 9999", announcement.text)
        self.assertNotIn("1/0/2", announcement.text)

    """The how-long-ago timers on match and live-game announcements."""

    def test_format_match_includes_a_relative_end_timestamp(self) -> None:
        """Verify that the header carries a Discord relative-timestamp for gameEndTimestamp."""
        match = {
            "info": {
                "gameEndTimestamp": 1_700_000_000_000,
                "gameDuration": 1500,
                "queueId": 420,
                "participants": [{"puuid": "p1", "teamId": 100, "win": True}],
            }
        }
        players = [TrackedPlayer(puuid="p1", riot_id="Name#TAG")]
        announcement = format_match(match, players, require_ranked_queue=False)
        self.assertIsNotNone(announcement)
        self.assertIn("<t:1700000000:R>", announcement.text)


    def test_live_solo_rank_is_shown_for_each_featured_player(self) -> None:
        players = [
            TrackedPlayer("p1", "Player#EUW", "EUW1"),
            TrackedPlayer("mate", "Mate#EUW", "EUW1", rank=RankSnapshot()),
            TrackedPlayer("unknown", "Unknown#EUW", "EUW1"),
        ]
        game = {
            "gameQueueConfigId": SOLO_QUEUE_ID,
            "participants": [{"puuid": p.puuid, "championId": 1} for p in players],
        }
        with patch("bot_app.announce_formatting.fetch_rank", side_effect=[RankSnapshot("GOLD", "II", 64), None]) as fetch:
            live = format_live_game(game, players)
            self.assertEqual([args.args for args in fetch.call_args_list], [
                ("p1", "EUW1", SOLO_QUEUE_ID), ("unknown", "EUW1", SOLO_QUEUE_ID),
            ])
        _, ranked, unranked, unavailable = live.text.splitlines()
        self.assertIn("Gold II (64 LP)", ranked)
        self.assertTrue(unranked.endswith(" | Unranked"))
        self.assertNotIn(" | ", unavailable)

        game["gameQueueConfigId"] = FLEX_QUEUE_ID
        with patch("bot_app.announce_formatting.fetch_rank") as fetch:
            self.assertNotIn(" | ", format_live_game(game, players).text)
            fetch.assert_not_called()

    def test_format_live_game_includes_a_relative_start_timestamp(self) -> None:
        """Keep relative starts while omitting elapsed timers for Mayhem/Clash."""
        game = {
            "gameStartTime": 1_700_000_000_000,
            "gameLength": 300,
            "gameQueueConfigId": 420,
            "participants": [{"puuid": "p1", "championId": 1}],
        }
        players = [TrackedPlayer(puuid="p1", riot_id="Name#TAG")]
        announcement = format_live_game(game, players)
        self.assertIsNotNone(announcement)
        self.assertIn("<t:1700000000:R>", announcement.text)

        for queue_id, length, expected in (
            (2400, 0, "**ARAM: Mayhem — Live Game**"),
            (2400, 300, "**ARAM: Mayhem — Live Game**"),
            (700, 0, "**Clash — Live Game**"),
            (700, 300, "**Clash — Live Game**"),
            (720, 0, "**ARAM Clash — Live Game**"),
            (720, 300, "**ARAM Clash — Live Game**"),
            (450, 300, "**ARAM — Live Game** (5:00)"),
            (420, 300, "**Ranked Solo/Duo — Live Game** (5:00)"),
            (420, 0, "**Ranked Solo/Duo — Live Game**"),
            (1750, -21, "**Arena (3v3) — Live Game**"),
            (1750, None, "**Arena (3v3) — Live Game**"),
            (1750, 21, "**Arena (3v3) — Live Game** (0:21)"),
        ):
            with self.subTest(queue_id=queue_id, length=length):
                game.update(gameQueueConfigId=queue_id, gameLength=length)
                live = format_live_game(game, [TrackedPlayer("p1", "Name#TAG")])
                self.assertEqual(
                    live.text.splitlines()[0],
                    expected + " • started <t:1700000000:R>",
                )
    def test_league_match_line_shows_teammate_lp_change(self) -> None:
        """League LP deltas are visible and retained in persistent view state."""
        match = {
            "info": {
                "gameEndTimestamp": 1_700_000_000_000,
                "gameDuration": 1800,
                "queueId": SOLO_QUEUE_ID,
                "participants": [
                    {
                        "puuid": "mate",
                        "win": True,
                        "championName": "Ahri",
                        "championId": 103,
                        "kills": 5,
                        "deaths": 2,
                        "assists": 7,
                        "teamId": 100,
                    }
                ],
            }
        }
        with patch("bot_app.announce_formatting.ddragon.catalog", return_value=None):
            announcement = format_match(
                match,
                [TrackedPlayer("mate", "Mate#NA1", lp_change="+18 LP")],
                require_ranked_queue=False,
            )

        self.assertIn("+18 LP", announcement.text)
        self.assertEqual(announcement.lp_changes, {"mate": "+18 LP"})

    def test_tft_match_formats_placement_and_uses_tft_embed(self) -> None:
        match = {
            "info": {
                "game_datetime": 1_700_000_000_000,
                "game_length": 1800.0,
                "queue_id": 1100,
                "tft_game_type": "standard",
                "participants": [
                    {
                        "puuid": "p1",
                        "placement": 2,
                        "level": 9,
                        "players_eliminated": 3,
                        "total_damage_to_players": 88,
                        "riotIdGameName": "Name",
                        "riotIdTagline": "TAG",
                        "traits": [],
                    }
                ],
            }
        }
        announcement = format_match(
            match,
            [TrackedPlayer("p1", "Name#TAG")],
            require_ranked_queue=False,
            game_type="tft",
        )
        self.assertEqual(announcement.game_type, "tft")
        self.assertIn("#2", announcement.text)
        embed, chart = self._run(build_announcement_embed(announcement))
        self.assertIsNone(chart)
        self.assertEqual([field.name for field in embed.fields][:3], ["Place", "Player", "Level"])

    def test_tft_live_game_has_no_league_display_controls(self) -> None:
        game = {
            "gameStartTime": 1_700_000_000_000,
            "gameLength": 300,
            "gameQueueConfigId": 1100,
            "participants": [{"puuid": "p1", "gameName": "Name"}],
        }
        announcement = format_live_game(
            game, [TrackedPlayer("p1", "Name#TAG")], game_type="tft"
        )
        self.assertEqual(announcement.game_type, "tft")
        self.assertIn("— Live Game** (5:00) • started", announcement.text)
        loading = format_live_game(
            {**game, "gameLength": -21}, [TrackedPlayer("p1", "Name#TAG")], game_type="tft"
        )
        self.assertIn("— Live Game** • started <t:1700000000:R>", loading.text)
        async def children():
            return LiveGameAnnouncementView(announcement).children

        self.assertEqual(self._run(children()), [])

    def test_tft_match_fields_use_real_matchv1_shape(self) -> None:
        """Match-V1 carries no Riot ID fields and a PLATFORM_gameid match id."""
        match = {
            "metadata": {"match_id": "KR_5461417768"},
            "info": {
                "gameDatetime": 1_700_000_000_000,
                "gameLength": 1800.0,
                "queueId": 1100,
                "participants": [
                    {
                        "puuid": "tracked",
                        "placement": 1,
                        "level": 10,
                        "players_eliminated": 5,
                        "total_damage_to_players": 142,
                        "traits": [
                            {"name": "TFT13_Emissary", "num_units": 3, "style": 2},
                            {"name": "TFT13_Sorcerer", "num_units": 2, "style": 0},
                        ],
                    },
                    {
                        "puuid": "other",
                        "placement": 8,
                        "level": 7,
                        "players_eliminated": 0,
                        "total_damage_to_players": 11,
                        "traits": [],
                    },
                ],
            },
        }
        announcement = format_match(
            match,
            [TrackedPlayer("tracked", "Reg#KR1")],
            require_ranked_queue=False,
            game_type="tft",
        )
        self.assertIn("#1", announcement.text)
        with patch_all(
            "load_tft_accounts", ("announce_tft", "announce"),
            return_value={
                "1": Account("1", "tracked", "KR", "Reg#KR1"),
                "2": Account("2", "other", "KR", "Rival#KR1"),
            },
        ), patch_all("get_client", ("announce_tft", "announce_embeds")) as get_client:
            embed, chart = self._run(
                build_announcement_embed(announcement, tft_display_mode="traits")
            )
        self.assertIsNone(chart)
        get_client.assert_not_called()
        by_name = {field.name: field.value for field in embed.fields}
        # Traits mode replaces the Player column rather than trailing after Level.
        self.assertNotIn("Player", by_name)
        self.assertEqual(
            [field.name for field in embed.fields], ["Place", "Top Traits", "Level"]
        )
        self.assertEqual(by_name["Place"].splitlines(), ["**#1**", "#8"])
        self.assertEqual(by_name["Level"].splitlines(), ["**10**", "7"])
        self.assertNotIn("Eliminations", by_name)
        self.assertNotIn("Player Damage", by_name)
        self.assertIn("Emissary 3", by_name["Top Traits"].splitlines()[0])

        with patch_all(
            "load_tft_accounts", ("announce_tft", "announce"),
            return_value={
                "1": Account("1", "tracked", "KR", "Reg#KR1"),
                "2": Account("2", "other", "KR", "Rival#KR1"),
            },
        ), patch_all("get_client", ("announce_tft", "announce_embeds")):
            players_embed, _ = self._run(build_announcement_embed(announcement))
        players_by_name = {f.name: f.value for f in players_embed.fields}
        self.assertEqual(
            [f.name for f in players_embed.fields], ["Place", "Player", "Level"]
        )
        # The tracked player's whole Place/Player/Level triple is bolded.
        self.assertEqual(
            players_by_name["Player"].splitlines(), ["**Reg#KR1**", "Rival#KR1"]
        )

    def test_tft_match_ended_timestamp_is_game_datetime_not_future(self) -> None:
        """Match-V1 game_datetime is already the end time; nothing is added to it."""
        match = {
            "info": {
                "game_datetime": 1_700_000_000_000,
                "game_length": 1800.0,
                "queue_id": 1100,
                "participants": [{"puuid": "p1", "placement": 3, "level": 8}],
            }
        }
        announcement = format_match(
            match,
            [TrackedPlayer("p1", "Name#TAG")],
            require_ranked_queue=False,
            game_type="tft",
        )
        self.assertIn("<t:1700000000:R>", announcement.text)
        self.assertNotIn("<t:1700001800:R>", announcement.text)

    def test_tft_match_line_shows_tracked_player_lp_change(self) -> None:
        """Current rank, total LP, and LP delta appear on the announcement line."""
        match = {
            "info": {
                "game_datetime": 1_700_000_000_000,
                "game_length": 1800.0,
                "queue_id": 1100,
                "participants": [
                    {
                        "puuid": "p1",
                        "placement": 2,
                        "level": 9,
                        "riotIdGameName": "Name",
                        "riotIdTagline": "TAG",
                    }
                ],
            }
        }
        announcement = format_match(
            match,
            [TrackedPlayer("p1", "Name#TAG", lp_change="+24 LP",
                           rank=RankSnapshot(tier="GOLD", division="II", lp=64))],
            require_ranked_queue=False,
            game_type="tft",
        )
        self.assertIn("Gold II (64 LP) | +24 LP", announcement.text)
        self.assertEqual(announcement.lp_changes, {"p1": "+24 LP"})
        with patch_all("load_tft_accounts", ("announce_tft", "announce"), return_value={}), patch_all(
            "get_client", ("announce_tft", "announce_embeds")
        ):
            embed, _ = self._run(build_announcement_embed(announcement))
        by_name = {field.name: field.value for field in embed.fields}
        self.assertNotIn("LP", by_name)

    def test_tft_live_embed_lists_every_player_with_a_rank_column(self) -> None:
        """The live TFT lobby embed shows all eight members and their ranks."""
        game = {
            "platformId": "NA1",
            "gameQueueConfigId": 1100,
            "participants": [
                {"puuid": "p1", "riotId": "Tracked#NA1"},
                {"puuid": "p2", "riotId": "Rival#NA1"},
                {"puuid": "p3", "riotId": "Nobody#NA1"},
            ],
        }
        announcement = LiveGameAnnouncement("live", game, {"p1"}, "tft")
        ranks = {
            "p1": RankSnapshot("GOLD", "II", 40),
            "p2": RankSnapshot(),
            "p3": None,
        }
        with patch(
            "bot_app.announce_tft.fetch_tft_rank", side_effect=lambda puuid, server: ranks[puuid]
        ), patch_all("load_tft_accounts", ("announce_tft", "announce"), return_value={}):
            embed = self._run(build_live_game_embed(announcement))
        by_name = {field.name: field.value for field in embed.fields}
        self.assertEqual(len(by_name["Player"].splitlines()), 3)
        self.assertEqual(by_name["Player"].splitlines()[0], "**Tracked#NA1**")
        rank_lines = by_name["Rank"].splitlines()
        self.assertIn("Gold", rank_lines[0])
        self.assertEqual(rank_lines[1], "Unranked")
        self.assertEqual(rank_lines[2], "—")

    def test_tft_match_has_a_traits_ranks_display_dropdown(self) -> None:
        """The completed TFT view carries a Display dropdown like League's."""
        from bot_app.announce import MatchAnnouncementView, _TftMatchDisplaySelect

        match = {
            "info": {
                "game_datetime": 1_700_000_000_000,
                "game_length": 1800.0,
                "queue_id": 1100,
                "participants": [
                    {"puuid": "p1", "placement": 1, "level": 9, "traits": []},
                    {"puuid": "p2", "placement": 8, "level": 7, "traits": []},
                ],
            }
        }
        announcement = format_match(
            match,
            [TrackedPlayer("p1", "Reg#NA1")],
            require_ranked_queue=False,
            game_type="tft",
        )
        async def _make_view():
            return MatchAnnouncementView(announcement)

        view = self._run(_make_view())
        selects = [c for c in view.children if isinstance(c, _TftMatchDisplaySelect)]
        self.assertEqual(len(selects), 1)
        self.assertEqual(
            [option.value for option in selects[0].options],
            ["players", "ranks", "traits"],
        )
        ranks = {"p1": RankSnapshot("GOLD", "II", 40), "p2": None}
        client = Mock()
        client.tft_riot_id.side_effect = lambda puuid, _server: {
            "p1": "Reg#NA1",
            "p2": "Rival#NA1",
        }[puuid]
        with patch(
            "bot_app.announce_tft.fetch_tft_rank",
            side_effect=lambda puuid, server: ranks[puuid],
        ), patch_all("load_tft_accounts", ("announce_tft", "announce"), return_value={}), patch_all(
            "get_client", ("announce_tft", "announce_embeds"), return_value=client
        ):
            embed, _ = self._run(
                build_announcement_embed(announcement, tft_display_mode="ranks")
            )
        by_name = {field.name: field.value for field in embed.fields}
        self.assertNotIn("Top Traits", by_name)
        self.assertIn("Gold", by_name["Rank"].splitlines()[0])
        self.assertEqual(by_name["Rank"].splitlines()[1], "—")

    @staticmethod
    def _run(awaitable):
        import asyncio
        return asyncio.run(awaitable)


class ActiveChartFieldTests(unittest.IsolatedAsyncioTestCase):
    """Toggling ranks/name-column must not reset a non-default chart."""

    async def test_build_announcement_embed_renders_the_requested_field(self) -> None:
        """Verify that build_announcement_embed defers to active_field, not the damage chart."""
        announcement = MatchAnnouncement("text", "Victory", {"info": {"participants": []}}, set())
        with (
            patch("bot_app.announce_embeds.build_match_columns", return_value=Mock()),
            patch("bot_app.announce_embeds.add_team_columns"),
            patch("bot_app.announce_embeds.build_damage_chart") as damage_chart,
        ):
            damage_chart.return_value = discord.File.__new__(discord.File)
            damage_chart.return_value.filename = "goldEarned.png"
            await build_announcement_embed(announcement, active_field="goldEarned")
        self.assertEqual(damage_chart.call_args.kwargs["metric_field"], "goldEarned")

    async def test_rendered_chart_bytes_are_reused_with_fresh_discord_files(self) -> None:
        """Repeated views avoid rerendering while receiving independent file handles."""
        match = {"metadata": {"matchId": "NA1_CACHE_TEST"}, "info": {}}
        _CHART_CACHE.clear()
        with patch(
            "bot_app.announce_embeds.build_damage_chart",
            side_effect=lambda *args, **kwargs: discord.File(
                io.BytesIO(b"png"), filename=kwargs["filename"]
            ),
        ) as render:
            first = await _build_match_chart(match, "visionScore", set())
            second = await _build_match_chart(match, "visionScore", set())
        self.assertEqual(render.call_count, 1)
        self.assertIsNot(first.fp, second.fp)
        first.close()
        second.close()
        _CHART_CACHE.clear()

    async def test_rank_display_keeps_the_currently_shown_chart(self) -> None:
        announcement = MatchAnnouncement("text", "Victory", {"info": {"participants": []}}, set())
        for selection, field, queue_id in (
            ("ranks", "visionScore", None),
            ("rankings", "teamGoldDifference", SOLO_QUEUE_ID),
        ):
            with self.subTest(selection=selection):
                select = _MatchDisplaySelect(announcement, active_field=field)
                interaction = _select_with_value(select, selection)
                build = AsyncMock(return_value=(discord.Embed(), None))
                with patch_all("build_announcement_embed", ("announce_views", "announce"), build):
                    await select.callback(interaction)
                self.assertEqual(build.call_args.kwargs["active_field"], field)
                self.assertTrue(build.call_args.kwargs["show_rank_names"])
                self.assertEqual(build.call_args.kwargs["rank_queue_id"], queue_id)


def _select_with_value(select: discord.ui.Select, value: str) -> Mock:
    """Fake a Discord select interaction that chose ``value``."""
    interaction = Mock(response=Mock(defer=AsyncMock()), edit_original_response=AsyncMock(), data={})
    select._interaction = interaction
    select._selected_values = [value]
    return interaction


class RatingDisplayTests(unittest.IsolatedAsyncioTestCase):
    """The Display dropdown's Ratings option and its rating-mode Chart dropdown."""

    async def test_display_select_ratings_fetches_a_timeline_and_shows_the_rating_view(
        self,
    ) -> None:
        """Verify that picking Ratings computes and displays scores."""
        summary = "**Normal (Draft) - Victory** (24:10) • 8 minutes ago • 33-16\nPlayer One (8/3/13)"
        announcement = MatchAnnouncement(
            summary, "Victory", {"info": {"participants": []}}, set()
        )
        select = _MatchDisplaySelect(announcement)
        interaction = _select_with_value(select, "ratings")
        with (
            patch(
                "bot_app.announce_views._fetch_match_timeline", AsyncMock(return_value=None)
            ),
            patch("bot_app.announce_views.rate_match", return_value={}) as rate_match,
        ):
            await select.callback(interaction)

        rate_match.assert_called_once_with(announcement.match, None)
        interaction.response.defer.assert_awaited_once()
        kwargs = interaction.edit_original_response.call_args.kwargs
        self.assertEqual(kwargs["attachments"], [])
        self.assertIsInstance(kwargs["embed"], discord.Embed)
        self.assertTrue(kwargs["embed"].description.startswith(summary))
        self.assertIsInstance(kwargs["view"], _MatchRatingView)

    async def test_display_select_ratings_keeps_the_currently_shown_chart(self) -> None:
        """Verify that entering Ratings carries over the active chart field."""
        announcement = MatchAnnouncement(
            "text", "Victory", {"info": {"participants": []}}, set()
        )
        select = _MatchDisplaySelect(announcement, active_field="visionScore")
        interaction = _select_with_value(select, "ratings")
        with (
            patch(
                "bot_app.announce_views._fetch_match_timeline", AsyncMock(return_value=None)
            ),
            patch("bot_app.announce_views.rate_match", return_value={}),
            patch_all(
                "_build_match_chart", ("announce_embeds", "announce_views"), AsyncMock(return_value=None)
            ) as build_chart,
        ):
            await select.callback(interaction)

        self.assertEqual(build_chart.call_args.args[1], "visionScore")
        view = interaction.edit_original_response.call_args.kwargs["view"]
        self.assertTrue(
            any(isinstance(child, _RatingChartSelect) for child in view.children)
        )

    async def test_rating_chart_select_swaps_the_chart_without_recomputing_ratings(
        self,
    ) -> None:
        """Verify that changing the chart in rating mode keeps the rating columns."""
        announcement = MatchAnnouncement(
            "text", "Victory", {"info": {"participants": []}}, set()
        )
        select = _RatingChartSelect(announcement, active_field="totalDamageDealtToChampions")
        rating_embed = discord.Embed(title="Match Ratings")
        interaction = _select_with_value(select, "goldEarned")
        interaction.message = Mock(embeds=[rating_embed])
        with (
            patch_all(
                "_build_match_chart", ("announce_embeds", "announce_views"), AsyncMock(return_value=None)
            ) as build_chart,
            patch("bot_app.announce_views.rate_match") as rate_match,
        ):
            await select.callback(interaction)

        build_chart.assert_awaited_once()
        self.assertEqual(build_chart.call_args.args[1], "goldEarned")
        rate_match.assert_not_called()
        kwargs = interaction.edit_original_response.call_args.kwargs
        self.assertEqual(kwargs["embed"].title, "Match Ratings")

    async def test_display_select_players_from_ratings_mode_restores_the_match_view(
        self,
    ) -> None:
        """Verify that picking Players while in ratings mode rebuilds the standard embed."""
        announcement = MatchAnnouncement(
            "text", "Victory", {"info": {"participants": []}}, set()
        )
        select = _MatchDisplaySelect(announcement, mode="ratings")
        interaction = _select_with_value(select, "players")
        build = AsyncMock(return_value=(discord.Embed(), None))
        with patch_all("build_announcement_embed", ("announce_views", "announce"), build):
            await select.callback(interaction)

        build.assert_awaited_once()
        self.assertEqual(
            interaction.edit_original_response.call_args.kwargs["attachments"], []
        )


class ItemsDisplayTests(unittest.IsolatedAsyncioTestCase):
    """The Display dropdown's Items option keeps whichever chart is on screen."""

    async def test_items_option_keeps_the_currently_shown_chart(self) -> None:
        """Verify that entering Items renders the active chart behind the columns."""
        summary = "**Normal (Draft) - Victory** (24:10) • 8 minutes ago • 33-16\nPlayer One (8/3/13)"
        announcement = MatchAnnouncement(
            summary, "Victory", {"info": {"participants": []}}, set()
        )
        select = _MatchDisplaySelect(announcement, active_field="visionScore")
        interaction = _select_with_value(select, "inventory")
        chart_file = discord.File(io.BytesIO(b"png"), filename="visionScore.png")
        with patch_all(
            "_build_match_chart", ("announce_embeds", "announce_views"), AsyncMock(return_value=chart_file)
        ) as build_chart:
            await select.callback(interaction)

        self.assertEqual(build_chart.call_args.args[1], "visionScore")
        kwargs = interaction.edit_original_response.call_args.kwargs
        self.assertEqual(kwargs["embed"].image.url, "attachment://visionScore.png")
        self.assertEqual(kwargs["embed"].description, summary)
        self.assertIs(kwargs["file"], chart_file)
        view = interaction.edit_original_response.call_args.kwargs["view"]
        self.assertTrue(
            any(isinstance(child, _MatchDisplaySelect) for child in view.children)
        )
        self.assertTrue(
            any(isinstance(child, _InventoryChartSelect) for child in view.children)
        )

    async def test_items_option_without_a_chart_clears_the_image(self) -> None:
        """Verify that no available chart still renders the item columns cleanly."""
        announcement = MatchAnnouncement(
            "text", "Victory", {"info": {"participants": []}}, set()
        )
        select = _MatchDisplaySelect(announcement)
        interaction = _select_with_value(select, "inventory")
        with patch_all(
            "_build_match_chart", ("announce_embeds", "announce_views"), AsyncMock(return_value=None)
        ):
            await select.callback(interaction)

        kwargs = interaction.edit_original_response.call_args.kwargs
        self.assertIsNone(kwargs["embed"].image)
        self.assertEqual(kwargs["attachments"], [])

    async def test_display_modes_keep_the_match_embed_color(self) -> None:
        """Players, ranks, mastery, ratings, and items retain Mayhem/Clash purple."""
        queues = ((420, discord.Color.red()), (2400, discord.Color.purple()),
                  (700, discord.Color.purple()), (720, discord.Color.purple()))
        for (queue, expected), mode in product(
            queues, ("players", "rankings", "mastery", "ratings", "inventory")
        ):
            announcement = MatchAnnouncement(
                "text", "Defeat", {"info": {"participants": [], "queueId": queue}}, set()
            )
            select = _MatchDisplaySelect(announcement)
            interaction = _select_with_value(select, mode)
            with (
                self.subTest(queue_id=queue, mode=mode),
                patch_all("_build_match_chart", ("announce_embeds", "announce_views"), AsyncMock(return_value=None)),
                patch("bot_app.announce_embeds.build_match_columns", return_value=TeamColumns()),
                patch("bot_app.announce_views._fetch_match_timeline", AsyncMock(return_value=None)),
                patch("bot_app.announce_views.rate_match", return_value={}),
            ):
                await select.callback(interaction)
                interaction.response.defer.assert_awaited_once()
                embed = interaction.edit_original_response.call_args.kwargs["embed"]
                self.assertEqual(embed.color, expected)

    async def test_inventory_chart_select_swaps_the_chart_without_losing_items(
        self,
    ) -> None:
        """Verify that changing the chart in items mode keeps the item columns."""
        announcement = MatchAnnouncement(
            "text", "Victory", {"info": {"participants": []}}, set()
        )
        select = _InventoryChartSelect(announcement, active_field="totalDamageDealtToChampions")
        item_embed = discord.Embed(title="Items")
        interaction = _select_with_value(select, "goldEarned")
        interaction.message = Mock(embeds=[item_embed])
        with patch_all(
            "_build_match_chart", ("announce_embeds", "announce_views"), AsyncMock(return_value=None)
        ) as build_chart:
            await select.callback(interaction)

        build_chart.assert_awaited_once()
        self.assertEqual(build_chart.call_args.args[1], "goldEarned")
        kwargs = interaction.edit_original_response.call_args.kwargs
        self.assertEqual(kwargs["embed"].title, "Items")
        self.assertIsInstance(kwargs["view"], _MatchInventoryView)


class JungleProximityChartTests(unittest.IsolatedAsyncioTestCase):
    """The Chart dropdown's Jungle Proximity option, which swaps only the image."""

    _MATCH = {
        "metadata": {"matchId": "NA1_JUNGLE_TEST"},
        "info": {
            "platformId": "NA1",
            "gameDuration": 1200,
            "participants": [
                {"participantId": 1, "teamId": 100, "teamPosition": "JUNGLE"},
                {"participantId": 6, "teamId": 200, "teamPosition": "JUNGLE"},
            ],
        },
    }

    async def test_jungle_proximity_chart_swaps_only_the_image(self) -> None:
        """Picking Jungle Proximity in Chart keeps whatever Display columns are on screen."""
        select = _ChartSelect(self._MATCH, highlight_puuids=set())
        interaction = _select_with_value(select, "jungleProximity")
        existing_embed = discord.Embed(title="Match")
        existing_embed.add_field(name="Blue", value="Players...", inline=True)
        interaction.message = Mock(embeds=[existing_embed])
        chart_file = discord.File(io.BytesIO(b"png"), filename="jungleProximity.png")
        client = Mock()
        client.match_timeline.return_value = {"info": {"frames": []}}
        _CHART_CACHE.clear()
        try:
            with (
                patch_all("get_client", ("announce_tft", "announce_embeds"), return_value=client),
                patch("bot_app.announce_embeds.jungle_chart_checkpoints", return_value=[(5, {})]),
                patch(
                    "bot_app.announce_embeds.build_jungle_proximity_comparison_chart",
                    return_value=chart_file,
                ),
            ):
                await select.callback(interaction)
        finally:
            _CHART_CACHE.clear()

        kwargs = interaction.edit_original_response.call_args.kwargs
        self.assertEqual([field.name for field in kwargs["embed"].fields], ["Blue"])
        self.assertEqual(kwargs["embed"].image.url, "attachment://jungleProximity.png")
        self.assertEqual(kwargs["file"].filename, "jungleProximity.png")

    async def test_jungle_proximity_chart_without_a_timeline_keeps_the_embed_unchanged(
        self,
    ) -> None:
        """No timeline means no chart, but the existing embed and columns stay intact."""
        select = _ChartSelect(self._MATCH, highlight_puuids=set())
        interaction = _select_with_value(select, "jungleProximity")
        existing_embed = discord.Embed(title="Match")
        existing_embed.add_field(name="Blue", value="Players...", inline=True)
        interaction.message = Mock(embeds=[existing_embed])
        client = Mock()
        client.match_timeline.return_value = None
        _CHART_CACHE.clear()
        try:
            with (
                patch_all("get_client", ("announce_tft", "announce_embeds"), return_value=client),
                patch("bot_app.announce_embeds.jungle_chart_checkpoints", return_value=None),
            ):
                await select.callback(interaction)
        finally:
            _CHART_CACHE.clear()

        kwargs = interaction.edit_original_response.call_args.kwargs
        self.assertIsNone(kwargs["file"])
        self.assertIsNone(kwargs["embed"].image)
        self.assertEqual([field.name for field in kwargs["embed"].fields], ["Blue"])


class FetchMatchTimelineTests(unittest.IsolatedAsyncioTestCase):
    """The shared timeline fetch used by both Ratings and Jungle Proximity."""

    async def test_fetch_match_timeline_degrades_to_none_on_a_riot_api_error(
        self,
    ) -> None:
        """Verify that a failed timeline fetch degrades to None rather than raising."""
        match = {"metadata": {"matchId": "NA1_1"}, "info": {"platformId": "NA1"}}
        with patch_all(
            "get_client", ("announce_tft", "announce_embeds"),
            return_value=Mock(
                match_timeline=Mock(side_effect=RiotAPIError("boom"))
            ),
        ):
            result = await _fetch_match_timeline(match)
        self.assertIsNone(result)

    async def test_fetch_match_timeline_returns_none_without_a_match_id(self) -> None:
        """Verify that a match with no id is not sent to the Riot client."""
        result = await _fetch_match_timeline({"metadata": {}, "info": {}})
        self.assertIsNone(result)


class BuildRatingEmbedTests(unittest.TestCase):
    def test_unrateable_match_says_so_instead_of_showing_empty_columns(self) -> None:
        """An unrateable match shows a brief status without empty columns."""
        embed = build_rating_embed({"info": {"queueId": 420}}, {})
        self.assertIn("Ratings unavailable", embed.description)
        self.assertEqual(embed.fields, [])

    def test_limited_ratings_show_brief_status_without_explanatory_notes(self) -> None:
        """Limited ratings keep the confidence status and omit methodology notes."""
        note = "Rated from match data only — timeline unavailable."
        buckets = RatingBuckets(50.0, 50.0, 50.0, 50.0, 50.0, 50.0)
        ratings = {
            "a": PlayerRating(
                puuid="a", participant_id=1, champion="X", role="TOP", team_id=100,
                score=5.0, grade="Average", composite=0.0, buckets=buckets,
                confidence="Limited", notes=(note,),
            ),
            "b": PlayerRating(
                puuid="b", participant_id=2, champion="Y", role="TOP", team_id=200,
                score=5.0, grade="Average", composite=0.0, buckets=buckets,
                confidence="Limited", notes=(note,),
            ),
        }
        match = {
            "info": {
                "queueId": 420,
                "participants": [
                    {"puuid": "a", "teamId": 100, "championName": "X"},
                    {"puuid": "b", "teamId": 200, "championName": "Y"},
                ],
            }
        }
        with patch("bot_app.announce_formatting.ddragon.catalog", return_value=None):
            embed = build_rating_embed(match, ratings)
        self.assertFalse(any(f.name == "Notes" for f in embed.fields))
        self.assertEqual(embed.footer.text, "Limited ratings · Timeline unavailable")


class RememberMatchViewStateTests(unittest.IsolatedAsyncioTestCase):
    async def test_persists_button_state_for_a_real_message(self) -> None:
        """Verify that a message with integer id/channel gets its state saved."""
        announcement = MatchAnnouncement("text", "Victory", {"info": {}}, {"p1"})
        message = Mock(id=42)
        with patch("bot_app.announce.remember_embed_button_state") as remember:
            await remember_match_view_state(message, 7, announcement)
        remember.assert_called_once()
        args, _ = remember.call_args
        self.assertEqual(args[:3], (42, 7, "match"))

    async def test_skips_a_message_with_no_usable_id(self) -> None:
        """Verify that a placeholder/non-integer message id is not persisted."""
        announcement = MatchAnnouncement("text", "Victory", {"info": {}}, {"p1"})
        message = Mock(id="not-an-int")
        with patch("bot_app.announce.remember_embed_button_state") as remember:
            await remember_match_view_state(message, 7, announcement)
        remember.assert_not_called()


class LiveGameMessageCleanupTests(unittest.IsolatedAsyncioTestCase):
    def test_live_game_key_helpers_agree(self) -> None:
        """A lobby payload and its finished match id map to the same key."""
        from bot_app.announce import _live_game_key, live_game_key_from_match_id

        self.assertEqual(
            _live_game_key({"gameId": 123, "platformId": "EUW1"}), "EUW1:123"
        )
        self.assertEqual(live_game_key_from_match_id("EUW1_123"), "EUW1:123")
        self.assertIsNone(_live_game_key({"gameId": 1}))
        self.assertIsNone(live_game_key_from_match_id("garbage"))

    async def test_publish_persists_the_shared_live_announcement_payload(self) -> None:
        """Automatic live posts retain their source data for denied results."""
        announcement = LiveGameAnnouncement(
            "Player is in ARAM: Mayhem",
            {
                "platformId": "NA1",
                "gameId": 123,
                "gameQueueConfigId": 2400,
                "participants": [{"puuid": "p1", "championId": 22}],
            },
            {"p1"},
        )
        message = Mock(id=70)
        channel = Mock(id=7, send=AsyncMock(return_value=message))
        with (
            patch("bot_app.announce.load_guild_channels", return_value={}),
            patch_all("load_accounts", ("announce_formatting", "announce"), return_value={}),
            patch_all("load_tft_accounts", ("announce_tft", "announce"), return_value={}),
            patch(
                "bot_app.announce.resolve_announcement_channels",
                new=AsyncMock(return_value=[channel]),
            ),
            patch_all(
                "build_live_game_embed", ("announce_views", "announce"),
                new=AsyncMock(return_value=discord.Embed()),
            ),
            patch(
                "bot_app.announce.remember_live_game_view_state", new=AsyncMock()
            ),
            patch("bot_app.announce.remember_live_game_message") as remember_message,
            patch("bot_app.announce.remember_live_game_snapshot") as remember_snapshot,
        ):
            await publish_live_games(
                Mock(), [announcement], global_channel=Mock()
            )

        remember_message.assert_called_once_with("NA1:123", 7, 70)
        snapshot = remember_snapshot.call_args.args[1]
        self.assertEqual(snapshot["game"], announcement.game)
        self.assertEqual(snapshot["highlight_puuids"], ["p1"])

    async def test_delete_live_game_messages_deletes_and_swallows_errors(self) -> None:
        """Every recorded post is deleted; a missing one is ignored."""
        from bot_app.announce import delete_live_game_messages

        good = Mock()
        good.delete = AsyncMock()
        channel = Mock()
        channel.fetch_message = AsyncMock(
            side_effect=[good, discord.NotFound(Mock(), "gone")]
        )
        bot = Mock()
        bot.get_channel.return_value = channel
        with patch(
            "bot_app.announce.pop_live_game_messages",
            return_value=[(7, 70), (7, 71)],
        ) as pop, patch(
            "bot_app.announce.pop_live_game_snapshots", return_value={"NA1:1": {}}
        ) as pop_snapshot:
            await delete_live_game_messages(bot, ["NA1:1"])
        pop.assert_called_once_with(["NA1:1"])
        pop_snapshot.assert_called_once_with(["NA1:1"])
        good.delete.assert_awaited_once()

    async def test_delete_live_game_messages_no_records_is_a_noop(self) -> None:
        from bot_app.announce import delete_live_game_messages

        bot = Mock()
        with patch(
            "bot_app.announce.pop_live_game_messages", return_value=[]
        ), patch("bot_app.announce.pop_live_game_snapshots", return_value={}):
            await delete_live_game_messages(bot, ["NA1:1"])
        bot.get_channel.assert_not_called()


if __name__ == "__main__":
    unittest.main()

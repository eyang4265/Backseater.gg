"""``/winrate teammate:`` shows saved games shared by two players."""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from bot_app import duo_winrate
from bot_app.commands import history_scan_limit, winrate
from bot_app.commands.shared import Target
from bot_app.match_cache import MatchCache

PLAYERS = {None: Target("a", "NA1", "A#1"), "B#1": Target("b", "NA1", "B#1"), "A#1": Target("a", "NA1", "A#1")}


def match(number, queue=420, win=True, team=100):
    return {"metadata": {"matchId": f"NA1_{number}"}, "info": {
        "queueId": queue, "gameEndTimestamp": 1_700_000_000_000 + number, "gameDuration": 1800,
        "participants": [{"puuid": "a", "teamId": 100, "win": win, "championName": "Ahri"},
                         {"puuid": "b", "teamId": team, "win": win, "championName": "Jinx"}]}}


def columns(embed):
    """The values shown side by side."""
    return [field.value for field in embed.fields if field.inline]


class DuoWinrateTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.cache = MatchCache(Path(folder.name) / "matches.sqlite")
        self.addCleanup(self.cache.close)
        for number, options in enumerate(({}, {"win": False}, {"queue": 450}, {"queue": 440}, {"team": 200})):
            self.cache.put(f"NA1_{number}", "NA1", match(number, **options))
        self.limiter = history_scan_limit.HistoryScanLimiter()

    async def ask(self, **options):
        ctx = SimpleNamespace(author=SimpleNamespace(id=1), defer=AsyncMock(), respond=AsyncMock(), selected_options=None)

        async def lookup(_ctx, _server, name, **_kwargs):
            return PLAYERS.get(name)

        with patch.object(winrate, "log_command"), patch.object(winrate, "target_for", lookup), \
                patch("bot_app.commands.shared.target_for", lookup), \
                patch.object(duo_winrate, "get_match_cache", return_value=self.cache), \
                patch.object(winrate, "load_record") as scan, \
                patch.object(history_scan_limit, "_LIMITER", self.limiter):
            await winrate.WinrateCommands.winrate.callback(Mock(), ctx, **options)
            scan.assert_not_called()
        ctx.respond.assert_awaited_once()
        return ctx.respond.call_args

    async def test_teammate_report_shows_saved_records_by_queue(self):
        embed = (await self.ask(teammate="B#1")).kwargs["embed"]
        self.assertEqual(embed.title, "Win Rate — A#1 + B#1")
        self.assertEqual(embed.description, "All Games")
        self.assertEqual(columns(embed), ["75.0%", "3W–1L", "4"])
        self.assertEqual(embed.footer.text, "All saved games, including earlier seasons")
        aram = (await self.ask(teammate="B#1", queue="ARAM")).kwargs["embed"]
        self.assertEqual((aram.description, columns(aram)), ("ARAM", ["100.0%", "1W–0L", "1"]))
        empty = (await self.ask(teammate="B#1", queue="Arena")).kwargs["embed"]
        self.assertEqual(empty.description, "Arena\nNo games match these filters.")

    async def test_ranked_queue_leaves_out_ranked_5s(self):
        """The mode name "Ranked" also matches Ranked 5s; the queue filter must not."""
        self.cache.put("NA1_9", "NA1", match(9, queue=710))
        embed = (await self.ask(teammate="B#1", queue="Ranked")).kwargs["embed"]
        self.assertEqual((embed.description, columns(embed)[1]), ("Ranked", "2W–1L"))

    async def test_arena_counts_only_the_same_small_team(self):
        """Arena puts half the lobby under each teamId."""
        for number, teams in ((10, (3, 3)), (11, (3, 4)), (12, (None, None))):
            game = match(number, queue=1750)
            for player, team in zip(game["info"]["participants"], teams):
                player["playerSubteamId"] = team
            self.cache.put(f"NA1_{number}", "NA1", game)
        embed = (await self.ask(teammate="B#1", queue="Arena")).kwargs["embed"]
        self.assertEqual(columns(embed)[1], "1W–0L")

    async def test_champion_and_role_are_what_the_first_player_played(self):
        """The teammate's own champion and role never count."""
        game = match(20)
        game["info"]["participants"][0].update(championName="MonkeyKing", teamPosition="TOP")
        game["info"]["participants"][1].update(teamPosition="BOTTOM")
        self.cache.put("NA1_20", "NA1", game)
        catalog = SimpleNamespace(by_query=lambda name: SimpleNamespace(name=name) if name != "Nobody" else None)
        with patch.object(winrate.ddragon, "catalog", return_value=catalog):
            for options, games in (({"champion": "Wukong"}, "1"), ({"champion": "Ahri"}, "4"), ({"champion": "Jinx"}, None),
                                   ({"role": "Top"}, "1"), ({"role": "ADC"}, None),
                                   ({"champion": "Wukong", "role": "Top", "queue": "Ranked"}, "1"),
                                   ({"champion": "Wukong", "queue": "ARAM"}, None)):
                with self.subTest(options=options):
                    embed = (await self.ask(teammate="B#1", **options)).kwargs["embed"]
                    self.assertEqual(columns(embed)[2:], [games] if games else [])
                    for name in options.values():
                        self.assertIn(name, embed.description)
            unknown = (await self.ask(teammate="B#1", champion="Nobody")).kwargs["embed"]
        self.assertEqual(unknown.description, "Unknown champion.")

    async def test_filters_that_cannot_match_are_refused_privately(self):
        for options, text in (({"role": "Mid", "queue": "ARAM"}, "ARAM has no roles"),
                              ({"role": "Mid", "queue": "Arena", "teammate": "B#1"}, "Arena has no roles"),
                              ({"group": "Any size", "queue": "Arena"}, "Arena is not counted for groups")):
            with self.subTest(options=options):
                call = await self.ask(**options)
                self.assertIn(text, call.args[0])
                self.assertTrue(call.kwargs["ephemeral"])

    async def test_same_player_and_unknown_teammate(self):
        self.assertIn("other than", (await self.ask(teammate="A#1")).kwargs["embed"].description)
        self.assertNotIn("Record", (await self.ask(teammate="Nobody#1")).kwargs["embed"].description)

    async def test_pairs_use_no_scan_cooldown(self):
        await self.ask(teammate="B#1")
        self.assertEqual((self.limiter.active, self.limiter.next_start), ({}, {}))


if __name__ == "__main__":
    unittest.main()

"""Champion reports match saved games by name, and their old controls still answer."""

import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord

from bot_app import champstats, counterstats
from bot_app.commands import register_all
from bot_app.commands.matchup_report import CounterStatsView
from bot_app.commands.help_menu import send_help
from bot_app.ddragon import champion_key
from bot_app.match_cache import MatchCache

# Display name the commands look up, and the championName Riot saves.
NAMES = (("Miss Fortune", "MissFortune"), ("Kai\x27Sa", "Kaisa"), ("Dr. Mundo", "DrMundo"),
         ("Wukong", "MonkeyKing"), ("Nunu & Willump", "Nunu"), ("Renata Glasc", "Renata"),
         ("Fiddlesticks", "FiddleSticks"), ("Ahri", "Ahri"))


def game(saved, match_id="NA1_1"):
    rows = [{"puuid": "p", "championName": saved, "teamId": 100, "win": True, "teamPosition": "BOTTOM"},
            {"puuid": "q", "championName": "Ashe", "teamId": 200, "win": False, "teamPosition": "BOTTOM"}]
    return {"metadata": {"matchId": match_id, "participants": ["p", "q"]},
            "info": {"gameDuration": 1800, "queueId": 420, "participants": rows,
                     "gameEndTimestamp": 1, "gameStartTimestamp": 1}}


class ChampionNameTests(unittest.TestCase):
    def test_display_and_saved_names_share_a_key(self):
        for shown, saved in NAMES:
            with self.subTest(shown=shown):
                self.assertEqual(champion_key(shown), champion_key(saved))
                self.assertEqual(champion_key(shown), saved.lower())

    def test_reports_count_games_saved_under_the_internal_name(self):
        for shown, saved in NAMES:
            with self.subTest(shown=shown):
                self.assertEqual(champstats.aggregate([game(saved)], "p", shown).games, 1)
                self.assertEqual(counterstats.aggregate([game(saved)], "p", shown).games, 1)

    def test_the_cache_finds_games_saved_under_the_internal_name(self):
        with tempfile.TemporaryDirectory() as folder:
            cache = MatchCache(Path(folder) / "m.sqlite")
            for number, (shown, saved) in enumerate(NAMES):
                cache.put("NA1_%d" % number, "NA1", game(saved, "NA1_%d" % number))
                with self.subTest(shown=shown):
                    self.assertEqual(len(cache.champion_match_payloads("p", shown)), 1)


class RestoredMatchupViewTests(unittest.TestCase):
    def test_page_buttons_answer_after_a_restart(self):
        async def build():
            view = CounterStatsView(None, "p", "Ahri", "All Games", "Mid", False, "P", 1)
            view.add_role_buttons()
            return {item.custom_id for item in view.children}

        self.assertLessEqual({"counterstats:previous", "counterstats:next"}, asyncio.run(build()))


class PlayerHelpTests(unittest.TestCase):
    def test_the_group_guide_fits_discord_fields(self):
        async def ask():
            bot = discord.Bot()
            register_all(bot)
            registered = SimpleNamespace(application_commands=list(bot.pending_application_commands))
            respond = AsyncMock()
            await send_help(registered, SimpleNamespace(respond=respond), "player")
            return respond.await_args.kwargs["embed"]

        embed = asyncio.run(ask())
        self.assertLessEqual(max(len(field.value) for field in embed.fields), 1024)
        self.assertLessEqual(len(embed), 6000)
        text = "\n".join(field.value for field in embed.fields)
        for name in ("roles", "builds", "matchups", "laning", "ranking"):
            self.assertIn("/player %s" % name, text)
        for option in ("min_games", "since_patch", "username"):
            self.assertIn("`%s` (" % option, text)

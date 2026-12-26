"""Shared types and enforceable dependency boundaries."""

import ast
import asyncio
import re
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import discord

from bot_app.commands.command_directory import (
    build_game_command_directory,
    is_owner_only,
    owner_only_commands,
    public_commands,
)
from bot_app.commands import register_all
from bot_app.commands.disabled import DISABLED_COMMANDS
from bot_app.commands.info.commands import _ALL_COMMANDS
from bot_app.players import Target


class ArchitectureBoundaryTests(unittest.TestCase):
    def setUp(self) -> None:
        """Give py-cord a test-local event loop."""
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)

    def tearDown(self) -> None:
        """Close the loop so the suite emits no resource warning."""
        self.loop.close()
        asyncio.set_event_loop(None)

    @staticmethod
    def _flatten(commands):
        """Yield every leaf slash command, descending into command groups."""
        for command in commands:
            subcommands = getattr(command, "subcommands", None)
            if subcommands:
                yield from ArchitectureBoundaryTests._flatten(subcommands)
            elif hasattr(command, "options"):
                yield command

    def test_slash_command_required_options_precede_optional_options(self) -> None:
        """Prevent Discord from rejecting the entire bulk command sync."""
        # Constructing a client needs a live event loop, and an earlier
        # asyncio.run() in the same process leaves the thread without one.
        bot = discord.Bot()
        register_all(bot)
        for command in self._flatten(bot.pending_application_commands):
            optional_seen = False
            for option in command.options:
                if not option.required:
                    optional_seen = True
                elif optional_seen:
                    self.fail(
                        f"/{command.qualified_name}: required option "
                        f"{option.name!r} follows an optional option"
                    )

    def test_guides_match_implemented_public_commands(self) -> None:
        """Every public guide belongs to a command that can actually register."""
        bot = discord.Bot()
        with patch("bot_app.commands.DISABLED_COMMANDS", frozenset()):
            register_all(bot)
        registered = SimpleNamespace(application_commands=list(bot.pending_application_commands))
        public_names = [
            command.qualified_name
            for tft in (False, True)
            for command in public_commands(registered, tft=tft)
        ]
        guide = "\n".join(entries for _, entries in _ALL_COMMANDS)
        guide_names = re.findall(r"^\*\*`/([\w-]+)`\*\*", guide, re.MULTILINE)
        self.assertCountEqual(guide_names, public_names)

    def test_commands_use_current_match_and_history_options(self) -> None:
        """Commands show the latest game, whole sessions, and the player asked about; ranges are on the post."""
        for disabled in (DISABLED_COMMANDS, frozenset()):
            bot = discord.Bot()
            with patch("bot_app.commands.DISABLED_COMMANDS", disabled):
                register_all(bot)
            for command in self._flatten(bot.pending_application_commands):
                with self.subTest(command=command.qualified_name):
                    names = {option.name for option in getattr(command, "options", [])}
                    self.assertFalse(names & {"match_id", "position", "round_sessions", "days"})
                    if not command.qualified_name.startswith("account "):
                        self.assertNotIn("account", names)

    def test_tft_commands_are_explicitly_prefixed(self) -> None:
        """TFT surfaces stay separate from the League command names."""
        bot = discord.Bot()
        register_all(bot)
        commands_by_name = {
            command.qualified_name: command
            for command in self._flatten(bot.pending_application_commands)
        }
        self.assertLessEqual(
            {"tft-add", "tft-update", "tft-match", "tft-match-history", "tft-lp-graph"},
            commands_by_name.keys(),
        )
        self.assertEqual(commands_by_name["tft-update"].options, [])

    def test_game_directories_group_commands_without_losing_new_names(self) -> None:
        """Partition actual registrations and retain every public directory entry."""
        bot = discord.Bot()
        register_all(bot)
        # Pending registrations are the pre-sync equivalent of the runtime tree.
        registered = SimpleNamespace(
            application_commands=list(bot.pending_application_commands)
        )
        league = {command.qualified_name for command in public_commands(registered, tft=False)}
        tft_commands = {command.qualified_name for command in public_commands(registered, tft=True)}
        public = {
            command.qualified_name for command in registered.application_commands
            if not is_owner_only(command)
        }
        self.assertTrue(league)
        self.assertTrue(tft_commands)
        self.assertEqual(league | tft_commands, public)
        self.assertFalse(league & tft_commands)
        self.assertTrue(all(not name.startswith("tft") for name in league))
        self.assertTrue(all(name.startswith("tft") for name in tft_commands))
        for tft, known_category in ((False, "Matches & Analysis"), (True, "Matches")):
            embed = build_game_command_directory(registered, tft=tft)
            self.assertIn(known_category, [field.name for field in embed.fields])
            entries = "\n".join(field.value for field in embed.fields)
            for command in public_commands(registered, tft=tft):
                self.assertEqual(entries.count(f"**`/{command.qualified_name}`** —"), 1)
            self.assertTrue(all(len(field.value) <= 1024 for field in embed.fields))

        async def new_feature(ctx):
            """Stand in for a future public command."""

        extra = discord.SlashCommand(
            new_feature, name="tftnewfeature", description="New feature"
        )
        registered.application_commands.append(extra)
        embed = build_game_command_directory(registered, tft=True)
        self.assertIn(
            "**`/tftnewfeature`** — New feature",
            next(field.value for field in embed.fields if field.name == "Other"),
        )

    def test_owner_directory_deduplicates_guild_registrations(self) -> None:
        """A command registered for multiple guilds appears only once."""
        bot = discord.Bot()
        register_all(bot)
        pending = list(bot.pending_application_commands)
        registered = SimpleNamespace(application_commands=pending + pending)
        owner = owner_only_commands(registered)
        names = [command.qualified_name for command in owner]
        self.assertIn("owner help", names)
        self.assertEqual(len(names), len(set(names)))
        self.assertEqual(names, sorted(names))

    def test_slash_command_options_resolved_to_real_types(self) -> None:
        """Catch options declared as annotations under postponed evaluation.

        Every module uses ``from __future__ import annotations``, so an
        option written as ``name: discord.Option(int, ...)`` reaches
        py-cord as the *source text* of that call: it silently registers
        as a string option and then raises ``TypeError`` at invoke time.
        Declaring options with ``@discord.option(...)`` avoids this.
        """
        bot = discord.Bot()
        register_all(bot)
        for command in self._flatten(bot.pending_application_commands):
            for option in command.options:
                self.assertNotIsInstance(
                    option._raw_type,
                    str,
                    f"/{command.qualified_name}: option {option.name!r} was declared as "
                    "an annotation; use a @discord.option decorator instead",
                )

    def test_command_target_is_the_shared_player_type(self) -> None:
        """Commands and shared modules use the same player target."""
        from bot_app.commands.shared import Target as CommandTarget

        self.assertIs(Target, CommandTarget)

    def test_shared_modules_do_not_import_command_modules(self) -> None:
        """Keep reusable data modules independent of Discord handlers."""
        root = Path(__file__).resolve().parents[1] / "bot_app"
        offenders = []
        for name in ("riot.py", "players.py", "patch_notes.py", "ranks.py", "store.py"):
            tree = ast.parse((root / name).read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and "commands" in (node.module or "").split("."):
                    offenders.append(name)
                    break
        self.assertEqual(offenders, [])

    def test_requests_is_owned_by_network_adapters(self) -> None:
        """Verify that requests is owned by network adapters."""
        root = Path(__file__).resolve().parents[1] / "bot_app"
        allowed = {
            root / "riot.py",
            root / "ddragon.py",
            root / "opgg.py",
            root / "lolesports.py",
        }
        offenders = []
        for path in root.rglob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            imports_requests = any(
                (
                    isinstance(node, ast.Import)
                    and any(alias.name == "requests" for alias in node.names)
                )
                or (isinstance(node, ast.ImportFrom) and node.module == "requests")
                for node in ast.walk(tree)
            )
            if imports_requests and path not in allowed:
                offenders.append(path.relative_to(root))
        self.assertEqual(offenders, [])

    # Reviewed uses outside the shared code. Extend the shared code rather than these lists.
    _SHARED_CODE = {
        "match list request": {
            "riot.py",  # Defines the requests.
            "match_history.py",  # The shared pagers.
            "commands/shared.py",  # The shared recent-game picker.
            "tracker_league.py", "tracker_tft.py",  # Pollers ask for the newest few IDs.
            "tracker_missed.py",  # Every game since the bot stopped, after time off.
            "account_registry.py", "tft_account_registry.py",  # Seed handled games once.
            "tracker_ranks.py",  # Startup compares the newest IDs with the handled ones.
            "streaks.py",  # A fixed number of games that ended before one match.
            "lane_matchups/collect.py",  # Manual collection from ladder players.
        },
        "SQLite connection": {
            "match_cache.py",
            "deliveries.py",  # A separate database of delivery receipts.
        },
        "Riot remake flag": {"history.py"},
        "time zone": {
            "daily_summary.py",  # Defines PACIFIC.
            "winrate.py",  # Ranked years start at noon in each server's own zone.
            "worlds.py", "worlds_history.py", "worlds_polling.py", "worlds_schedule.py",
            "worlds_stats_views.py", "worlds_views.py",  # Switched-off Worlds code.
        },
    }

    @staticmethod
    def _shared_code_uses(tree):
        """Yield which kinds of work kept in shared code a module does itself."""
        sqlite = {
            alias.asname or alias.name for node in ast.walk(tree) if isinstance(node, ast.Import)
            for alias in node.names if alias.name == "sqlite3"
        }
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr in {"match_ids", "tft_match_ids"}:
                yield "match list request"
            elif isinstance(node, ast.FunctionDef) and node.name in {"match_ids", "tft_match_ids"}:
                yield "match list request"
            elif isinstance(node, ast.Attribute) and node.attr == "connect" and ast.unparse(node.value) in sqlite:
                yield "SQLite connection"
            elif isinstance(node, ast.ImportFrom) and node.module == "sqlite3" and any(
                alias.name == "connect" for alias in node.names
            ):
                yield "SQLite connection"
            elif isinstance(node, ast.Constant) and node.value == "gameEndedInEarlySurrender":
                yield "Riot remake flag"
            elif isinstance(node, ast.ImportFrom) and node.module == "zoneinfo":
                yield "time zone"
            elif isinstance(node, ast.Import) and any(alias.name == "zoneinfo" for alias in node.names):
                yield "time zone"

    def test_shared_code_check_catches_each_bypass(self) -> None:
        """Prove that the check notices a copy written in each usual way."""
        for kind, sources in {
            "match list request": ("client.match_ids(p, s)", "run(client.tft_match_ids, p)"),
            "SQLite connection": ("import sqlite3\nsqlite3.connect(p)", "import sqlite3 as db\ndb.connect(p)",
                                  "from sqlite3 import connect"),
            "Riot remake flag": ("p.get('gameEndedInEarlySurrender')", "p['gameEndedInEarlySurrender']"),
            "time zone": ("from zoneinfo import ZoneInfo as Z", "import zoneinfo"),
        }.items():
            for source in sources:
                with self.subTest(source=source):
                    self.assertEqual(set(self._shared_code_uses(ast.parse(source))), {kind})
        self.assertEqual(list(self._shared_code_uses(ast.parse("import sqlite3\ncache.match(p)"))), [])

    def test_shared_code_is_not_bypassed(self) -> None:
        """List every module that does this work itself, so a new one needs a reason."""
        root = Path(__file__).resolve().parents[1] / "bot_app"
        found = {kind: set() for kind in self._SHARED_CODE}
        for path in root.rglob("*.py"):
            for kind in self._shared_code_uses(ast.parse(path.read_text(encoding="utf-8"))):
                found[kind].add(path.relative_to(root).as_posix())
        for kind, allowed in self._SHARED_CODE.items():
            with self.subTest(kind=kind):
                self.assertEqual(
                    found[kind], allowed,
                    f"{kind}: use the function named under Shared code in AGENTS.md, "
                    "or update this list with the reason.",
                )

    def test_pure_modules_do_not_import_io_layers(self) -> None:
        """Verify that pure modules do not import io layers."""
        root = Path(__file__).resolve().parents[1] / "bot_app"
        pure = [
            "routing.py",
            "queues.py",
            "positions.py",
            "timeline.py",
            "history.py",
            "rating.py",
        ]
        forbidden = {"riot", "ddragon", "store", "discord", "requests"}
        for filename in pure:
            tree = ast.parse((root / filename).read_text(encoding="utf-8"))
            imported = {
                alias.name.split(".")[0]
                for node in ast.walk(tree)
                if isinstance(node, ast.Import)
                for alias in node.names
            }
            imported.update(
                (node.module or "").split(".")[-1]
                for node in ast.walk(tree)
                if isinstance(node, ast.ImportFrom)
            )
            self.assertFalse(
                imported & forbidden, f"{filename}: {imported & forbidden}"
            )


if __name__ == "__main__":
    unittest.main()

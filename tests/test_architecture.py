"""Public compatibility imports and enforceable dependency boundaries."""

import ast
import asyncio
import unittest
from pathlib import Path
from types import SimpleNamespace

import discord

from bot_app.commands.command_directory import (
    build_game_command_directory,
    is_owner_only,
    public_commands,
)
from bot_app.commands import register_all
from bot_app.commands.admin.ownercommands import owner_only_commands
from bot_app.domain.ranks import RankSnapshot
from bot_app.domain.players import Target
from bot_app.repositories.accounts import Account
from bot_app.services.riot_api import RiotClient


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

    def test_renamed_champion_commands(self) -> None:
        """Register the new public names without their retired names."""
        bot = discord.Bot()
        register_all(bot)
        names = {command.qualified_name for command in self._flatten(bot.pending_application_commands)}
        self.assertTrue({"buildstats", "championrecord", "matchups"} <= names)
        self.assertFalse({"champstats", "championpool", "counterstats"} & names)
        self.assertFalse({"worlds", "stats", "bracket", "setworldschannel"} & names)

    def test_player_specific_match_commands_offer_role_slots(self) -> None:
        """Keep the shared blue/red 1-10 player selector on each surface."""
        bot = discord.Bot()
        register_all(bot)
        commands_by_name = {
            command.qualified_name: command
            for command in self._flatten(bot.pending_application_commands)
        }
        for name in (
            "mastery",
            "match",
            "timeline",
            "laning",
            "matchhistory",
            "matchlist",
            "buildstats",
            "matchups",
            "duo",
        ):
            position = next(
                option
                for option in commands_by_name[name].options
                if option.name == "position"
            )
            self.assertFalse(position.required)
            self.assertEqual((position.min_value, position.max_value), (1, 10))

    def test_tft_commands_are_explicitly_prefixed(self) -> None:
        """TFT surfaces stay separate from the League command names."""
        bot = discord.Bot()
        register_all(bot)
        commands_by_name = {
            command.qualified_name: command
            for command in self._flatten(bot.pending_application_commands)
        }
        self.assertIn("tftmatch", commands_by_name)
        self.assertNotIn(
            "tftlivegame",
            commands_by_name,
            "TFT live games are disabled while Spectator-TFT-V5 returns 403",
        )
        self.assertIn("tftadd", commands_by_name)
        self.assertIn("tftupdate", commands_by_name)
        self.assertEqual(commands_by_name["tftupdate"].options, [])
        self.assertNotIn(
            "game", {option.name for option in commands_by_name["match"].options}
        )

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
                expected = 0 if not tft and command.qualified_name in {"flake"} else 1
                self.assertEqual(entries.count(f"**`/{command.qualified_name}`** —"), expected)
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
        self.assertIn("ownercommands", names)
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

    def test_public_boundaries_reexport_canonical_types(self) -> None:
        """Compatibility modules expose the actual types used by the bot."""
        from bot_app import ranks, riot, store
        from bot_app.commands.shared import Target as CommandTarget

        self.assertIs(RankSnapshot, ranks.RankSnapshot)
        self.assertIs(Account, store.Account)
        self.assertIs(RiotClient, riot.RiotClient)
        self.assertIs(Target, CommandTarget)

    def test_services_do_not_import_command_modules(self) -> None:
        """Keep the reusable service layer independent of Discord handlers."""
        root = Path(__file__).resolve().parents[1] / "bot_app" / "services"
        offenders = []
        for path in root.rglob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and "commands" in (node.module or "").split("."):
                    offenders.append(path.name)
                    break
        self.assertEqual(offenders, [])

    def test_requests_is_owned_by_network_adapters(self) -> None:
        """Verify that requests is owned by network adapters."""
        root = Path(__file__).resolve().parents[1] / "bot_app"
        allowed = {
            root / "riot.py",
            root / "ddragon.py",
            root / "opgg.py",
            root / "coachless.py",
            root / "lolesports.py",
            root / "commands" / "ai.py",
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

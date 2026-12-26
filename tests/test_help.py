"""Tests for ``/help``: its game directories, buttons, and single-command guides."""

import asyncio
import re
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import discord
from discord.ui.view import ViewStore

from bot_app.commands import register_all
from bot_app.commands.command_directory import (
    _chunks,
    build_game_command_directory,
    public_commands,
)
from bot_app.commands.commands import CommandsCommands
from bot_app.commands.disabled import DISABLED_COMMANDS
from bot_app.commands.help import HelpCommands
from bot_app.commands.help_menu import HelpView, register_help_view
from bot_app.commands.leaderboard import LeaderboardCommands
from bot_app.commands.info.commands import _COMMAND_LOOKUP, _entry_details
from bot_app.post_records import EXPIRED_TEXT, answer_expired_click

HOUR_MS = 60 * 60 * 1000


def snowflake(age_ms=0):
    """Build a Discord ID created the given time ago."""
    return (int(time.time() * 1000) - age_ms - 1_420_070_400_000) << 22


def registered_bot():
    """Expose pending registrations the way the synced bot does."""
    bot = discord.Bot()
    register_all(bot)
    return SimpleNamespace(application_commands=list(bot.pending_application_commands))


def shown(call):
    """A reply's content in comparable form."""
    values = dict(call.kwargs)
    if "embed" in values:
        values["embed"] = values["embed"].to_dict()
    if "view" in values:
        values["view"] = [(item.custom_id, item.style) for item in values["view"].children]
    return call.args, values


def styles(view):
    """Map each button label to its style."""
    return {button.label: button.style for button in view.children}


class HelpFormattingTests(unittest.TestCase):
    """Keep the overview concise and detailed help easy to scan."""

    def test_details_separate_purpose_and_usage(self) -> None:
        """Focused help should not repeat the command name in its description."""
        purpose, usage = _entry_details(_COMMAND_LOOKUP["profile"])

        self.assertEqual(purpose, "Show level, ranks, and top champions.")
        self.assertEqual(
            usage, "defaults to your main account; add `server` and `username` (accepts `Name#Tag`; without a tag it finds a tracked account, then tries `#NA1`). "
            "Use the Account dropdown for another linked account"
        )

    def test_field_chunks_split_only_between_commands(self) -> None:
        """Compact category fields must stay within Discord's value limit."""
        entries = ("first command", "second command", "third command")

        chunks = _chunks(entries, limit=29)

        self.assertEqual(chunks, ("first command\nsecond command", "third command"))
        self.assertTrue(all(len(chunk) <= 29 for chunk in chunks))


class HelpAndCommandsStayTogetherTests(unittest.IsolatedAsyncioTestCase):
    """``/commands`` is ``/help``, and both list exactly what is registered."""

    async def run_both(self, command):
        replies = []
        bot = registered_bot()
        for cog, callback, module in (
            (HelpCommands, HelpCommands.help, "help"),
            (CommandsCommands, CommandsCommands.list_commands, "commands"),
        ):
            ctx = SimpleNamespace(respond=AsyncMock())
            with patch(f"bot_app.commands.{module}.log_command"):
                await callback.callback(cog(bot), ctx, command)
            replies.append(shown(ctx.respond.await_args))
        return replies

    async def test_same_output(self) -> None:
        for command in (None, "match", "/tft-match", "channel set", "commands", "nope"):
            with self.subTest(command=command):
                first, second = await self.run_both(command)
                self.assertEqual(first, second)

    async def test_same_registration(self) -> None:
        by_name = {c.name: c for c in registered_bot().application_commands}
        first, second = by_name["help"], by_name["commands"]
        self.assertEqual(first.description, second.description)
        self.assertEqual([o.to_dict() for o in first.options], [o.to_dict() for o in second.options])
        self.assertEqual((first.guild_ids, first.checks), (second.guild_ids, second.checks))
        self.assertIs(first.options[0].autocomplete, second.options[0].autocomplete)

    def test_directory_lists_exactly_the_registered_public_commands(self) -> None:
        bot = registered_bot()
        listed = []
        for tft in (False, True):
            for field in build_game_command_directory(bot, tft=tft).fields:
                listed += [line.split("`")[1].lstrip("/") for line in field.value.splitlines()]
        expected = [c.qualified_name for tft in (False, True) for c in public_commands(bot, tft=tft)]
        self.assertCountEqual(listed, expected)
        self.assertFalse(DISABLED_COMMANDS & set(listed))
        self.assertLessEqual({"help", "commands"}, set(listed))

    def test_guides_name_the_current_options(self) -> None:
        bot = registered_bot()
        for tft in (False, True):
            for command in public_commands(bot, tft=tft):
                parts = getattr(command, "subcommands", None) or [command]
                options = [o for part in parts for o in part.options]
                names = {o.name for o in options}
                public = {o.name for o in options if "owner only" not in o.description}
                said = set(re.findall(r"`([a-z_]+)`", _COMMAND_LOOKUP[command.qualified_name]))
                with self.subTest(command=command.qualified_name):
                    self.assertLessEqual(said, names, "guide names an option that does not exist")
                    self.assertLessEqual(public, said, "guide leaves an option out")


class OwnerOnlyOptionTests(unittest.IsolatedAsyncioTestCase):
    """Owner-only options work for the owner and stay out of the help text."""

    async def test_leaderboard_refresh_is_not_listed(self):
        bot = registered_bot()
        for typed in ("leaderboard", None):
            ctx = SimpleNamespace(respond=AsyncMock())
            with patch("bot_app.commands.help.log_command"):
                await HelpCommands.help.callback(HelpCommands(bot), ctx, typed)
            text = str(ctx.respond.await_args.kwargs["embed"].to_dict())
            self.assertNotIn("refresh", text.lower())
        self.assertIn("`queue` (optional)", str((await self.options(bot))))

    async def options(self, bot):
        ctx = SimpleNamespace(respond=AsyncMock())
        with patch("bot_app.commands.help.log_command"):
            await HelpCommands.help.callback(HelpCommands(bot), ctx, "leaderboard")
        return ctx.respond.await_args.kwargs["embed"].fields[-1].value

    async def test_refresh_is_still_registered_and_works_for_the_owner(self):
        bot = registered_bot()
        command = next(c for c in bot.application_commands if c.name == "leaderboard")
        self.assertIn("refresh", [option.name for option in command.options])
        ctx = SimpleNamespace(author=SimpleNamespace(id=99), defer=AsyncMock(), respond=AsyncMock())
        with patch("bot_app.commands.leaderboard.log_command"), \
             patch("bot_app.commands.leaderboard.get_settings",
                   return_value=SimpleNamespace(discord_owner_id=99)), \
             patch("bot_app.commands.leaderboard.fetch_all_rank_snapshots",
                   return_value=({}, [])) as fetch, \
             patch("bot_app.commands.leaderboard.load_accounts", return_value={}), \
             patch("bot_app.commands.leaderboard.load_tracker_state", return_value={}):
            await LeaderboardCommands.leaderboard.callback(LeaderboardCommands(Mock()), ctx, "solo", True)
        fetch.assert_called_once_with()


class HelpCommandTests(unittest.IsolatedAsyncioTestCase):
    """One command opens on League and switches games with two buttons."""

    async def run_help(self, command=None):
        """Invoke the command callback and return the response arguments."""
        ctx = SimpleNamespace(respond=AsyncMock())
        with patch("bot_app.commands.help.log_command"):
            await HelpCommands.help.callback(HelpCommands(registered_bot()), ctx, command)
        ctx.respond.assert_awaited_once()
        return ctx.respond.await_args

    async def test_help_lookup_matches_registered_public_commands(self) -> None:
        bot = registered_bot()
        names = [
            command.qualified_name
            for tft in (False, True)
            for command in public_commands(bot, tft=tft)
        ]
        self.assertCountEqual(names, _COMMAND_LOOKUP)
        registrations = [command for command in bot.application_commands if command.name == "help"]
        self.assertEqual(len(registrations), 1)

    async def test_opens_on_league_with_the_current_game_marked(self) -> None:
        """The first page is League, with one primary button."""
        shown = (await self.run_help()).kwargs
        self.assertEqual(shown["embed"].title, "League Commands")
        self.assertEqual(styles(shown["view"]), {
            "League": discord.ButtonStyle.primary, "TFT": discord.ButtonStyle.secondary})

    async def test_command_option_still_explains_one_command(self) -> None:
        """Focused help keeps its usage and options and has no buttons."""
        shown = (await self.run_help("/match")).kwargs
        self.assertEqual(shown["embed"].title, "/match")
        self.assertEqual([field.name for field in shown["embed"].fields], ["Usage", "Options"])
        self.assertNotIn("view", shown)
        self.assertTrue((await self.run_help("nope")).kwargs["ephemeral"])

    async def click(self, custom_id, age_ms=0):
        """Click a post made before a restart, through Pycord's real lookup."""
        store = ViewStore(Mock())
        bot = registered_bot()
        bot.add_view = lambda view, message_id=None: store.add_view(view, message_id)
        self.assertEqual(register_help_view(bot), 1)
        interaction = SimpleNamespace(
            id=snowflake(), type=discord.InteractionType.component,
            data={"custom_id": custom_id}, message=SimpleNamespace(id=snowflake(age_ms)),
            response=SimpleNamespace(edit_message=AsyncMock(), send_message=AsyncMock()))
        before = asyncio.all_tasks()
        store.dispatch(discord.ComponentType.button.value, custom_id, interaction)
        await asyncio.gather(*(asyncio.all_tasks() - before))
        await answer_expired_click(interaction)
        return interaction.response

    async def test_buttons_switch_games_after_a_restart(self) -> None:
        """Each fixed ID is answered at once with its own directory."""
        for custom_id, title, current in (
            ("help:tft", "TFT Commands", "TFT"), ("help:league", "League Commands", "League")
        ):
            with self.subTest(custom_id=custom_id):
                response = await self.click(custom_id, age_ms=23 * HOUR_MS)
                shown = response.edit_message.await_args.kwargs
                self.assertEqual(shown["embed"].title, title)
                self.assertEqual(
                    [label for label, style in styles(shown["view"]).items()
                     if style is discord.ButtonStyle.primary], [current])
                response.send_message.assert_not_awaited()

    async def test_buttons_expire_after_a_day(self) -> None:
        """An old post gets the shared expiry notice instead of a page."""
        response = await self.click("help:tft", age_ms=25 * HOUR_MS)
        response.edit_message.assert_not_awaited()
        response.send_message.assert_awaited_once_with(EXPIRED_TEXT, ephemeral=True)

    async def test_view_never_times_out_in_memory(self) -> None:
        """The post's age, not a timer, ends the buttons."""
        self.assertTrue(HelpView(registered_bot()).is_persistent())


if __name__ == "__main__":
    unittest.main()

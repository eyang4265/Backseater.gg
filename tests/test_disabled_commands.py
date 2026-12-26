"""Disabled commands stay out of Discord and help, and come back unchanged."""

import re
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import discord
from discord.ext import commands

import main
from bot_app import commands as registry
from bot_app.commands.disabled import DISABLED_COMMANDS, DISABLED_GROUPS
from bot_app.commands.command_directory import is_owner_only, owner_only_commands, public_commands
from bot_app.commands.info import commands as guide
from bot_app.command_views import register_persistent_command_views


def by_qualified_name(payloads):
    """Key registered commands and group subcommands by the name people type."""
    found = {}
    for name, payload in payloads.items():
        parts = [part for part in payload.get("options", []) if part.get("type") == 1]
        for part in parts:
            found[f"{name} {part['name']}"] = part
        if not parts:
            found[name] = payload
    return found


PLAYER = ("roles", "builds", "matchups", "laning", "ranking")


class PlayerGroupTests(unittest.IsolatedAsyncioTestCase):
    """The champion reports are subcommands of one command, each switchable."""

    def bot_with(self, on):
        off = (DISABLED_COMMANDS | {f"player {name}" for name in PLAYER}) - {f"player {name}" for name in on}
        bot = discord.Bot()
        with patch.object(registry, "DISABLED_COMMANDS", off):
            registry.register_all(bot)
        return bot, off, {c.name: c for c in bot.pending_application_commands}

    def test_all_are_switched_on_and_the_old_names_are_gone(self):
        self.assertFalse({f"player {name}" for name in PLAYER} & DISABLED_COMMANDS)
        self.assertNotIn("player", self.bot_with(())[2])
        names = set(self.bot_with(PLAYER)[2])
        self.assertFalse({n for n in names if n.startswith("champ-")})

    def test_each_one_comes_back_on_its_own(self):
        for on in (*((name,) for name in PLAYER), PLAYER):
            with self.subTest(on=on):
                _, off, commands = self.bot_with(on)
                self.assertEqual([c.name for c in commands["player"].subcommands], list(on))
                text = "\n\n".join(body for _, body in guide._enabled_guides(off))
                self.assertIn("**`/player`**", text)
                for name in PLAYER:
                    self.assertEqual(f"`/player {name}`" in text, name in on)
        text = "\n\n".join(body for _, body in guide._enabled_guides(self.bot_with(())[1]))
        self.assertNotIn("/player", text)

    def test_the_options_are_unchanged(self):
        group = self.bot_with(PLAYER)[2]["player"]
        options = {c.name: [o.name for o in c.options] for c in group.subcommands}
        self.assertEqual(options, {
            "roles": ["queue", "server", "username"],
            "builds": ["champion", "queue", "role", "patch", "since_patch", "server", "username", "filter"],
            "matchups": ["champion", "role", "queue", "filter", "server", "username"],
            "laning": ["champion", "role", "queue", "filter", "server", "username"],
            "ranking": ["min_games", "queue"]})

    async def test_a_subcommand_runs_its_report(self):
        bot, _, commands = self.bot_with(PLAYER)
        data = {"options": [{"name": "roles", "type": 1, "options": []}]}
        ctx = SimpleNamespace(
            bot=bot, author=SimpleNamespace(id=1), guild=None, channel=SimpleNamespace(id=2),
            command=commands["player"], defer=AsyncMock(), respond=AsyncMock(),
            interaction=SimpleNamespace(data=data), selected_options=data["options"])
        with patch("bot_app.commands.champ_roles.target_or_reply", AsyncMock(return_value=None)) as lookup, \
             patch("bot_app.commands.champ_roles.log_command"), \
             patch("bot_app.commands.history_scan_limit.get_settings",
                   return_value=SimpleNamespace(discord_owner_id=1)):
            await commands["player"].invoke(ctx)
        lookup.assert_awaited_once_with(ctx, None, None)


class DisabledCommandTests(unittest.IsolatedAsyncioTestCase):
    def registered(self, disabled):
        bot = discord.Bot()
        with patch.object(registry, "DISABLED_COMMANDS", frozenset(disabled)):
            registry.register_all(bot)
        return {command.name: command.to_dict() for command in bot.pending_application_commands}

    async def test_only_the_configured_commands_are_missing(self):
        self.assertLessEqual(DISABLED_COMMANDS, registry._SETUPS.keys())
        all_commands = self.registered(())
        enabled = self.registered(DISABLED_COMMANDS)
        all_commands, enabled = by_qualified_name(all_commands), by_qualified_name(enabled)
        disabled_names = {command.qualified_name for command in registry.disabled_commands()}
        self.assertEqual(set(all_commands) - set(enabled), disabled_names)
        self.assertEqual(enabled, {
            name: schema for name, schema in all_commands.items() if name not in disabled_names
        })

    async def test_each_disabled_command_can_be_reenabled_with_its_options_and_guide(self):
        all_commands = self.registered(())
        for setup_name in sorted(DISABLED_COMMANDS):
            with self.subTest(setup=setup_name):
                with patch.object(registry, "DISABLED_COMMANDS", {setup_name}):
                    commands = registry.disabled_commands()
                self.assertTrue(commands)
                still_disabled = DISABLED_COMMANDS - {setup_name}
                registration = by_qualified_name(self.registered(still_disabled))
                guides = "\n\n".join(entries for _, entries in guide._enabled_guides(still_disabled))
                for command in commands:
                    name = command.qualified_name
                    self.assertEqual(registration[name], by_qualified_name(all_commands)[name])
                    if not is_owner_only(command):
                        self.assertIn(f"`/{name}`", guides)

    def test_public_text_does_not_point_to_a_disabled_command(self):
        shown = "\n".join(entries for _, entries in guide._COMMANDS)
        self.assertEqual(set(re.findall(r"/([a-z-]+)", shown)) & DISABLED_COMMANDS, set())
        self.assertEqual(set(guide._COMMAND_LOOKUP) & DISABLED_COMMANDS, set())

    async def test_buttons_on_their_recent_posts_are_still_restored(self):
        message_id = (int(time.time() * 1000) - 1420070400000) << 22
        state = {"message_id": message_id, "kind": "matchups", "payload": {
            "puuid": "p", "champion": "Ahri", "queue_scope": "All Games", "player_role": "Mid",
            "player_name": "P", "author_id": 1}}
        from bot_app import command_views
        state["kind"] = command_views.COUNTERSTATS_VIEW_KIND
        bot = Mock()
        with patch.object(command_views, "load_embed_button_states", return_value=[state]):
            self.assertEqual(register_persistent_command_views(bot), 1)


class DisabledListTests(unittest.IsolatedAsyncioTestCase):
    """/owner disabled: who may run it, and that it follows the code."""

    def setUp(self):
        self.bot = discord.Bot(owner_id=99)
        registry.register_all(self.bot)
        self.registered = SimpleNamespace(application_commands=list(self.bot.pending_application_commands))
        self.group = next(c for c in self.registered.application_commands if c.name == "owner")

    async def run_as(self, user_id, disabled=DISABLED_COMMANDS):
        """Invoke /owner disabled the way Pycord does, recording the order of replies."""
        options = [{"name": "disabled", "type": 1, "options": []}]
        self.replies = Mock(defer=AsyncMock(), respond=AsyncMock())
        self.ctx = SimpleNamespace(
            bot=self.bot, author=SimpleNamespace(id=user_id), guild=None, channel=SimpleNamespace(id=2),
            command=self.group, interaction=SimpleNamespace(data={"options": options}), selected_options=options,
            defer=self.replies.defer, respond=self.replies.respond)
        with patch.object(registry, "DISABLED_COMMANDS", frozenset(disabled)):
            await self.group.invoke(self.ctx)
        self.assertEqual([call[0] for call in self.replies.mock_calls], ["defer", "respond"])
        self.assertEqual(self.replies.defer.await_args.kwargs, {"ephemeral": True})
        self.assertTrue(self.replies.respond.await_args.kwargs["ephemeral"])
        return self.replies.respond.await_args.kwargs["embed"]

    async def test_it_lists_each_one_with_its_own_description(self):
        embed = await self.run_as(99)
        text = "\n".join(field.value for field in embed.fields)
        disabled = registry.disabled_commands()
        names = [command.qualified_name for command in disabled]
        self.assertCountEqual(re.findall(r"`/([a-z-]+(?: [a-z-]+)*)`", text), names)
        for command in disabled:
            with self.subTest(command=command.qualified_name):
                self.assertIn(
                    f"**`/{command.qualified_name}`** — {command.description}", text
                )
        self.assertEqual(embed.description, f"{len(disabled)} switched off")

    async def test_worlds_commands_have_their_own_group(self):
        embed = await self.run_as(99)
        shown = {field.name: set(re.findall(r"`/([a-z-]+(?: [a-z-]+)*)`", field.value)) for field in embed.fields}
        self.assertEqual(shown, {name: set(group) for name, group in DISABLED_GROUPS.items()})
        self.assertEqual(list(shown), ["Worlds", "Other"])
        self.assertEqual(DISABLED_COMMANDS, DISABLED_GROUPS["Worlds"] | DISABLED_GROUPS["Other"])
        for disabled, headings in (({"stats"}, ["Worlds"]), ({"mastery"}, ["Other"]), ({"mastery", "stats"}, ["Worlds", "Other"])):
            with self.subTest(disabled=disabled):
                self.assertEqual([field.name for field in (await self.run_as(99, disabled)).fields], headings)

    async def test_it_follows_the_list_when_commands_change(self):
        for disabled, shown in (({"bracket"}, ["bracket"]), ({"mastery", "stats"}, ["stats", "mastery"]),
                                ({"info"}, ["rotation", "server-status"])):
            with self.subTest(disabled=disabled):
                text = "\n".join(field.value for field in (await self.run_as(99, disabled)).fields)
                self.assertEqual(re.findall(r"`/([a-z-]+)`", text), shown)
        self.assertEqual((await self.run_as(99, ())).description, "No commands are switched off.")

    async def test_it_fits_discord_limits_with_everything_off(self):
        embed = await self.run_as(99, registry._SETUPS)
        self.assertGreater(len(embed.fields), 1)
        self.assertTrue(all(len(field.value) <= 1024 for field in embed.fields))
        self.assertLessEqual(len(embed), 6000)

    async def test_anyone_else_is_refused_privately(self):
        with patch.object(registry, "disabled_commands") as listed, self.assertRaises(commands.NotOwner) as refused:
            await self.run_as(5)
        self.replies.defer.assert_not_awaited()
        listed.assert_not_called()
        self.assertTrue(await main.handle_application_command_error(self.ctx, refused.exception))
        self.assertTrue(self.replies.respond.await_args.kwargs["ephemeral"])

    def test_only_the_owner_directory_shows_it(self):
        names = [command.qualified_name for command in owner_only_commands(self.registered)]
        self.assertIn("owner disabled", names)
        self.assertNotIn(self.group, public_commands(self.registered, tft=False))
        self.assertNotIn("disabled", {command.name for command in self.registered.application_commands})

    def test_listing_installs_nothing(self):
        before = list(self.bot.pending_application_commands)
        registry.disabled_commands()
        self.assertEqual(self.bot.pending_application_commands, before)


if __name__ == "__main__":
    unittest.main()

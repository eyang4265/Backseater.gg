"""Opt-outs must beat saved and fallback channels for every automatic post family."""

from datetime import datetime, timezone
import importlib.util
import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import discord
from discord.ext import commands

from bot_app import daily_summary, worlds_routing
from bot_app.announce import resolve_announcement_channels
from bot_app.channel_settings import configure_channel, disable_channels, WORLDS_PERMISSION_ERROR
from bot_app.channel_preferences import disable_server, disabled_guilds
from bot_app.commands import channel as channel_module, disabled
from bot_app.commands.channel import ChannelCommands, manage_server_or_bot_owner
from bot_app.commands.info import commands as guide
from bot_app.commands.set_worlds_channel import WorldsChannelCommands
from bot_app.commands import register_all
from bot_app.commands.help import HelpCommands
from bot_app.guild_routing import set_guild_channel
from bot_app.store import Account, load_guild_channels
from tests.support import temporary_state


def load_channel_module(disabled_names):
    """Load a private copy of the /channel module under another disabled list."""
    spec = importlib.util.spec_from_file_location("bot_app.commands._channel_copy", channel_module.__file__)
    module = importlib.util.module_from_spec(spec)
    with patch.object(disabled, "DISABLED_COMMANDS", frozenset(disabled_names)):
        spec.loader.exec_module(module)
    return module


def choices(module):
    """Map each subcommand to its type choices and default."""
    group = module.ChannelCommands.channel
    return {command.name: ([c.name for c in option.choices], option.default)
            for command in group.subcommands for option in command.options if option.name == "type"}


class WorldsChoiceTests(unittest.IsolatedAsyncioTestCase):
    def test_worlds_is_hidden_while_its_commands_are_off(self):
        self.assertEqual(choices(load_channel_module({"worlds"})),
                         {"set": (["Tracked Players"], "players"), "remove": (["Tracked Players"], "players")})

    def test_worlds_returns_when_its_commands_are_on(self):
        every = ["Tracked Players", "Worlds", "Both"]
        self.assertEqual(choices(load_channel_module(())),
                         {"set": (every, "players"), "remove": (every, "both")})

    async def test_set_and_remove_keep_the_saved_worlds_channel_while_off(self):
        module = load_channel_module({"worlds"})
        with temporary_state():
            worlds_routing.set_worlds_channel(1, 30)
            permissions = SimpleNamespace(view_channel=True)
            ctx = SimpleNamespace(guild=SimpleNamespace(id=1, me=Mock()), defer=AsyncMock(), respond=AsyncMock(),
                                  channel=SimpleNamespace(id=40, mention="<#40>",
                                                          permissions_for=lambda _: permissions))
            cog = module.ChannelCommands()
            with patch.object(module, "log_command"):
                await module.ChannelCommands.set_channel.callback(cog, ctx)
                await module.ChannelCommands.remove_channel.callback(cog, ctx)
            self.assertEqual(load_guild_channels(), {})
            self.assertEqual(worlds_routing.load_worlds_channels(), {"1": 30})
            self.assertEqual(disabled_guilds("worlds"), set())

    def test_the_guide_follows_the_disabled_list(self):
        def entry(names):
            text = "\n\n".join(body for _, body in guide._enabled_guides(frozenset(names)))
            return next(part for part in text.split("\n\n") if part.startswith("**`/channel`**"))
        self.assertNotIn("Worlds", entry({"worlds"}))
        self.assertNotIn("Both", entry({"worlds"}))
        self.assertIn("Types are Tracked Players, Worlds, and Both", entry(()))


class RemoveChannelTests(unittest.IsolatedAsyncioTestCase):
    async def test_remove_clears_both_routes_and_each_set_command_reenables_only_its_family(self):
        with temporary_state():
            set_guild_channel(1, 10)
            worlds_routing.set_worlds_channel(1, 30)
            permissions = SimpleNamespace(view_channel=True, send_messages=True, embed_links=True,
                                          add_reactions=True, read_message_history=True)
            channel = SimpleNamespace(id=40, mention="<#40>", permissions_for=lambda _: permissions)
            ctx = SimpleNamespace(guild=SimpleNamespace(id=1, me=Mock()), channel=channel,
                                  defer=AsyncMock(), respond=AsyncMock())
            with patch("bot_app.commands.channel.log_command"):
                await ChannelCommands.remove_channel.callback(ChannelCommands(), ctx, type="both")
            ctx.defer.assert_awaited_once_with(ephemeral=True)
            self.assertEqual(load_guild_channels(), {})
            self.assertEqual(worlds_routing.load_worlds_channels(), {})
            self.assertEqual(disabled_guilds("matches"), {"1"})
            self.assertEqual(disabled_guilds("worlds"), {"1"})
            with patch("bot_app.commands.channel.log_command"):
                await ChannelCommands.set_channel.callback(ChannelCommands(), ctx)
            self.assertEqual(disabled_guilds("matches"), set())
            self.assertEqual(disabled_guilds("worlds"), {"1"})
            with patch("bot_app.commands.set_worlds_channel.log_command"):
                await WorldsChannelCommands.set_worlds_channel.callback(WorldsChannelCommands(Mock()), ctx)
            self.assertEqual(disabled_guilds("worlds"), set())

    async def test_disabled_server_has_no_worlds_fallback_or_override(self):
        with temporary_state():
            disable_server(1)
            bot = SimpleNamespace(get_channel=lambda _: SimpleNamespace(guild=SimpleNamespace(id=1)))
            with patch.object(worlds_routing, "load_guild_channels", return_value={"1": 10, "2": 20}), \
                 patch.object(worlds_routing, "load_worlds_channels", return_value={"1": 30}), \
                 patch.object(worlds_routing, "get_settings", return_value=SimpleNamespace(announcement_channel_id=10)):
                self.assertEqual(await worlds_routing.resolve_worlds_channels(bot), {20})

    async def test_disabled_player_routes_do_not_disable_other_servers(self):
        with temporary_state():
            disable_server(1)
            fallback = SimpleNamespace(id=10, guild=SimpleNamespace(id=1))
            other = SimpleNamespace(id=20, guild=SimpleNamespace(id=2))
            bot = SimpleNamespace(get_guild=lambda _: SimpleNamespace(get_member=lambda _: object()),
                                  get_channel=lambda channel_id: other)
            channels = await resolve_announcement_channels(
                bot, {"player"}, configured={"1": 10, "2": 20},
                accounts={"u": Account("1", "player", "NA1", "Name#NA1")}, global_channel=fallback)
            self.assertEqual(channels, [other])

    async def test_daily_recap_does_not_send_to_disabled_default_channel(self):
        with temporary_state():
            disable_server(1)
            now = datetime(2026, 10, 28, 20, tzinfo=timezone.utc)
            start, end = daily_summary.completed_window(now)
            channel = SimpleNamespace(guild=SimpleNamespace(id=1), send=AsyncMock())
            bot = SimpleNamespace(get_channel=lambda _: channel)
            with patch.object(daily_summary, "load_guild_channels", return_value={}), \
                 patch.object(daily_summary, "get_settings", return_value=SimpleNamespace(announcement_channel_id=10)), \
                 patch.object(daily_summary, "_load_due", return_value=[(10, [], {}, start, end)]):
                await daily_summary.poll_daily_summary(bot, now=now)
            channel.send.assert_not_awaited()


class ChannelCategoryTests(unittest.IsolatedAsyncioTestCase):
    async def test_set_and_remove_categories_leave_the_other_route_enabled(self):
        with temporary_state():
            set_guild_channel(1, 10)
            worlds_routing.set_worlds_channel(1, 30)
            configure_channel(1, 40, "worlds")
            self.assertEqual(load_guild_channels(), {"1": 10})
            self.assertEqual(worlds_routing.load_worlds_channels(), {"1": 40})
            configure_channel(1, 50, "players")
            self.assertEqual(load_guild_channels(), {"1": 50})
            self.assertEqual(worlds_routing.load_worlds_channels(), {"1": 40})
            disable_channels(1, "worlds")
            self.assertEqual(load_guild_channels(), {"1": 50})
            self.assertEqual(disabled_guilds("matches"), set())
            self.assertEqual(disabled_guilds("worlds"), {"1"})
            configure_channel(1, 60, "both")
            self.assertEqual(load_guild_channels(), {"1": 60})
            self.assertEqual(worlds_routing.load_worlds_channels(), {"1": 60})
            disable_channels(1, "players")
            self.assertEqual(disabled_guilds("matches"), {"1"})
            self.assertEqual(disabled_guilds("worlds"), set())
            self.assertEqual(worlds_routing.load_worlds_channels(), {"1": 60})

    async def test_player_only_change_preserves_an_inherited_worlds_destination(self):
        with temporary_state():
            set_guild_channel(1, 10)
            configure_channel(1, 20, "players")
            self.assertEqual(load_guild_channels(), {"1": 20})
            self.assertEqual(worlds_routing.load_worlds_channels(), {"1": 10})
            disable_channels(1, "players")
            self.assertEqual(worlds_routing.load_worlds_channels(), {"1": 10})
            self.assertEqual(disabled_guilds("worlds"), set())

    async def test_command_worlds_type_defaults_to_the_invoking_channel(self):
        permissions = SimpleNamespace(view_channel=True, send_messages=True, embed_links=True,
                                      add_reactions=True, read_message_history=True)
        channel = SimpleNamespace(id=40, mention="<#40>", permissions_for=lambda _: permissions)
        ctx = SimpleNamespace(guild=SimpleNamespace(id=1, me=Mock()), channel=channel,
                              defer=AsyncMock(), respond=AsyncMock())
        with patch("bot_app.commands.channel.log_command"), \
             patch("bot_app.commands.channel.configure_channel") as save:
            await ChannelCommands.set_channel.callback(ChannelCommands(), ctx, type="worlds")
        save.assert_called_once_with(1, 40, "worlds")
        ctx.defer.assert_awaited_once_with(ephemeral=True)
        with patch("bot_app.commands.channel.log_command"), \
             patch("bot_app.commands.channel.disable_channels") as disable:
            await ChannelCommands.remove_channel.callback(ChannelCommands(), ctx, type="players")
        disable.assert_called_once_with(1, "players")


class ChannelGroupTests(unittest.IsolatedAsyncioTestCase):
    """The subcommands keep the old options, permission check, and saved data."""

    def group(self):
        """Return the registered group as Discord would receive it."""
        self.bot = discord.Bot(owner_id=99)
        register_all(self.bot)
        by_name = {command.name: command for command in self.bot.pending_application_commands}
        return by_name["channel"]

    async def invoke(self, name, *, manage_guild, user_id=5, guild_owner_id=7, options=()):
        """Run one subcommand through Pycord's own group dispatch and checks."""
        group = self.group()
        me = SimpleNamespace(id=9)
        channel = SimpleNamespace(id=40, mention="<#40>", type=discord.ChannelType.text,
                                  permissions_for=lambda _: discord.Permissions(manage_guild=manage_guild))
        ctx = SimpleNamespace(
            bot=self.bot, guild=SimpleNamespace(id=1, me=me, owner_id=guild_owner_id), channel=channel,
            author=SimpleNamespace(id=user_id),
            command=group, defer=AsyncMock(), respond=AsyncMock(),
            interaction=SimpleNamespace(data={"options": [{"name": name, "options": list(options)}]}))
        await group.invoke(ctx)
        return ctx

    async def test_set_and_remove_register_with_current_options(self):
        payload = self.group().to_dict()
        self.assertNotIn("default_member_permissions", payload)
        options = {item["name"]: item["options"] for item in payload["options"]}
        self.assertEqual({name: [(o["name"], o["required"]) for o in items] for name, items in options.items()},
                         {"set": [("channel", False), ("type", False)], "remove": [("type", False)]})
        for items in options.values():
            self.assertEqual([c["name"] for c in items[-1]["choices"]],
                             [c.name for c in channel_module.CHANNEL_TYPES])

    async def test_both_subcommands_require_manage_server(self):
        for name in ("set", "remove"):
            with self.subTest(name=name), temporary_state():
                set_guild_channel(1, 10)
                with self.assertRaises(commands.MissingPermissions):
                    await self.invoke(name, manage_guild=False)
                self.assertEqual(load_guild_channels(), {"1": 10})

    async def test_manage_server_or_the_bot_owner_can_use_every_type(self):
        for user_id, manage_guild in ((5, True), (99, False), (99, True)):
            for kind in ("players", "worlds", "both"):
                with self.subTest(user_id=user_id, manage_guild=manage_guild, type=kind), \
                     patch("bot_app.commands.channel.worlds_permissions_available", return_value=True), \
                     patch("bot_app.commands.channel.configure_channel") as save, \
                     patch("bot_app.commands.channel.disable_channels") as disable:
                    options = [{"name": "type", "type": 3, "value": kind}]
                    await self.invoke("set", manage_guild=manage_guild, user_id=user_id, options=options)
                    save.assert_called_once_with(1, 40, kind)
                    await self.invoke("remove", manage_guild=manage_guild, user_id=user_id, options=options)
                    disable.assert_called_once_with(1, kind)

    async def test_owning_the_server_is_not_owning_the_bot(self):
        with self.assertRaises(commands.MissingPermissions):
            await self.invoke("set", manage_guild=False, user_id=7, guild_owner_id=7)

    async def test_bot_owner_still_needs_the_bot_to_reach_a_worlds_channel(self):
        with patch("bot_app.commands.channel.configure_channel") as save:
            ctx = await self.invoke("set", manage_guild=False, user_id=99,
                                    options=[{"name": "type", "type": 3, "value": "worlds"}])
        save.assert_not_called()
        self.assertEqual(ctx.respond.await_args.kwargs["embed"].description, WORLDS_PERMISSION_ERROR)

    async def test_direct_messages_still_get_the_server_reply(self):
        """Manage Server never applied in DMs, so nobody reaches the owner check there."""
        for name, callback in (("set", ChannelCommands.set_channel), ("remove", ChannelCommands.remove_channel)):
            ctx = SimpleNamespace(bot=Mock(is_owner=AsyncMock(return_value=False)), guild=None,
                                  author=SimpleNamespace(id=5), defer=AsyncMock(), respond=AsyncMock(),
                                  channel=SimpleNamespace(id=2, type=discord.ChannelType.private))
            with self.subTest(name=name), patch("bot_app.commands.channel.log_command"):
                self.assertTrue(await manage_server_or_bot_owner(ctx))
                ctx.bot.is_owner.assert_not_awaited()
                await callback.callback(ChannelCommands(), ctx)
                self.assertEqual(ctx.respond.await_args.kwargs["embed"].description,
                                 f"Use `/channel {name}` in a server.")

    async def test_only_channel_accepts_the_bot_owner_in_place_of_manage_server(self):
        self.group()
        registered = [command for parent in self.bot.pending_application_commands
                      for command in (parent, *getattr(parent, "subcommands", ()))]
        using = {command.qualified_name for command in registered
                 if manage_server_or_bot_owner in getattr(command, "checks", [])}
        self.assertEqual(using, {"channel set", "channel remove"})
        ctx = SimpleNamespace(bot=self.bot, author=SimpleNamespace(id=99), channel=SimpleNamespace(
            type=discord.ChannelType.text, permissions_for=lambda _: discord.Permissions.none()))
        [check] = WorldsChannelCommands.set_worlds_channel.checks
        with self.assertRaises(commands.MissingPermissions):
            await discord.utils.maybe_coroutine(check, ctx)

    async def test_channel_saved_by_the_old_command_is_used_then_removed(self):
        """The exact files /set-channel wrote keep working with no migration."""
        with temporary_state() as root:
            (root / "guilds.json").write_text(json.dumps({"1": 10}), encoding="utf-8")
            (root / "announcement_preferences.json").write_text(
                json.dumps({"1": {"matches": True}}), encoding="utf-8")
            saved = SimpleNamespace(id=10, guild=SimpleNamespace(id=1))
            bot = SimpleNamespace(get_guild=lambda _: SimpleNamespace(get_member=lambda _: object()),
                                  get_channel=lambda channel_id: saved if channel_id == 10 else None)

            async def routes():
                return await resolve_announcement_channels(
                    bot, {"player"}, configured=load_guild_channels(),
                    accounts={"u": Account("1", "player", "NA1", "Name#NA1")}, global_channel=saved)

            self.assertEqual(await routes(), [saved])
            ctx = await self.invoke("remove", manage_guild=True,
                                    options=[{"name": "type", "type": 3, "value": "both"}])
            ctx.defer.assert_awaited_once_with(ephemeral=True)
            self.assertEqual(ctx.respond.await_args.kwargs["embed"].description,
                             "Tracked player and Worlds posts disabled.")
            self.assertEqual(load_guild_channels(), {})
            self.assertEqual(await routes(), [])

    async def test_help_explains_both_subcommands(self):
        self.group()
        registered = SimpleNamespace(application_commands=self.bot.pending_application_commands)
        for typed in ("channel", "/channel set"):
            ctx = SimpleNamespace(respond=AsyncMock())
            with patch("bot_app.commands.help.log_command"):
                await HelpCommands.help.callback(HelpCommands(registered), ctx, typed)
            options = ctx.respond.await_args.kwargs["embed"].fields[-1].value
            self.assertIn("**`/channel set`**\n`channel` (optional)", options)
            self.assertIn("**`/channel remove`**\n`type` (optional)", options)

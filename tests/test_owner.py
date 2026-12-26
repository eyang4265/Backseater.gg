"""The /owner group: its shape, its owner check, and what is logged."""

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import discord
from discord.ext import commands

import main
from bot_app.commands import owner, register_all
from bot_app.commands.command_directory import is_owner_only, owner_only_commands, public_commands
from bot_app.commands.shared import GUILD_IDS, log_command

OWNER_ID = 99
OPTIONS = {
    "disabled": [], "help": [], "reload": [],
    "msg": [("message", True), ("channel", False)],
    "purge": [("number", True)],
}
VALUES = {"msg": [{"name": "message", "type": 3, "value": "private words"}],
          "purge": [{"name": "number", "type": 4, "value": 1}]}


class OwnerGroupTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        """Register every command on a bot that belongs to one person."""
        self.bot = discord.Bot(owner_id=OWNER_ID)
        register_all(self.bot)
        self.registered = SimpleNamespace(application_commands=list(self.bot.pending_application_commands))
        self.group = next(command for command in self.registered.application_commands if command.name == "owner")

    def context(self, name: str, user_id: int) -> SimpleNamespace:
        """An invocation as Discord sends it, before the subcommand is picked."""
        data = {"options": [{"name": name, "type": 1, "options": list(VALUES.get(name, []))}]}
        channel = SimpleNamespace(id=2, mention="#c", send=AsyncMock(), history=Mock())
        return SimpleNamespace(
            bot=self.bot, author=SimpleNamespace(id=user_id), guild=None, channel=channel,
            command=self.group, defer=AsyncMock(), respond=AsyncMock(), edit=AsyncMock(),
            interaction=SimpleNamespace(data=data), selected_options=data["options"])

    def test_owner_subcommands_register_with_current_options(self) -> None:
        payload = self.group.to_dict()
        self.assertEqual({part["name"]: [(o["name"], o.get("required", False)) for o in part["options"]]
                          for part in payload["options"]}, OPTIONS)
        self.assertEqual(self.group.guild_ids, GUILD_IDS)
        self.assertNotIn("default_member_permissions", payload)

    def test_it_is_listed_for_the_owner_and_nowhere_public(self) -> None:
        listed = [c.qualified_name for c in owner_only_commands(self.registered)]
        self.assertTrue(is_owner_only(self.group))
        self.assertNotIn(self.group, public_commands(self.registered, tft=False))
        for command in self.group.subcommands:
            self.assertTrue(is_owner_only(command))
            self.assertIn(f"owner {command.name}", listed)

    async def test_anyone_else_is_refused_privately_before_anything_happens(self) -> None:
        for name in OPTIONS:
            with self.subTest(name=name), \
                 patch.object(owner, "run_background", AsyncMock()) as background:
                ctx = self.context(name, 5)
                with self.assertRaises(commands.NotOwner) as refused:
                    await self.group.invoke(ctx)
                ctx.respond.assert_not_awaited()
                self.assertTrue(await main.handle_application_command_error(ctx, refused.exception))
                ctx.respond.assert_awaited_once()
                self.assertTrue(ctx.respond.await_args.kwargs["ephemeral"])
                for untouched in (background, ctx.defer, ctx.edit,
                                  ctx.channel.send, ctx.channel.history):
                    untouched.assert_not_called()

    async def test_each_subcommand_checks_the_owner_without_the_group(self) -> None:
        for command in self.group.subcommands:
            with self.subTest(name=command.name), self.assertRaises(commands.NotOwner):
                for check in command.checks:
                    await check(self.context(command.name, 5))

    async def test_msg_sends_the_text_and_confirms_privately(self) -> None:
        ctx = self.context("msg", OWNER_ID)
        await self.group.invoke(ctx)
        ctx.channel.send.assert_awaited_once_with("private words")
        self.assertTrue(ctx.respond.await_args.kwargs["ephemeral"])

    async def test_help_privately_lists_owner_commands_everywhere(self) -> None:
        cog = Mock(bot=self.registered)
        ctx = self.context("help", OWNER_ID)
        await owner.OwnerCommand.help.callback(cog, ctx)
        self.assertTrue(ctx.respond.await_args.kwargs["ephemeral"])
        embed = ctx.respond.await_args.kwargs["embed"]
        self.assertEqual(embed.title, "Owner Commands")
        self.assertEqual([field.name for field in embed.fields], ["Accounts", "Messages", "Debug", "Bot"])
        self.assertTrue(all(len(field.value) <= 1024 for field in embed.fields))
        lines = [line for field in embed.fields for line in field.value.split("\n")]
        # Every registered owner command once. A new one lands under "Other",
        # which fails the headings above until it is given a group.
        self.assertCountEqual([line.split("`")[1].lstrip("/") for line in lines],
                              [c.qualified_name for c in owner_only_commands(self.registered)])
        self.assertIn("**`/owner purge`** \u2014 Delete recent messages sent by the bot", lines)
        self.assertNotIn("(owner only)", "".join(lines))

    async def test_an_ungrouped_owner_command_is_still_listed(self) -> None:
        @discord.slash_command(name="brand-new", description="Something new (owner only)",
                               checks=[commands.is_owner().predicate])
        async def brand_new(ctx):
            pass

        registered = SimpleNamespace(application_commands=[brand_new])
        ctx = self.context("help", OWNER_ID)
        await owner.OwnerCommand.help.callback(Mock(bot=registered), ctx)
        [field] = ctx.respond.await_args.kwargs["embed"].fields
        self.assertEqual((field.name, field.value), ("Other", "**`/brand-new`** \u2014 Something new"))

    async def test_the_logging_hook_never_writes_the_message_text(self) -> None:
        """The hook runs while ``ctx.command`` is still the group."""
        with self.assertLogs("bot_app.commands.shared", level="INFO") as logs:
            log_command(self.context("msg", OWNER_ID))
        self.assertNotIn("private words", logs.output[0])
        self.assertIn("/owner msg by", logs.output[0])
        self.assertIn("message_length=13", logs.output[0])


if __name__ == "__main__":
    unittest.main()

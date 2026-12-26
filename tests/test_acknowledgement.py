"""Commands acknowledge Discord before any lookup that can outlast its three seconds."""

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import discord

from bot_app.commands import owner
from bot_app.commands.player import profile
from bot_app.players import Target

TARGET = Target("p", "NA1", "Player#NA1")


class AcknowledgeFirstTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.order = []
        self.ctx = SimpleNamespace(
            author=SimpleNamespace(id=1), channel=SimpleNamespace(id=2, mention="#c", send=self.step("work")),
            defer=self.step("defer"), respond=self.step("respond"))

    def step(self, name, result=None):
        return AsyncMock(side_effect=lambda *args, **kwargs: self.order.append(name) or result)

    async def test_profile_defers_before_looking_the_player_up(self):
        with patch.object(profile, "target_or_reply", self.step("work", TARGET)), \
             patch.object(profile, "_profile_reply", AsyncMock(return_value={"embed": discord.Embed()})), \
             patch("bot_app.commands.account_switch.switch_choices", return_value=[]):
            await profile.PlayerCommands.profile.callback(profile.PlayerCommands(Mock()), self.ctx, None, None)
        self.assertEqual(self.order, ["defer", "work", "respond"])
        self.assertEqual(self.ctx.defer.await_args.kwargs, {})

    async def test_msg_defers_before_sending(self):
        await owner.OwnerCommand.msg.callback(owner.OwnerCommand(Mock()), self.ctx, "hello", None)
        self.assertEqual(self.order, ["defer", "work", "respond"])

    async def test_riot_id_refresh_does_not_block_the_event_loop(self):
        result = SimpleNamespace(changed=[], failed=[], unchanged=2)
        for command in (owner.OwnerCommand.reload,):
            self.order.clear()
            with self.subTest(command=command.name), \
                 patch.object(owner, "run_background", self.step("work", result)) as background:
                await command.callback(owner.OwnerCommand(Mock()), self.ctx)
            self.assertEqual(self.order, ["defer", "work", "respond"])
            background.assert_awaited_once_with(owner.refresh_riot_ids)


if __name__ == "__main__":
    unittest.main()

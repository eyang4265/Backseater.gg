"""Which files and images account-dropdown posts are sent and edited with."""

import asyncio
import io
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import discord
from discord.webhook.async_ import handle_message_parameters

from bot_app.commands import account_switch
from bot_app.commands.shared import Target
from tests.test_account_switch import LinkedCase, click, context


def chart_reply(puuid):
    """Only Ann has a chart."""
    embed = discord.Embed(description=puuid)
    if puuid != "ann":
        return {"embed": embed}
    embed.set_image(url="attachment://lp.png")
    return {"embed": embed, "file": discord.File(io.BytesIO(b"png"), filename="lp.png")}


def sent_by_message_edit(options):
    """The JSON that Pycord sends for a real ``Message.edit`` of a post with an old file."""
    state = Mock(http=Mock(edit_message=AsyncMock(return_value={})), allowed_mentions=None)
    message = discord.Message(state=state, channel=Mock(id=1), data={
        "id": 2, "type": 0, "content": "", "edited_timestamp": None, "pinned": False,
        "mention_everyone": False, "tts": False, "embeds": [],
        "attachments": [{"id": 3, "filename": "spacer.png", "size": 1, "url": "u",
                         "proxy_url": "u"}],
    })
    with patch.object(discord.message, "Message"):
        asyncio.run(message.edit(**options))
    return state.http.edit_message.await_args.kwargs


class PostFileTests(LinkedCase):
    """Posts carry real charts and nothing else."""

    commands = ("profile", "match-history", "today", "lp-graph", "mastery")

    def setUp(self) -> None:
        """Draw every command with ``chart_reply``, without Riot."""
        super().setUp()

        async def draw(target, **_settings):
            """Draw the account shown."""
            return chart_reply(target.puuid)

        renderers = {name: draw for name in account_switch._RENDERERS}
        patcher = patch.dict(account_switch._RENDERERS, renderers)
        patcher.start()
        self.addCleanup(patcher.stop)

    def switch(self, command, puuid):
        """The click after another account is picked."""
        interaction = click(puuid)
        asyncio.run(account_switch._switch(interaction, command, {}, puuid))
        return interaction

    def test_new_posts_have_no_added_image(self) -> None:
        """With the dropdown, a reply without a chart is still sent without files."""
        for command in self.commands:
            with self.subTest(command=command):
                ctx = context()
                target = Target("alt", "EUW1", "Alt#EUW")
                asyncio.run(account_switch.send_player_reply(
                    ctx, command, target, chart_reply("alt"), {}))
                sent = ctx.respond.await_args.kwargs
                self.assertEqual(set(sent), {"embed", "view"})
                self.assertNotIn("image", sent["embed"].to_dict())

    def test_switching_removes_the_old_file(self) -> None:
        """An old chart or invisible image is dropped from the post itself."""
        for command in self.commands:
            with self.subTest(command=command):
                interaction = self.switch(command, "alt")
                interaction.edit_original_response.assert_not_awaited()
                options = interaction.message.edit.await_args.kwargs
                self.assertEqual(options["attachments"], [])
                options.pop("view")
                payload = sent_by_message_edit(options)
                self.assertEqual(payload["attachments"], [])
                self.assertNotIn("image", payload["embeds"][0])

    def test_switching_to_a_chart_leaves_only_the_chart(self) -> None:
        """The new file replaces whatever the post had."""
        interaction = self.switch("lp-graph", "ann")
        interaction.message.edit.assert_not_awaited()
        options = interaction.edit_original_response.await_args.kwargs
        payload = json.loads(handle_message_parameters(**options).multipart[0]["value"])
        self.assertEqual([item["filename"] for item in payload["attachments"]], ["lp.png"])
        self.assertEqual(payload["embeds"][0]["image"]["url"], "attachment://lp.png")

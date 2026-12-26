"""Announcement dropdowns keep working after a restart without loading every record."""

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import discord
from discord.ui.view import ViewStore

from bot_app import announce
from bot_app.announcement_models import (
    LiveGameAnnouncement, MatchAnnouncement, live_game_announcement_payload,
    match_announcement_payload,
)

from tests.support import patch_all

MATCH = {"metadata": {"matchId": "NA1_1"}, "info": {"queueId": 420, "participants": []}}


def match_state(match=MATCH, **changes):
    return {"kind": "match", "payload": match_announcement_payload(
        MatchAnnouncement("Summary", "Victory", match, {"a"}, **changes))}


def live_state(queue=440):
    return {"kind": "live_game", "payload": live_game_announcement_payload(
        LiveGameAnnouncement("Live", {"gameQueueConfigId": queue, "participants": []}, {"a"}))}


def click(message_id, choice, filename="damage.png"):
    message = SimpleNamespace(id=message_id, embeds=[discord.Embed(description="shown")],
                              attachments=[SimpleNamespace(filename=filename)])
    return SimpleNamespace(
        message=message, data={"values": [choice]},
        response=SimpleNamespace(defer=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()), edit_original_response=AsyncMock())


class SavedControlTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.store = ViewStore(Mock())
        bot = SimpleNamespace(add_view=lambda view, message_id=None: self.store.add_view(view, message_id))
        self.records = {}
        patcher = patch("bot_app.announce_views.load_embed_button_state", side_effect=self.records.get)
        self.load = patcher.start()
        self.addCleanup(patcher.stop)
        self.register = lambda: announce.register_persistent_embed_views(bot)

    async def dispatch(self, custom_id, *interactions):
        """Send clicks through Pycord's real lookup and wait for their tasks."""
        before = asyncio.all_tasks()
        for interaction in interactions:
            self.store.dispatch(discord.ComponentType.string_select.value, custom_id, interaction)
        await asyncio.gather(*(asyncio.all_tasks() - before))

    async def test_registration_reads_no_records(self):
        self.assertEqual(self.register(), 8)
        self.load.assert_not_called()

    async def test_every_control_is_answered_after_a_restart(self):
        self.register()
        tft = {"metadata": {"match_id": "T"}, "info": {"participants": []}}
        clash = {"metadata": {"matchId": "C"}, "info": {"queueId": 700, "participants": []}}
        self.records.update({1: match_state(), 2: match_state(tft, game_type="tft"),
                             3: match_state(clash, result_unavailable=True), 4: live_state()})
        cases = (
            ("embed:chart:select", 1, "goldEarned", announce.GoldView),
            ("embed:rating:chart:select", 1, "goldEarned", announce._MatchRatingView),
            ("embed:inventory:chart:select", 1, "goldEarned", announce._MatchInventoryView),
            ("embed:match:display", 1, "ranks", announce.GoldView),
            ("embed:match:display", 1, "ratings", announce._MatchRatingView),
            ("embed:match:display", 1, "inventory", announce._MatchInventoryView),
            ("embed:tft:match:display", 2, "traits", announce.MatchAnnouncementView),
            ("embed:live:display", 3, "solo_rank", discord.ui.View),
            ("embed:live:display", 4, "solo_rank", announce.LiveGameAnnouncementView),
        )
        embed = discord.Embed()
        with patch_all("_build_match_chart", ("announce_embeds", "announce_views"), AsyncMock(return_value=None)), \
                patch("bot_app.announce_views._fetch_match_timeline", AsyncMock(return_value=None)), \
                patch_all("build_announcement_embed", ("announce_views", "announce"), AsyncMock(return_value=(embed, None))), \
                patch_all("build_live_game_embed", ("announce_views", "announce"), AsyncMock(return_value=embed)):
            for custom_id, message_id, choice, expected in cases:
                with self.subTest(custom_id=custom_id, choice=choice):
                    interaction = click(message_id, choice)
                    await self.dispatch(custom_id, interaction)
                    interaction.response.defer.assert_awaited_once()
                    interaction.followup.send.assert_not_awaited()
                    view = interaction.edit_original_response.await_args.kwargs["view"]
                    self.assertIs(type(view), expected)

    async def test_acknowledges_before_reading_the_record(self):
        self.register()
        order = []
        self.load.side_effect = lambda _id: order.append("load")
        interaction = click(9, "goldEarned")
        interaction.response.defer.side_effect = lambda: order.append("defer")
        await self.dispatch("embed:chart:select", interaction)
        self.assertEqual(order, ["defer", "load"])
        self.assertTrue(interaction.followup.send.await_args.kwargs["ephemeral"])

    async def test_two_people_clicking_together_keep_their_own_choices(self):
        self.register()
        self.records.update({1: match_state(), 2: match_state()})
        first, second = click(1, "goldEarned"), click(2, "visionScore")
        with patch_all("_build_match_chart", ("announce_embeds", "announce_views"), AsyncMock(return_value=None)) as chart:
            await self.dispatch("embed:chart:select", first, second)
        self.assertEqual({call.args[1] for call in chart.await_args_list}, {"goldEarned", "visionScore"})

    async def test_display_change_keeps_the_chart_already_shown(self):
        self.register()
        self.records[1] = match_state()
        with patch_all("build_announcement_embed", ("announce_views", "announce"),
                          AsyncMock(return_value=(discord.Embed(), None))) as build:
            await self.dispatch("embed:match:display", click(1, "ranks", "goldEarned.png"))
        self.assertEqual(build.await_args.kwargs["active_field"], "goldEarned")

    async def test_a_new_posts_own_view_wins_over_the_saved_handler(self):
        self.register()
        view = announce.GoldView(MATCH)
        self.store.add_view(view, 5)
        with patch_all("_build_match_chart", ("announce_embeds", "announce_views"), AsyncMock(return_value=None)):
            await self.dispatch("embed:chart:select", click(5, "goldEarned"))
        self.load.assert_not_called()

    async def test_malformed_record_gets_a_message_instead_of_an_error(self):
        self.register()
        self.records[1] = {"kind": "match", "payload": []}
        interaction = click(1, "goldEarned")
        with self.assertLogs("bot_app.announce_views", "WARNING"):
            await self.dispatch("embed:chart:select", interaction)
        interaction.followup.send.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()

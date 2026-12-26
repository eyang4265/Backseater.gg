"""Announcement fan-out renders once and creates one-use attachments."""

import io
import unittest
from unittest.mock import AsyncMock, Mock, patch

import discord

from bot_app.announce import MatchAnnouncement, publish

from tests.support import patch_all, temporary_state


class PublishTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        """Give each test its own delivery ledger."""
        state = temporary_state()
        state.__enter__()
        self.addCleanup(state.__exit__, None, None, None)

    async def test_embed_is_built_once_and_files_are_distinct(self) -> None:
        """Verify that embed is built once and files are distinct."""
        channels = [Mock(id=1, send=AsyncMock(return_value=Mock(id=9))), Mock(id=2, send=AsyncMock(return_value=Mock(id=9)))]
        announcement = MatchAnnouncement("text", "Victory", {"info": {}}, {"p1"})
        chart = discord.File(io.BytesIO(b"png"), filename="damage.png")
        build = AsyncMock(return_value=(discord.Embed(title="match"), chart))
        with (
            patch("bot_app.daily_summary.record_announcement") as journal,
            patch("bot_app.announce.load_guild_channels", return_value={}),
            patch_all("load_accounts", ("announce_formatting", "announce"), return_value={}),
            patch("bot_app.announce.resolve_announcement_channel", return_value=None),
            patch(
                "bot_app.announce.resolve_announcement_channels", return_value=channels
            ),
            patch_all("build_announcement_embed", ("announce_views", "announce"), build),
        ):
            await publish(Mock(), [announcement])

        self.assertEqual(journal.call_count, 2)
        self.assertEqual([call.args[0] for call in journal.call_args_list], [1, 2])
        build.assert_awaited_once_with(announcement)
        files = [channel.send.await_args.kwargs["file"] for channel in channels]
        self.assertIsNot(files[0], files[1])
        self.assertEqual(files[0].filename, files[1].filename)

    async def test_zero_channels_is_warned_and_not_rendered(self) -> None:
        """Verify that zero channels is warned and not rendered."""
        build = AsyncMock()
        with (
            patch("bot_app.announce.load_guild_channels", return_value={}),
            patch_all("load_accounts", ("announce_formatting", "announce"), return_value={}),
            patch("bot_app.announce.resolve_announcement_channel", return_value=None),
            patch("bot_app.announce.resolve_announcement_channels", return_value=[]),
            patch_all("build_announcement_embed", ("announce_views", "announce"), build),
            self.assertLogs("bot_app.announce", level="WARNING") as logs,
        ):
            await publish(
                Mock(), [MatchAnnouncement("text", "Victory", {"info": {}}, {"p1"})]
            )
        build.assert_not_awaited()
        self.assertTrue(any("zero channels" in message for message in logs.output))

    async def test_only_aram_results_expire_after_one_hour(self) -> None:
        """ARAM/Mayhem expire; both Clash queues retain real and unavailable results."""
        for queue, game_type, unavailable, expires in (
            (450, "lol", False, True), (720, "lol", False, False),
            (2400, "lol", True, True), (420, "lol", False, False),
            (700, "lol", True, False), (700, "lol", False, False),
            (720, "lol", True, False), (450, "tft", False, False),
        ):
            with self.subTest(queue=queue, game_type=game_type):
                channels = [Mock(id=1, send=AsyncMock(return_value=Mock(id=9))), Mock(id=2, send=AsyncMock(return_value=Mock(id=9)))]
                announcement = MatchAnnouncement(
                    "finished", None, {"info": {"queueId": queue}}, {"p1"},
                    game_type=game_type, result_unavailable=unavailable,
                )
                with (
                    patch("bot_app.daily_summary.record_announcement"),
                    patch("bot_app.announce.load_guild_channels", return_value={}),
                    patch_all("load_accounts", ("announce_formatting", "announce"), return_value={}),
                    patch_all("load_tft_accounts", ("announce_tft", "announce"), return_value={}),
                    patch("bot_app.announce.resolve_announcement_channel", return_value=None),
                    patch("bot_app.announce.resolve_announcement_channels", return_value=channels),
                    patch_all("build_announcement_embed", ("announce_views", "announce"), AsyncMock(return_value=(discord.Embed(), None))),
                    patch("bot_app.announce.remember_match_view_state", AsyncMock()),
                ):
                    await publish(Mock(), [announcement])
                for channel in channels:
                    options = channel.send.await_args.kwargs
                    if expires:
                        self.assertEqual(options["delete_after"], 3600)
                    else:
                        self.assertNotIn("delete_after", options)

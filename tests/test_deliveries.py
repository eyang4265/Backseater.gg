"""Match posts survive crashes and failures without being posted twice."""

import asyncio
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch

import aiohttp
import discord

from bot_app import announce, deliveries, store, tracker
from bot_app.announce import MatchAnnouncement, publish
from bot_app.store import PlayerState

from tests.support import patch_all, temporary_state


def post(match_id="NA1_1", **changes):
    return MatchAnnouncement(
        "Summary", "Victory", {"metadata": {"matchId": match_id}, "info": {"queueId": 420}},
        {"p1"}, lp_changes={"p1": "+20 LP"}, **changes)


def http_error(kind, status):
    return kind(Mock(status=status, reason="test"), "test")


class DeliveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        state = temporary_state()
        state.__enter__()
        self.addCleanup(state.__exit__, None, None, None)
        self.now = time.time()
        self.first = Mock(id=1, send=AsyncMock(return_value=Mock(id=11)))
        self.second = Mock(id=2, send=AsyncMock(return_value=Mock(id=22)))
        self.channels = AsyncMock(return_value=[self.first, self.second])
        self.build = AsyncMock(side_effect=lambda _post: (discord.Embed(title="match"), None))
        self.journal = Mock()
        self.remember = AsyncMock()
        for target, new in (
            ("bot_app.announce.resolve_announcement_channel", AsyncMock(return_value=None)),
            ("bot_app.announce.resolve_announcement_channels", self.channels),
            ("bot_app.announce.build_announcement_embed", self.build),
            ("bot_app.announce.remember_match_view_state", self.remember),
            ("bot_app.announce._REPEAT_SEND_SECONDS", 0),
            ("bot_app.daily_summary.record_announcement", self.journal),
            ("bot_app.deliveries.time.time", lambda: self.now),
        ):
            patcher = patch(target, new)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def resume(self):
        """Act like the next poll after a restart: only saved posts are known."""
        await publish(Mock(), deliveries.unfinished())

    def statuses(self, key="lol:NA1_1"):
        with deliveries._database() as db:
            return dict(db.execute("SELECT channel_id, status FROM deliveries WHERE key = ?", (key,)))

    async def test_success_posts_once_and_drops_the_saved_match(self):
        await publish(Mock(), [post()])
        self.assertEqual(self.statuses(), {1: "done", 2: "done"})
        await publish(Mock(), [post()])
        await self.resume()
        self.first.send.assert_awaited_once()
        self.second.send.assert_awaited_once()
        with deliveries._database() as db:
            self.assertIsNone(db.execute("SELECT payload FROM pending_announcements").fetchone()[0])

    async def test_crash_after_saving_still_posts_the_same_content(self):
        deliveries.queue([post()])
        self.assertEqual(deliveries.unfinished(), [post()])
        await self.resume()
        self.assertEqual(self.build.await_args.args[0], post())
        self.first.send.assert_awaited_once()

    async def test_one_failed_channel_is_retried_without_repeating_the_other(self):
        self.second.send.side_effect = [http_error(discord.HTTPException, 429), Mock(id=22)]
        await publish(Mock(), [post()])
        self.assertEqual(self.statuses(), {1: "done", 2: "pending"})
        await self.resume()
        self.assertEqual(self.second.send.await_count, 1)
        self.now += 300
        await self.resume()
        self.assertEqual(self.statuses(), {1: "done", 2: "done"})
        self.first.send.assert_awaited_once()

    async def test_no_connection_is_a_clear_failure_and_is_retried_later(self):
        error = aiohttp.ClientConnectorError(Mock(), OSError("unreachable"))
        self.first.send.side_effect = [error, Mock(id=11)]
        await publish(Mock(), [post()])
        self.assertEqual(self.statuses()[1], "pending")
        self.now += 300
        await self.resume()
        self.assertEqual(self.statuses()[1], "done")

    async def test_clear_failure_after_an_uncertain_send_does_not_reopen_it(self):
        self.first.send.side_effect = [OSError(), http_error(discord.HTTPException, 429)]
        await publish(Mock(), [post()])
        self.assertEqual(self.statuses()[1], "sending")
        self.now += 300
        await self.resume()
        self.assertEqual(self.statuses()[1], "unknown")
        self.assertEqual(self.first.send.await_count, 2)

    async def test_a_refused_channel_is_not_retried(self):
        self.first.send.side_effect = http_error(discord.Forbidden, 403)
        await publish(Mock(), [post()])
        self.now += 3600
        await self.resume()
        self.assertEqual(self.statuses(), {1: "failed", 2: "done"})
        self.first.send.assert_awaited_once()

    async def test_uncertain_send_repeats_once_with_the_same_enforced_nonce(self):
        self.first.send.side_effect = [aiohttp.ServerDisconnectedError(), Mock(id=11)]
        await publish(Mock(), [post()])
        calls = [call.kwargs for call in self.first.send.await_args_list]
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["nonce"], calls[1]["nonce"])
        self.assertTrue(all(call["enforce_nonce"] for call in calls))
        self.assertLessEqual(len(calls[0]["nonce"]), 25)
        self.assertNotEqual(calls[0]["nonce"], self.second.send.await_args.kwargs["nonce"])
        self.assertEqual(self.statuses()[1], "done")

    async def test_unknown_result_is_never_repeated_after_the_window(self):
        for error in (http_error(discord.DiscordServerError, 503), asyncio.TimeoutError(), OSError()):
            with self.subTest(error=type(error).__name__):
                key = f"NA1_{type(error).__name__}"
                self.first.send.reset_mock()
                self.first.send.side_effect = error
                await publish(Mock(), [post(key)])
                self.assertEqual(self.first.send.await_count, 2)
                self.now += 121
                self.first.send.side_effect = None
                await self.resume()
                self.now += 86400
                await self.resume()
                self.assertEqual(self.first.send.await_count, 2)
                self.assertEqual(self.statuses(f"lol:{key}"), {1: "unknown", 2: "done"})

    async def test_crash_during_send_resumes_only_inside_the_window(self):
        for delay, sends in ((60, 2), (121, 1)):
            with self.subTest(delay=delay):
                match_id = f"NA1_{delay}"
                self.first.send.reset_mock()
                self.first.send.side_effect = asyncio.CancelledError()
                with self.assertRaises(asyncio.CancelledError):
                    await publish(Mock(), [post(match_id)])
                self.first.send.side_effect = None
                self.now += delay
                await self.resume()
                self.assertEqual(self.first.send.await_count, sends)
                self.assertEqual(self.statuses(f"lol:{match_id}")[2], "done")

    async def test_failed_follow_up_never_posts_again_and_does_not_block_the_other_step(self):
        self.journal.side_effect = [OSError("disk"), None, None]
        await publish(Mock(), [post()])
        self.assertEqual(self.remember.await_count, 2)
        self.assertEqual(self.statuses(), {1: "sent", 2: "done"})
        self.now += 300
        await self.resume()
        self.assertEqual(self.statuses(), {1: "done", 2: "done"})
        self.assertEqual(self.remember.await_args.args[0].id, 11)
        self.first.send.assert_awaited_once()

    async def test_render_failure_is_retried_then_abandoned(self):
        self.build.side_effect = RuntimeError("chart")
        await publish(Mock(), [post()])
        for _ in range(8):
            self.now += 3600
            await self.resume()
        self.assertEqual(self.build.await_count, deliveries.MAX_ATTEMPTS)
        self.assertEqual(self.statuses(), {1: "failed", 2: "failed"})
        self.first.send.assert_not_awaited()

    async def test_a_ledger_failure_before_sending_prevents_the_send(self):
        with patch("bot_app.deliveries.start", side_effect=OSError("disk full")):
            await publish(Mock(), [post()])
        self.first.send.assert_not_awaited()
        await self.resume()
        self.first.send.assert_awaited_once()

    async def test_zero_channels_finishes_the_post(self):
        self.channels.return_value = []
        await publish(Mock(), [post()])
        self.assertEqual(deliveries.unfinished(), [])


class CollectorOrderTests(unittest.TestCase):
    def test_empty_ledger_starts_with_nothing_to_post(self):
        with temporary_state():
            store.remember_processed_match_ids(["NA1_1", "NA1_2"])
            self.assertEqual(deliveries.unfinished(), [])

    def test_match_is_not_marked_as_handled_when_its_post_cannot_be_saved(self):
        account = store.Account("1", "p1", "NA1", "Player#NA1")
        poll = tracker._AccountPoll(account, PlayerState())
        poll.new_match_ids.append("NA1_9")
        match = {"metadata": {"matchId": "NA1_9"},
                 "info": {"queueId": 400, "participants": [{"puuid": "p1"}]}}
        with temporary_state(), patch_all("load_accounts", ("tracker_ranks", "tracker_league"), return_value={"1": account}), \
                patch("bot_app.tracker_league._poll_accounts", return_value=[poll]), \
                patch("bot_app.tracker_league._fetch_matches", return_value={"NA1_9": match}), \
                patch_all("format_match", ("tracker_league", "tracker_tft"), return_value=post("NA1_9")):
            with patch.object(deliveries, "queue", side_effect=OSError("disk full")), \
                    self.assertRaises(OSError):
                tracker.collect_new_matches()
            self.assertNotIn("NA1_9", store.load_processed_match_ids())
            tracker.collect_new_matches()
            self.assertIn("NA1_9", store.load_processed_match_ids())
            self.assertEqual(deliveries.unfinished(), [post("NA1_9")])


if __name__ == "__main__":
    unittest.main()

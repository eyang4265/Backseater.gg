"""``/owner-debug`` deletes replies to the owner's own commands and nothing else."""

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import discord
from discord.ext.commands import NotOwner

from bot_app import owner_debug
from bot_app.commands import register_all
from bot_app.commands.command_directory import is_owner_only, owner_only_commands, public_commands
from bot_app.commands.owner import OwnerCommand
from bot_app.commands.owner_debug import OwnerDebugCommand
from main import handle_application_command_error

BOT, OWNER, OTHER, CHANNEL, THREAD = 900, 1, 2, 50, 51
MINUTE = 60_000
T0 = 1_800_000_000_000


def snowflake(ms, sequence=0):
    """A Discord ID created at a given time."""
    return ((ms - 1_420_070_400_000) << 22) + sequence


def http_error(kind, status):
    """A Discord HTTP failure."""
    return kind(Mock(status=status, reason="x"), "x")


class OwnerDebugTests(unittest.IsolatedAsyncioTestCase):
    """Drive the real Pycord message parser and event dispatch against a fake Discord."""

    async def asyncSetUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "owner_debug.json"
        for target, value in (("STATE_PATH", self.path), ("SETTLE_SECONDS", 0)):
            patcher = patch.object(owner_debug, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        # Saving inline lets every test settle without waiting on real time.
        patcher = patch.object(asyncio, "to_thread", AsyncMock(side_effect=lambda work: work()))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.now = T0
        self.sequence = 0
        self.discord = {}  # Message ID to its payload, for every message that exists.
        self.deletes = []
        self.errors = {}  # Message ID to the error raised when it is deleted.
        self.sent = []  # (channel, text, deletes made before it)
        self.send_error = None
        self.sleepers = []
        self.boot()

    async def asyncTearDown(self):
        for bot in self.bots:
            for timer in bot.cog.sessions._timers.values():
                timer.cancel()
        await asyncio.sleep(0)

    bots = ()

    def boot(self):
        """Start a bot process; earlier ones stop, as in a restart."""
        for old in self.bots:
            for timer in old.cog.sessions._timers.values():
                timer.cancel()
        self.sleepers.clear()
        bot = discord.Bot(owner_id=OWNER, intents=discord.Intents.default())
        self.addAsyncCleanup(bot.close)
        bot._connection.user = SimpleNamespace(id=BOT)
        bot.http.get_message = self.get_message
        bot.http.delete_message = self.delete_message
        bot.http.send_message = self.send_message
        cog = OwnerDebugCommand(bot)
        cog.sessions = owner_debug.OwnerDebug(bot, now_ms=lambda: self.now, sleep=self.sleep)
        bot.add_cog(cog)
        self.bots = (*self.bots, SimpleNamespace(cog=cog))
        self.bot, self.cog, self.sessions = bot, cog, cog.sessions

    async def get_message(self, channel_id, message_id):
        found = self.discord.get(message_id)
        if found is None or int(found["channel_id"]) != channel_id:
            raise http_error(discord.NotFound, 404)
        return found

    async def delete_message(self, channel_id, message_id, *, reason=None):
        await asyncio.sleep(0)
        if message_id in self.errors:
            raise self.errors[message_id]
        if self.discord.pop(message_id, None) is None:
            raise http_error(discord.NotFound, 404)
        self.deletes.append(message_id)

    async def send_message(self, channel_id, content, **_kwargs):
        if self.send_error is not None:
            raise self.send_error
        self.sent.append((channel_id, content, len(self.deletes)))
        return {
            "id": str(self.next_id()), "channel_id": str(channel_id), "type": 0, "content": content,
            "author": {"id": str(BOT), "username": "x", "discriminator": "0", "avatar": None},
            "attachments": [], "embeds": [], "edited_timestamp": None, "pinned": False,
            "mention_everyone": False, "tts": False, "mentions": [], "mention_roles": [],
            "timestamp": "2027-01-15T08:00:00+00:00",
        }

    async def sleep(self, seconds):
        """Wait until the test moves the clock."""
        if not seconds:
            return
        wake = asyncio.Event()
        self.sleepers.append((self.now + seconds * 1000, wake))
        await wake.wait()

    async def settle(self):
        """Let event handlers and timers run until they have nothing left to do."""
        for _ in range(60):
            await asyncio.sleep(0)

    async def pass_time(self, ms):
        self.now += ms
        for sleeper in list(self.sleepers):
            if sleeper[0] <= self.now:
                self.sleepers.remove(sleeper)
                sleeper[1].set()
        await self.settle()

    def next_id(self):
        self.sequence += 1
        return snowflake(self.now, self.sequence)

    def context(self, user=OWNER, *, kind=1, channel=CHANNEL):
        """An invocation as Pycord hands it over."""
        interaction = SimpleNamespace(id=self.next_id(), user=SimpleNamespace(id=user), data={"type": kind},
                                      channel_id=channel)
        return SimpleNamespace(interaction=interaction, author=interaction.user, channel="c",
                               defer=AsyncMock(), respond=AsyncMock())

    async def post(self, command_id=None, *, user=OWNER, author=BOT, channel=CHANNEL, **extra):
        """Deliver one new message through Pycord's own gateway parser."""
        message_id = self.next_id()
        payload = {
            "id": str(message_id), "channel_id": str(channel), "type": 0, "content": "",
            "author": {"id": str(author), "username": "x", "discriminator": "0", "avatar": None},
            "attachments": [], "embeds": [], "edited_timestamp": None, "pinned": False,
            "mention_everyone": False, "tts": False, "mentions": [], "mention_roles": [],
            "timestamp": "2027-01-15T08:00:00+00:00",
        }
        if command_id is not None:
            payload["interaction_metadata"] = {
                "id": str(command_id), "type": 2, "authorizing_integration_owners": {},
                "user": {"id": str(user), "username": "x", "discriminator": "0", "avatar": None},
                **extra,
            }
        self.discord[message_id] = payload
        self.bot._connection.parse_message_create(payload)
        await self.settle()
        return message_id

    async def command(self, user=OWNER, *, replies=1, finish=True, channel=CHANNEL, kind=1):
        """Run a slash command that posts public replies; returns its context and their IDs."""
        ctx = self.context(user, kind=kind, channel=channel)
        self.bot.dispatch("application_command", ctx)
        posted = [await self.post(ctx.interaction.id, user=user, channel=channel) for _ in range(replies)]
        if finish:
            self.bot.dispatch("application_command_completion", ctx)
        await self.settle()
        return ctx, posted

    async def run_debug(self, name, channel=CHANNEL):
        """Run /owner-debug start or end; returns its reply text and whether it was private."""
        ctx = self.context(channel=channel)
        self.bot.dispatch("application_command", ctx)
        await getattr(OwnerDebugCommand, name).callback(self.cog, ctx)
        call = ctx.respond.await_args
        private = call.kwargs.get("ephemeral", False)
        self.reply = None if private else await self.post(ctx.interaction.id, channel=channel)
        self.bot.dispatch("application_command_completion", ctx)
        await self.settle()
        return call.kwargs["embed"].description, private

    async def test_end_deletes_every_reply_in_the_start_channel_only(self):
        text, private = await self.run_debug("start")
        self.assertIn("1 hour", text)
        self.assertFalse(private)
        start = self.reply
        _, first = await self.command(replies=3)
        _, second = await self.command(channel=THREAD)
        text, private = await self.run_debug("end", channel=THREAD)
        self.assertTrue(private)
        self.assertEqual(text, "Deleted: 4\nFailed: 0")
        self.assertEqual(self.deletes, [start, *first])
        self.assertEqual(set(self.discord), set(second))
        self.assertEqual(self.sent, [])

    async def test_everything_else_survives(self):
        before, _ = await self.command(replies=0, finish=False)
        kept = (await self.command())[1]
        await self.run_debug("start")
        kept.append(await self.post(before.interaction.id))  # Sent before start, answered after.
        kept.append(await self.post())  # Automatic match, live-game, and recap posts have no record.
        kept.append(await self.post(author=OWNER))  # The owner's ordinary message.
        kept.append(await self.post(author=OTHER))
        kept += (await self.command(OTHER))[1]
        kept += (await self.command(kind=3))[1]  # A right-click command, not a slash command.
        owned, gone = await self.command()
        command_id = owned.interaction.id
        kept.append(await self.post(command_id, type=3, interacted_message_id=str(gone[0])))
        kept.append(await self.post(self.next_id(), type=3, interacted_message_id=str(kept[2])))
        kept.append(await self.post(command_id, user=OTHER))
        kept.append(await self.post(command_id, author=OTHER))
        kept.append(await self.post(self.next_id()))  # A command the bot never saw arrive.
        await self.run_debug("end")
        kept += (await self.command())[1]
        await self.pass_time(120 * MINUTE)
        self.assertEqual(set(self.discord), set(kept))
        self.assertIn(gone[0], self.deletes)

    async def test_a_reply_is_checked_again_when_it_is_deleted(self):
        await self.run_debug("start")
        ids = [(await self.command())[1][0] for _ in range(4)]
        self.discord[ids[0]].pop("interaction_metadata")
        self.discord[ids[1]]["interaction_metadata"]["user"]["id"] = str(OTHER)
        self.discord[ids[2]]["author"]["id"] = str(OTHER)
        self.discord[ids[3]]["interaction_metadata"]["id"] = str(self.next_id())
        text, _ = await self.run_debug("end")
        self.assertEqual(text, "Deleted: 1\nFailed: 4 (4 not confirmed as yours)")
        self.assertEqual(set(self.discord), set(ids))

    async def test_no_session_is_private_and_already_running_is_covered(self):
        self.assertEqual(await self.run_debug("end"), ("No debug session is running.", True))
        await self.run_debug("start")
        session = self.sessions.active
        await self.pass_time(10 * MINUTE)
        self.assertEqual(await self.run_debug("start"), ("A debug session is already running.", False))
        self.assertIs(self.sessions.active, session)
        self.assertEqual(session.expires_ms, T0 + 60 * MINUTE)

    def private_for(self, user=OWNER):
        """What an owner-only command sent right now would choose."""
        ctx = self.context(user)
        ctx.bot = self.bot
        return owner_debug.owner_reply_private(ctx)

    async def test_owner_replies_are_public_only_while_a_session_is_open(self):
        self.assertTrue(self.private_for())
        await self.run_debug("start")
        self.assertFalse(self.private_for())
        self.assertTrue(self.private_for(OTHER))
        await self.run_debug("end")
        self.assertTrue(self.private_for())
        await self.run_debug("start")
        self.now += 60 * MINUTE  # Past the limit, even before the timer has run.
        self.assertTrue(self.private_for())

    async def test_public_owner_replies_are_cleaned_up(self):
        await self.run_debug("start")
        ctx = self.context()
        ctx.bot = self.bot
        self.bot.dispatch("application_command", ctx)
        await OwnerCommand(self.bot).help.callback(OwnerCommand(self.bot), ctx)
        self.assertIs(ctx.respond.await_args.kwargs["ephemeral"], False)
        reply = await self.post(ctx.interaction.id)
        self.bot.dispatch("application_command_completion", ctx)
        await self.settle()
        await self.run_debug("end")
        self.assertIn(reply, self.deletes)

    async def test_refusals_stay_private_during_a_session(self):
        await self.run_debug("start")
        refused = SimpleNamespace(respond=AsyncMock())
        self.assertTrue(await handle_application_command_error(refused, NotOwner()))
        self.assertIs(refused.respond.await_args.kwargs["ephemeral"], True)

    async def test_purge_leaves_its_own_public_reply(self):
        ctx = self.context()
        ctx.edit = AsyncMock()
        own = SimpleNamespace(author=SimpleNamespace(id=BOT), delete=AsyncMock(),
                              interaction_metadata=SimpleNamespace(id=ctx.interaction.id))
        older = SimpleNamespace(author=SimpleNamespace(id=BOT), delete=AsyncMock(), interaction_metadata=None)

        async def history(**_kwargs):
            for message in (own, older):
                yield message

        ctx.channel = SimpleNamespace(id=CHANNEL, history=history)
        await OwnerCommand(self.bot).purge.callback(OwnerCommand(self.bot), ctx, 1)
        own.delete.assert_not_awaited()
        older.delete.assert_awaited_once()

    def test_long_ids_are_hidden_from_public_errors(self):
        text = f"GET https://x.test/by-puuid/{'a_-9' * 20} returned HTTP 400"
        self.assertEqual(owner_debug.hide_ids(text), "GET https://x.test/by-puuid/[hidden] returned HTTP 400")

    async def test_only_the_owner_can_use_it(self):
        bot = Mock(is_owner=AsyncMock(return_value=False))
        group = OwnerDebugCommand.owner_debug
        self.assertEqual([part.name for part in group.subcommands], ["start", "end"])
        for part in (group, *group.subcommands):
            self.assertTrue(is_owner_only(part))
            for check in part.checks:
                with self.assertRaises(NotOwner):
                    await check(SimpleNamespace(bot=bot, author=None))
        registered = discord.Bot()
        self.addAsyncCleanup(registered.close)
        register_all(registered)
        tree = SimpleNamespace(application_commands=list(registered.pending_application_commands))
        names = [part.qualified_name for part in owner_only_commands(tree)]
        self.assertIn("owner-debug start", names)
        self.assertIn("owner-debug end", names)
        self.assertNotIn("owner-debug", [c.qualified_name for c in public_commands(tree, tft=False)])

    async def test_it_times_out_after_an_hour_and_says_so_once_after_cleaning(self):
        await self.run_debug("start")
        await self.command()
        await self.pass_time(59 * MINUTE)
        self.assertEqual(self.deletes, [])
        await self.command()
        with self.assertLogs("bot_app.owner_debug", "INFO") as logs:
            await self.pass_time(MINUTE)
        self.assertIn("Deleted: 3", logs.output[0])
        self.assertEqual(self.discord, {})
        self.assertEqual(self.sent, [(CHANNEL, "Debug over.", 3)])
        self.boot()
        self.bot.dispatch("ready")
        await self.pass_time(60 * MINUTE)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual((await self.run_debug("end"))[0], "No debug session is running.")

    async def test_restart_before_the_hour_keeps_the_remaining_time(self):
        await self.run_debug("start")
        await self.command()
        await self.pass_time(20 * MINUTE)
        self.boot()
        self.bot.dispatch("ready")
        await self.settle()
        await self.command()
        await self.pass_time(39 * MINUTE)
        self.assertEqual(self.deletes, [])
        await self.pass_time(MINUTE)
        self.assertEqual(len(self.deletes), 3)

    async def test_restart_after_the_hour_cleans_up_once_ready(self):
        await self.run_debug("start")
        await self.command()
        self.boot()
        await self.pass_time(90 * MINUTE)
        self.assertEqual(self.deletes, [])
        self.bot.dispatch("ready")
        await self.settle()
        self.assertEqual(len(self.deletes), 2)
        self.assertEqual(self.sent, [(CHANNEL, "Debug over.", 2)])

    async def test_a_channel_that_is_gone_or_closed_to_the_bot_is_logged_and_not_retried(self):
        for error in (http_error(discord.NotFound, 404), http_error(discord.Forbidden, 403)):
            with self.subTest(status=error.status):
                self.send_error = error
                await self.run_debug("start")
                with self.assertLogs("bot_app.owner_debug", "WARNING"):
                    await self.pass_time(60 * MINUTE)
                self.send_error = None
                self.boot()
                self.bot.dispatch("ready")
                await self.settle()
                self.assertEqual(self.sent, [])

    async def test_replies_elsewhere_stay_private_or_stay_put(self):
        await self.run_debug("start")
        ctx = self.context(channel=THREAD)
        ctx.bot = self.bot
        self.assertTrue(owner_debug.owner_reply_private(ctx))
        _, elsewhere = await self.command(channel=THREAD)
        await self.pass_time(60 * MINUTE)
        self.assertEqual(set(self.discord), set(elsewhere))

    def old_session(self, *replies):
        """Write an open session as it was saved before channels were recorded."""
        start = snowflake(self.now, 1)
        messages = {}
        for offset, (channel, command) in enumerate(replies, 10):
            message_id = snowflake(self.now, offset)
            command_id = start + command
            messages[str(message_id)] = [channel, command_id]
            self.discord[message_id] = {
                "id": str(message_id), "channel_id": str(channel), "type": 0, "content": "",
                "author": {"id": str(BOT), "username": "x", "discriminator": "0", "avatar": None},
                "attachments": [], "embeds": [], "edited_timestamp": None, "pinned": False,
                "mention_everyone": False, "tts": False, "mentions": [], "mention_roles": [],
                "timestamp": "2027-01-15T08:00:00+00:00",
                "interaction_metadata": {
                    "id": str(command_id), "type": 2, "authorizing_integration_owners": {},
                    "user": {"id": str(OWNER), "username": "x", "discriminator": "0", "avatar": None}},
            }
        self.path.write_text(json.dumps([{
            "id": start, "owner_id": OWNER, "started_ms": self.now, "closed_ms": None,
            "commands": {str(start): 1, str(start + 1): 1}, "messages": messages}]))
        self.boot()
        return list(self.discord)

    async def test_an_older_open_session_takes_the_start_replys_channel(self):
        _, other = self.old_session((CHANNEL, 0), (THREAD, 1))
        self.bot.dispatch("ready")
        await self.pass_time(60 * MINUTE)
        self.assertEqual(list(self.discord), [other])
        self.assertEqual(self.sent, [(CHANNEL, "Debug over.", 1)])

    async def test_an_older_session_with_no_known_channel_ends_without_deleting(self):
        kept = self.old_session((THREAD, 1))
        text, _ = await self.run_debug("end")
        self.assertEqual(text.splitlines()[0], "Deleted: 0")
        self.assertEqual(list(self.discord), kept)
        self.assertEqual(self.sent, [])

    async def test_restart_during_cleanup_finishes_it(self):
        await self.run_debug("start")
        _, replies = await self.command()
        self.errors[replies[0]] = http_error(discord.HTTPException, 500)
        with self.assertLogs("bot_app.owner_debug", "WARNING"):
            await self.run_debug("end")
        self.errors.clear()
        self.boot()
        self.bot.dispatch("ready")
        await self.settle()
        self.assertEqual(self.discord, {})

    async def test_reconnects_do_not_add_timers(self):
        await self.run_debug("start")
        timer = self.sessions._timers[self.sessions.active.id]
        for _ in range(3):
            self.bot.dispatch("ready")
            await self.settle()
        self.assertEqual(list(self.sessions._timers.values()), [timer])
        self.assertEqual(len(self.sleepers), 1)

    async def test_end_and_timeout_never_both_clean_up(self):
        for end_first in (True, False):
            with self.subTest(end_first=end_first):
                await self.run_debug("start")
                await self.command()
                self.deletes.clear()
                session = self.sessions.active
                calls = [self.sessions.end(self.next_id()), self.sessions.finish(session.id)]
                results = await asyncio.gather(*(calls if end_first else reversed(calls)))
                self.assertIsNotNone(results[0])
                self.assertIsNone(results[1])
                self.assertEqual(len(self.deletes), 2)
                await self.pass_time(60 * MINUTE)
                self.assertEqual(len(self.deletes), 2)

    async def test_an_old_timer_cannot_end_a_newer_session(self):
        await self.run_debug("start")
        old = self.sessions.active
        await self.pass_time(30 * MINUTE)
        await self.run_debug("end")
        await self.run_debug("start")
        new = self.sessions.active
        _, replies = await self.command()
        self.assertIsNone(await self.sessions.finish(old.id))
        await self.pass_time(45 * MINUTE)  # Past the old session's hour, inside the new one's.
        self.assertIs(self.sessions.active, new)
        self.assertIn(replies[0], self.discord)
        await self.pass_time(15 * MINUTE)
        self.assertNotIn(replies[0], self.discord)

    async def test_a_command_still_running_at_end_is_cleaned_up_when_it_finishes(self):
        for event, args in (("application_command_completion", ()), ("application_command_error", (Exception(),))):
            with self.subTest(event=event):
                await self.run_debug("start")
                ctx, [deferred] = await self.command(finish=False)
                text, _ = await self.run_debug("end")
                self.assertIn("Still running: 1", text)
                self.assertIn(deferred, self.discord)  # Deleting it now would break the command.
                extra = await self.post(ctx.interaction.id)
                self.bot.dispatch(event, ctx, *args)
                await self.settle()
                self.assertFalse({deferred, extra} & set(self.discord))
                late = await self.post(ctx.interaction.id)
                self.assertNotIn(late, self.discord)

    async def test_a_command_that_never_finishes_is_cleaned_up_after_its_reply_window(self):
        await self.run_debug("start")
        _, [deferred] = await self.command(finish=False)
        await self.run_debug("end")
        await self.pass_time(15 * MINUTE)
        self.assertIn(deferred, self.discord)
        await self.pass_time(MINUTE)
        self.assertNotIn(deferred, self.discord)
        self.assertEqual(json.loads(self.path.read_text()), [])

    async def test_failures_are_counted_and_already_deleted_counts_as_done(self):
        await self.run_debug("start")
        _, [removed, denied, broken] = await self.command(replies=3)
        await self.command(replies=0)
        del self.discord[removed]
        self.errors[denied] = http_error(discord.Forbidden, 403)
        self.errors[broken] = http_error(discord.HTTPException, 500)
        with self.assertLogs("bot_app.owner_debug", "WARNING"):
            text, _ = await self.run_debug("end")
        self.assertEqual(text, "Deleted: 2\nFailed: 2 (1 no permission, 1 Discord error)\n"
                               "Commands with only a private reply or none seen: 1")
        self.assertEqual(set(self.discord), {denied, broken})

    async def test_real_command_dispatch_reports_start_and_finish(self):
        """Pycord announces a command before running it, and afterwards even if it fails."""
        await self.run_debug("start")
        for error in (None, discord.ApplicationCommandError("x")):
            ctx = self.context()
            seen = []

            async def invoke(_ctx, error=error, seen=seen):
                await self.settle()
                seen.append(ctx.interaction.id in self.sessions._running)
                if error:
                    raise error

            command = SimpleNamespace(invoke=invoke, cog=None)
            command.dispatch_error = lambda c, e: discord.ApplicationCommand.dispatch_error(command, c, e)
            ctx.command, ctx.bot, ctx.cog = command, self.bot, None
            with patch.object(self.bot, "on_application_command_error", AsyncMock()):
                await self.bot.invoke_application_command(ctx)
                await self.settle()
            self.assertEqual(seen, [True])
            self.assertNotIn(ctx.interaction.id, self.sessions._running)

    async def test_acknowledges_before_saving_or_deleting(self):
        order = []
        ctx = self.context()
        ctx.defer.side_effect = lambda **_: order.append("defer")
        with patch.object(owner_debug, "write_json", side_effect=lambda *_: order.append("save")):
            await OwnerDebugCommand.start.callback(self.cog, ctx)
            self.assertEqual(order[:2], ["defer", "save"])
            order.clear()
            ctx = self.context()
            ctx.defer.side_effect = lambda **_: order.append("defer")
            await OwnerDebugCommand.end.callback(self.cog, ctx)
        self.assertEqual(order[0], "defer")

    async def test_a_session_that_cannot_be_saved_does_not_start(self):
        with patch.object(owner_debug, "write_json", side_effect=OSError), \
             self.assertLogs("bot_app.owner_debug", "ERROR"):
            text, _ = await self.run_debug("start")
        self.assertIn("did not start", text)
        self.assertIsNone(self.sessions.active)

    async def test_a_damaged_file_is_kept_and_nothing_is_deleted(self):
        for damage in ("{", '[{"id": 1}]', '{"a": 1}'):
            with self.subTest(damage=damage):
                self.path.write_text(damage)
                self.boot()
                with self.assertLogs(level="ERROR"):
                    self.bot.dispatch("ready")
                    await self.command()
                    for name in ("start", "end"):
                        text, private = await self.run_debug(name)
                        self.assertIn("unreadable", text)
                        self.assertTrue(private)
                self.assertEqual(self.path.read_text(), damage)
                self.assertEqual(self.deletes, [])


if __name__ == "__main__":
    unittest.main()

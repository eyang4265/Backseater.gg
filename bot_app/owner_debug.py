"""The owner's debug session: which command replies it covers, and their cleanup.

A session belongs to the channel it was started in (a thread is its own channel).
Only a message there that Discord itself ties to one of the owner's slash commands
is ever recorded or deleted. Channel history is never searched, and a message whose
origin is missing or unclear stays. Everything runs on the bot's event loop, so
a check and the change after it need no lock unless an ``await`` separates them.
"""

from __future__ import annotations

import asyncio
import logging
import re
import threading
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

import aiohttp
import discord

from .config import DATA_DIR
from .state_files import StateFileError, read_json, write_json

LOGGER = logging.getLogger(__name__)

STATE_PATH = DATA_DIR / "owner_debug.json"
SESSION_MS = 60 * 60 * 1000
# Discord lets a command reply for 15 minutes, so no covered reply can arrive after this.
LATE_REPLY_MS = 16 * 60 * 1000
# Lets a command that just finished send its error reply before its other replies go.
SETTLE_SECONDS = 3

DELETED = "deleted"
NO_PERMISSION = "no permission"
UNCONFIRMED = "not confirmed as yours"
DISCORD_ERROR = "Discord error"
# PUUIDs and other Riot IDs inside error text are long unbroken tokens.
_LONG_TOKEN = re.compile(r"[A-Za-z0-9_-]{40,}")


@dataclass
class DebugSession:
    """One saved session, named by the ID of the command that started it.

    ``commands`` counts the replies seen for each covered command. ``messages``
    maps each reply still to delete to its channel and command. ``closed_ms`` is
    set once, by whichever of ``end`` and the time limit comes first.
    ``channel_id`` is where the session was started. ``notice`` is set while the
    time limit's "Debug over" post is still owed.
    """

    id: int
    owner_id: int
    started_ms: int
    closed_ms: int | None = None
    commands: dict[int, int] = field(default_factory=dict)
    messages: dict[int, tuple[int, int]] = field(default_factory=dict)
    channel_id: int | None = None
    notice: bool = False

    @property
    def expires_ms(self) -> int:
        """When the session ends by itself; nothing extends it."""
        return self.started_ms + SESSION_MS

    def to_json(self) -> dict[str, Any]:
        """Return the saved form."""
        return {
            "id": self.id, "owner_id": self.owner_id,
            "started_ms": self.started_ms, "closed_ms": self.closed_ms,
            "commands": {str(key): count for key, count in self.commands.items()},
            "messages": {str(key): list(value) for key, value in self.messages.items()},
            "channel_id": self.channel_id, "notice": self.notice,
        }

    @classmethod
    def from_json(cls, saved: dict[str, Any]) -> DebugSession:
        """Rebuild a saved session, raising if any part of it is malformed."""
        closed = saved["closed_ms"]
        messages = {}
        for key, (channel_id, command_id) in saved["messages"].items():
            messages[int(key)] = (int(channel_id), int(command_id))
        session_id = int(saved["id"])
        channel_id = saved.get("channel_id")
        if channel_id is None:  # Saved before sessions had a channel: the start reply shows it.
            channel_id = next((channel for channel, command in messages.values() if command == session_id), None)
        if channel_id is not None:
            channel_id = int(channel_id)
            messages = {key: value for key, value in messages.items() if value[0] == channel_id}
        elif closed is None:
            messages = {}  # Which channel to clean is unknown, so nothing is deleted.
        return cls(
            session_id, int(saved["owner_id"]), int(saved["started_ms"]),
            None if closed is None else int(closed),
            {int(key): int(count) for key, count in saved["commands"].items()}, messages,
            channel_id, bool(saved.get("notice", False)),
        )


@dataclass(frozen=True)
class CleanupResult:
    """What one cleanup did, for the private reply or the log."""

    outcomes: Counter
    private: int
    running: int

    def summary(self) -> str:
        """Return the counts, with a short reason for anything left."""
        failed = {reason: count for reason, count in self.outcomes.items() if reason != DELETED}
        parts = [f"Deleted: {self.outcomes[DELETED]}", f"Failed: {sum(failed.values())}"]
        if failed:
            parts[-1] += f" ({', '.join(f'{count} {reason}' for reason, count in failed.items())})"
        if self.private:
            parts.append(f"Commands with only a private reply or none seen: {self.private}")
        if self.running:
            parts.append(f"Still running: {self.running} (replies are deleted when they finish)")
        return "\n".join(parts)


def command_behind(message: Any, bot_id: int, owner_id: int) -> int | None:
    """The ID of the owner's command that this bot message answers, by Discord's own record.

    Button clicks, other people's commands, automatic posts, and messages without
    the record all return None.
    """
    source = getattr(message, "interaction_metadata", None)
    if (source is None or message.author.id != bot_id
            or source.type is not discord.InteractionType.application_command
            or source.user.id != owner_id):
        return None
    return source.id


def owner_reply_private(ctx: Any) -> bool:
    """Whether an owner-only command replies privately: always, unless a debug session covers it.

    Decide once per command and use the answer for its defer and replies, so
    that every public reply belongs to a command the session will clean up.
    Refusals to other people and PUUID lookups do not ask.
    """
    bot = getattr(ctx, "bot", None)
    cog = bot.get_cog("OwnerDebugCommand") if bot is not None else None
    sessions = getattr(cog, "sessions", None)
    return not (isinstance(sessions, OwnerDebug) and sessions.covers(ctx.interaction))


def hide_ids(text: str) -> str:
    """Blank PUUIDs and other long IDs in error text before it is posted in a channel."""
    return _LONG_TOKEN.sub("[hidden]", text)


def _sent_ms(snowflake: int) -> int:
    """Return the creation time stored in a Discord ID."""
    return int(discord.utils.snowflake_time(snowflake).timestamp() * 1000)


class OwnerDebug:
    """Records, ends, and cleans up debug sessions, across restarts."""

    def __init__(
        self,
        bot: Any,
        *,
        now_ms: Callable[[], int] = lambda: int(time.time() * 1000),
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        """Start empty; saved sessions are read when first needed."""
        self.bot = bot
        self._now_ms = now_ms
        self._sleep = sleep
        self._sessions: dict[int, DebugSession] | None = None
        self._damaged = False
        self._running: set[int] = set()
        self._deleting: set[int] = set()
        self._timers: dict[int, asyncio.Task] = {}
        self._version = 0
        self._written = 0
        self._write_lock = threading.Lock()

    # Saved state

    def _load(self) -> dict[int, DebugSession]:
        """Every open or closing session; raises StateFileError for a damaged file."""
        if self._sessions is None:
            self._damaged = True
            saved = read_json(STATE_PATH, [])
            try:
                sessions = [DebugSession.from_json(entry) for entry in saved]
            except (AttributeError, KeyError, TypeError, ValueError) as error:
                raise StateFileError(f"{STATE_PATH.name} is unreadable: {error!r}") from error
            self._sessions = {session.id: session for session in sessions}
            self._damaged = False
        return self._sessions

    def _known(self) -> list[DebugSession]:
        """Sessions for event handlers, which log a damaged file once and carry on."""
        if self._damaged:
            return []
        try:
            return list(self._load().values())
        except StateFileError:
            LOGGER.exception("Owner debug session not loaded; nothing will be deleted")
            return []

    async def save(self) -> bool:
        """Write the current sessions, never letting an older write replace a newer one."""
        self._version += 1
        version = self._version
        payload = [session.to_json() for session in self._load().values()]

        def write() -> None:
            """Skip a snapshot that a later one already replaced."""
            with self._write_lock:
                if version > self._written:
                    write_json(STATE_PATH, payload)
                    self._written = version

        try:
            await asyncio.to_thread(write)
        except OSError:
            LOGGER.exception("Could not save the owner debug session")
            return False
        return True

    # Opening and closing

    @property
    def active(self) -> DebugSession | None:
        """The open session, if any."""
        return next((s for s in self._load().values() if s.closed_ms is None), None)

    def open(self, command_id: int, owner_id: int, channel_id: int) -> DebugSession | None:
        """Open a session covering its own start command, or None if one is open."""
        if self.active is not None:
            return None
        session = DebugSession(command_id, owner_id, self._now_ms(), commands={command_id: 0},
                               channel_id=channel_id)
        self._load()[session.id] = session
        return session

    def discard(self, session: DebugSession) -> None:
        """Forget a session that could not be announced or saved."""
        self._load().pop(session.id, None)

    async def finish(
        self, session_id: int, *, before_id: int | None = None, timed_out: bool = False
    ) -> CleanupResult | None:
        """Close one session and delete its replies; None if it was already closed.

        ``end`` and the time limit both come here. Closing happens before the
        first ``await``, so only one of them ever cleans up. ``before_id`` drops
        commands sent from ``end`` onwards.
        """
        session = self.active
        if session is None or session.id != session_id:
            return None
        session.closed_ms = self._now_ms()
        session.notice = timed_out
        if before_id is not None:
            session.commands = {key: n for key, n in session.commands.items() if key < before_id}
            session.messages = {
                key: value for key, value in session.messages.items() if value[1] in session.commands
            }
        await self.save()
        outcomes = await self._clean(session)
        running = self._running & session.commands.keys()
        private = sum(
            not replies for command_id, replies in session.commands.items()
            if command_id not in running and command_id != session.id
        )
        return CleanupResult(outcomes, private, len(running))

    async def end(self, before_id: int) -> CleanupResult | None:
        """Close the open session for the owner; None if there is none."""
        session = self.active
        if session is None:
            return None
        try:
            return await self.finish(session.id, before_id=before_id)
        finally:
            self.watch(session)

    # Timers

    def watch(self, session: DebugSession, *, catch_up: bool = False) -> None:
        """Give a session its one timer, replacing any earlier one."""
        previous = self._timers.pop(session.id, None)
        if previous is not None:
            previous.cancel()
        self._timers[session.id] = asyncio.create_task(self._watch(session, catch_up))

    def resume(self) -> None:
        """Pick saved sessions up after a restart; a reconnect finds them already watched."""
        for session in self._known():
            timer = self._timers.get(session.id)
            if timer is None or timer.done():
                self.watch(session, catch_up=True)

    async def _sleep_until(self, target_ms: int) -> None:
        """Wait for a wall-clock time, or not at all if it has passed."""
        while (remaining := target_ms - self._now_ms()) > 0:
            await self._sleep(remaining / 1000)

    async def _watch(self, session: DebugSession, catch_up: bool) -> None:
        """End a session at its time limit, then drop it once no late reply is possible."""
        try:
            if session.closed_ms is None:
                await self._sleep_until(session.expires_ms)
                result = await self.finish(session.id, timed_out=True)
                if result is not None:
                    LOGGER.info("Owner debug session timed out | %s",
                                result.summary().replace("\n", " | "))
                    await self._announce(session)
            elif catch_up:
                await self._clean(session)
                await self._announce(session)
            if session.closed_ms is None:
                return
            await self._sleep_until(session.closed_ms + LATE_REPLY_MS)
            outcomes = await self._clean(session, include_running=True)
            if outcomes:
                LOGGER.info("Owner debug session's remaining replies: %s", dict(outcomes))
            self.discard(session)
            await self.save()
        except Exception:
            LOGGER.exception("Owner debug session timer failed")

    async def _announce(self, session: DebugSession) -> None:
        """Say in the session's channel that the time limit ended it, at most once."""
        if not session.notice or session.channel_id is None:
            return
        session.notice = False
        if not await self.save():  # Unsaved, a restart could post it again.
            return
        try:
            channel = (self.bot.get_channel(session.channel_id)
                       or self.bot.get_partial_messageable(session.channel_id))
            await channel.send("Debug over.")
        except (discord.HTTPException, aiohttp.ClientError, asyncio.TimeoutError, OSError):
            LOGGER.warning("Could not post that the owner debug session ended", exc_info=True)

    # Recording

    def covers(self, interaction: Any) -> bool:
        """Whether a slash command belongs to the open session, so its replies get deleted."""
        session = next((s for s in self._known() if s.closed_ms is None), None)
        return (session is not None and interaction.user.id == session.owner_id
                and interaction.channel_id == session.channel_id
                and interaction.id >= session.id
                and _sent_ms(interaction.id) < session.expires_ms
                and self._now_ms() < session.expires_ms)

    async def command_started(self, interaction: Any) -> None:
        """Cover a slash command the owner sent while the session is open."""
        session = next((s for s in self._known() if s.closed_ms is None), None)
        if (session is None or (interaction.data or {}).get("type") != 1
                or interaction.user.id != session.owner_id or interaction.id < session.id
                or interaction.channel_id != session.channel_id
                or _sent_ms(interaction.id) >= session.expires_ms):
            return
        session.commands.setdefault(interaction.id, 0)
        self._running.add(interaction.id)
        await self.save()

    async def command_finished(self, interaction: Any) -> None:
        """Delete a command's replies if its session closed while it was running."""
        if interaction.id not in self._running:
            return
        session = next((s for s in self._known() if interaction.id in s.commands), None)
        if session is not None and session.closed_ms is not None:
            await self._sleep(SETTLE_SECONDS)
        self._running.discard(interaction.id)
        if session is not None and session.closed_ms is not None:
            await self._clean(session)

    async def message_created(self, message: Any) -> None:
        """Record a reply to a covered command, deleting it now if the session has closed."""
        bot_user = self.bot.user
        if bot_user is None or message.author.id != bot_user.id:
            return
        for session in self._known():
            command_id = command_behind(message, bot_user.id, session.owner_id)
            if (command_id not in session.commands or message.id in session.messages
                    or message.channel.id != session.channel_id):
                continue
            session.commands[command_id] += 1
            session.messages[message.id] = (message.channel.id, command_id)
            await self.save()
            if session.closed_ms is not None:
                await self._clean(session)
            return

    # Deleting

    async def _clean(self, session: DebugSession, *, include_running: bool = False) -> Counter:
        """Delete recorded replies, leaving those of commands still running for later."""
        outcomes: Counter = Counter()
        for message_id, (channel_id, command_id) in list(session.messages.items()):
            if (message_id not in session.messages or message_id in self._deleting
                    or (command_id in self._running and not include_running)):
                continue
            self._deleting.add(message_id)
            try:
                outcome = await self._delete(session, message_id, channel_id, command_id)
            finally:
                self._deleting.discard(message_id)
            if outcome == DELETED:
                session.messages.pop(message_id, None)
            outcomes[outcome] += 1
        if outcomes[DELETED]:
            await self.save()
        return outcomes

    async def _delete(
        self, session: DebugSession, message_id: int, channel_id: int, command_id: int
    ) -> str:
        """Fetch one reply, check again that it is the owner's, and only then delete it.

        Pycord waits out Discord's rate limits inside both requests.
        """
        channel = self.bot.get_channel(channel_id) or self.bot.get_partial_messageable(channel_id)
        try:
            message = await channel.fetch_message(message_id)
            if (message.id != message_id or message.channel.id != channel_id
                    or command_id not in session.commands
                    or command_behind(message, self.bot.user.id, session.owner_id) != command_id):
                return UNCONFIRMED
            await message.delete()
        except discord.NotFound:
            return DELETED
        except discord.Forbidden:
            return NO_PERMISSION
        except (discord.HTTPException, aiohttp.ClientError, asyncio.TimeoutError, OSError):
            LOGGER.warning("Could not delete an owner debug reply", exc_info=True)
            return DISCORD_ERROR
        return DELETED

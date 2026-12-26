"""Shared per-user admission control for expensive champion-history scans.

One scan runs per user at a time. ``/player`` commands sent meanwhile queue behind
it; ``/winrate`` is refused instead.
"""

from __future__ import annotations

import asyncio
import logging
from functools import wraps
import math
from time import monotonic

import discord

from ..config import get_settings
from ..fetch_share import keeping
from ..render import make_embed
from ..riot import RiotAPIError

LOGGER = logging.getLogger(__name__)
_WAITING = "Fetching matches…"


COOLDOWN_SECONDS = 60
_PROGRESS_SECONDS = 5


class _Queue:
    """One user's running scan and the commands waiting for it."""

    def __init__(self) -> None:
        self.turn = asyncio.Lock()
        self.members = 0
        self.cooled = False  # Whether this queue has started the cooldown.
        self.gave_result = False
        self.answers: dict = {}


class HistoryScanLimiter:
    """One scan at a time, and one with a result per minute, across champion-history commands."""

    def __init__(self) -> None:
        self.active: dict[int, _Queue] = {}
        self.next_start: dict[int, float] = {}

    def acquire(
        self, user_id: int, *, bypass_cooldown: bool = False, wait: bool = False, cooldown: bool = True
    ) -> str | None:
        """Reserve synchronously, returning why not. ``wait`` queues behind a running scan.

        Waiting is never refused by the cooldown that the running scan started.
        ``cooldown`` is False for commands that neither check nor start one.
        """
        now = monotonic()
        self.next_start = {
            user: deadline for user, deadline in self.next_start.items()
            if deadline > now
        }
        queue = self.active.get(user_id)
        if queue is not None and not wait:
            return "Your champion-history scan is still running."
        limited = cooldown and not bypass_cooldown and not (queue and queue.cooled)
        remaining = self.next_start.get(user_id, now) - now
        if remaining > 0 and limited:
            return f"Please wait {math.ceil(remaining)} seconds before another champion-history scan."
        if queue is None:
            queue = self.active[user_id] = _Queue()
        queue.members += 1
        if limited:
            queue.cooled = True
            self.next_start[user_id] = now + COOLDOWN_SECONDS
        return None

    def release(self, user_id: int, *, gave_result: bool) -> None:
        """Release a finished scan; a queue that ends without any result also ends the cooldown."""
        queue = self.active[user_id]
        queue.members -= 1
        queue.gave_result = queue.gave_result or gave_result
        if queue.members:
            return
        del self.active[user_id]
        if queue.cooled and not queue.gave_result:
            self.next_start.pop(user_id, None)


_LIMITER = HistoryScanLimiter()


def _owner(user_id: int) -> bool:
    return user_id == get_settings().discord_owner_id


async def run_limited_scan(user_id, refuse, scan):
    """Run ``scan()`` for a user, or give ``refuse`` the reason they must wait.

    The configured owner has no cooldown. ``scan`` returns True once the user has a
    result. Anything else, including an error, lets them try again at once.
    """
    rejection = _LIMITER.acquire(user_id, bypass_cooldown=_owner(user_id))
    if rejection is not None:
        await refuse(rejection)
        return
    queue = _LIMITER.active[user_id]
    gave_result = False
    try:
        async with queue.turn:
            gave_result = await scan() is True
    finally:
        _LIMITER.release(user_id, gave_result=gave_result)


def limit_history_scan(callback):
    """Put a whole command under ``run_limited_scan``; it returns what ``scan`` would."""
    @wraps(callback)
    async def limited(self, ctx, *args, **kwargs):
        await run_limited_scan(
            ctx.author.id,
            lambda reason: ctx.respond(reason, ephemeral=True),
            lambda: callback(self, ctx, *args, **kwargs),
        )

    return limited


async def with_progress(show, start):
    """Await ``start(record)``, showing its latest ``record(done, total)`` every few seconds.

    ``record`` may be called from a worker thread. A progress edit that fails is skipped.
    """
    latest = shown = None

    def record(done: int, total: int) -> None:
        nonlocal latest
        latest = done, total

    task = asyncio.ensure_future(start(record))
    while not task.done():
        finished, _ = await asyncio.wait({task}, timeout=_PROGRESS_SECONDS)
        if finished or latest is None or shown == latest:
            continue
        shown = latest
        try:
            await show(*shown)
        except discord.DiscordException:
            LOGGER.debug("Could not edit scan progress", exc_info=True)
    return await task


class _WaitedContext:
    """A queued command's context: its replies go into the waiting message.

    A channel edit still works after the 15 minutes an interaction can be answered.
    """

    def __init__(self, ctx, message) -> None:
        self._ctx, self._message = ctx, message

    def __getattr__(self, name):
        return getattr(self._ctx, name)

    async def defer(self, **_options) -> None:
        """Already acknowledged."""

    async def respond(self, content=None, *, ephemeral=False, **options):
        await self._message.edit(content=content, **{"embed": None, **options})
        return self._message


def queue_player_scan(*, cooldown: bool = True, shared_turn=None):
    """Run a ``/player`` command after the user's running scan instead of refusing it.

    ``callback`` returns True once the user has a result. ``shared_turn(cog)`` names a
    lock that also serialises the command across users.
    """
    def decorate(callback):
        @wraps(callback)
        async def queued(self, ctx, *args, **kwargs):
            user_id = ctx.author.id
            behind = user_id in _LIMITER.active
            rejection = _LIMITER.acquire(
                user_id, bypass_cooldown=cooldown and _owner(user_id), wait=True, cooldown=cooldown)
            if rejection is not None:
                await ctx.respond(rejection, ephemeral=True)
                return
            queue = _LIMITER.active[user_id]
            other = shared_turn(self) if shared_turn else None
            gave_result = False
            message = None
            try:
                if behind or (other is not None and other.locked()):
                    await ctx.defer()
                    reply = await ctx.respond(embed=make_embed(_WAITING))
                    message = ctx.channel.get_partial_message(reply.id)
                async with queue.turn, other or asyncio.Lock():
                    with keeping(queue.answers):
                        if message is None:
                            gave_result = await callback(self, ctx, *args, **kwargs) is True
                        else:
                            gave_result = await _run_waited(callback, self, ctx, message, args, kwargs)
            finally:
                _LIMITER.release(user_id, gave_result=gave_result)

        return queued

    return decorate


async def _run_waited(callback, cog, ctx, message, args, kwargs) -> bool:
    try:
        await message.edit(embed=make_embed(_WAITING))  # A deleted post needs no scan.
        return await callback(cog, _WaitedContext(ctx, message), *args, **kwargs) is True
    except discord.NotFound:
        LOGGER.info("Queued /player command skipped: its message was removed")
        return False
    except Exception as error:
        text = str(error) if isinstance(error, RiotAPIError) else "That did not finish. Please run it again."
        try:
            await message.edit(embed=make_embed(text))
        except discord.HTTPException:
            LOGGER.debug("Could not update a queued command's message", exc_info=True)
        raise

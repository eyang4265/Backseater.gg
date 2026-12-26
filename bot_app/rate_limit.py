"""Riot rate limiting for one API key on one routing host.

Riot counts requests separately for every key and region, so ``RiotClient``
keeps one :class:`RateLimiter` per pair. Waiting callers form a queue:
background requests that waited too long, then interactions, then other
background requests, each first come first served.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Any

from .request_priority import RequestPriority

LOGGER = logging.getLogger(__name__)

LONG_WAIT_SECONDS = 3.0
_EPSILON = 0.001


def parse_limit_header(value: Any) -> dict[float, int]:
    """``"20:1,100:120"`` as ``{seconds: requests}``; empty when unusable."""
    if not isinstance(value, str):
        return {}
    parsed: dict[float, int] = {}
    for part in value.split(","):
        match = re.fullmatch(r"\s*(\d+):(\d+)\s*", part)
        if match is None or int(match[2]) <= 0:
            return {}
        parsed[float(match[2])] = int(match[1])
    return parsed


def method_key(path: str) -> str:
    """Endpoint path without player, match, or champion identifiers."""
    result: list[str] = []
    skip = 0
    for segment in path.strip("/").split("/"):
        if skip:
            skip -= 1
            continue
        if segment.startswith("by-"):
            skip = 2 if segment == "by-riot-id" else 1
            result.append(segment)
        elif re.fullmatch(r"[a-z][a-z0-9-]*", segment):
            result.append(segment)
    return "/".join(result)


@dataclass(eq=False)
class _Waiter:
    priority: RequestPriority
    method: str
    since: float
    order: int


class RateLimiter:
    """Orderly queue enforcing several ``(requests, seconds)`` windows.

    ``margin`` lengthens every window slightly: requests are timed when sent,
    but Riot starts counting when the first one arrives. Background work may
    fill only ``background_share`` of a window, and jumps the queue (still
    inside that share) after ``background_max_wait`` seconds.
    """

    def __init__(
        self,
        limits: tuple[tuple[int, float], ...],
        *,
        margin: float = 0.0,
        background_share: float = 0.75,
        background_max_wait: float = 30.0,
        label: str = "riot",
    ) -> None:
        """Start with an empty history and the configured limits."""
        self._configured = {float(window): count for count, window in limits}
        self._limits = dict(self._configured)
        self._margin = margin
        self._share = background_share
        self._max_wait = background_max_wait
        self._label = label
        self._sent: deque[tuple[float, RequestPriority]] = deque()
        # Requests Riot counted that this process did not send, for example
        # just before a restart: window -> (count, expiry).
        self._external: dict[float, tuple[int, float]] = {}
        self._paused_until = 0.0
        self._method_paused: dict[str, float] = {}
        self._waiting: list[_Waiter] = []
        self._order = 0
        self._reported_limits: dict[float, int] | None = None
        self._changed = threading.Condition()

    def acquire(
        self,
        priority: RequestPriority = RequestPriority.INTERACTIVE,
        *,
        method: str = "",
        since: float | None = None,
    ) -> None:
        """Block until this request may be sent, then record it.

        ``since`` keeps a retried request's age. A caller interrupted while
        waiting always leaves the queue, so it cannot hold up the others.
        """
        with self._changed:
            started = time.monotonic()
            waiter = self._enqueue(priority, method, started if since is None else since)
            try:
                while True:
                    now = time.monotonic()
                    delay = self._delay(waiter, now)
                    if delay <= 0:
                        self._sent.append((now, priority))
                        break
                    self._wait(delay + _EPSILON)
            finally:
                self._waiting.remove(waiter)
                self._changed.notify_all()
        waited = now - started
        if waited >= LONG_WAIT_SECONDS:
            LOGGER.info(
                "Waited %.1fs for the Riot limit | %s | %s | %s",
                waited, self._label, priority.name.lower(), method or "request",
            )

    def observe(self, limit_header: Any, count_header: Any) -> None:
        """Apply Riot's own limits and counts; these only ever restrict."""
        actual = parse_limit_header(limit_header)
        counts = parse_limit_header(count_header)
        if not actual and not counts:
            return
        with self._changed:
            now = time.monotonic()
            for window, count in actual.items():
                if count > 0:
                    self._limits[window] = min(count, self._limits.get(window, count))
            for window, count in counts.items():
                if window in self._limits:
                    ours = sum(sent > now - window - self._margin for sent, _ in self._sent)
                    self._external[window] = (max(count - ours, 0), now + window + self._margin)
            differs = bool(actual) and actual != self._configured
            report = differs and actual != self._reported_limits
            if report:
                self._reported_limits = actual
            effective = dict(self._limits)
            self._changed.notify_all()
        if report:
            LOGGER.warning(
                "Riot limits differ from the configured ones | %s | Riot=%s | using=%s",
                self._label, _describe(actual), _describe(effective),
            )

    def pause(self, seconds: float, *, method: str | None = None) -> None:
        """Hold every request, or only one method's, after a 429."""
        with self._changed:
            until = time.monotonic() + seconds
            if method is None:
                self._paused_until = max(self._paused_until, until)
            else:
                self._method_paused[method] = max(self._method_paused.get(method, 0.0), until)
            self._changed.notify_all()

    def _wait(self, seconds: float) -> None:
        """Sleep until something changes or ``seconds`` pass."""
        self._changed.wait(seconds)

    def _enqueue(self, priority: RequestPriority, method: str, since: float) -> _Waiter:
        self._order += 1
        waiter = _Waiter(priority, method, since, self._order)
        self._waiting.append(waiter)
        return waiter

    def _rank(self, waiter: _Waiter, now: float) -> tuple[int, int]:
        """Sort key: overdue background, interactions, other background."""
        if waiter.priority is RequestPriority.INTERACTIVE:
            return 1, waiter.order
        return (0 if now - waiter.since >= self._max_wait else 2), waiter.order

    def _delay(self, waiter: _Waiter, now: float) -> float:
        """Seconds before ``waiter`` should check again; zero means send now.

        A waiter blocked only by its own method pause or the background share
        never holds up those behind it.
        """
        longest = max(self._limits) + self._margin
        while self._sent and self._sent[0][0] <= now - longest:
            self._sent.popleft()
        own = self._own_delay(waiter, now)
        if own > 0:
            return own
        for other in sorted(self._waiting, key=lambda item: self._rank(item, now)):
            if other is waiter:
                return 0.0
            if self._own_delay(other, now) <= 0:
                return 0.05  # Its turn comes first; it also wakes everyone when done.
        return 0.0

    def _own_delay(self, waiter: _Waiter, now: float) -> float:
        """Wait imposed by pauses and windows, ignoring the queue."""
        ready = max(self._paused_until, self._method_paused.get(waiter.method, 0.0))
        everything = [sent for sent, _ in self._sent]
        background = [
            sent for sent, priority in self._sent if priority is RequestPriority.BACKGROUND
        ]
        for window, limit in self._limits.items():
            ready = max(ready, self._window_ready(everything, window, limit, now))
            if waiter.priority is RequestPriority.BACKGROUND:
                share = max(1, int(limit * self._share))
                ready = max(ready, self._window_ready(background, window, share, now))
        return ready - now

    def _window_ready(self, sent: list[float], window: float, limit: int, now: float) -> float:
        """When one more request fits ``limit`` for this window."""
        length = window + self._margin
        active = [moment for moment in sent if moment > now - length]

        def ready_with(extra: int) -> float:
            """When enough of our own requests expire, with ``extra`` others."""
            expired = len(active) + extra - limit + 1
            if expired <= 0:
                return now
            return active[expired - 1] + length if expired <= len(active) else float("inf")

        extra, expiry = self._external.get(window, (0, 0.0))
        if not extra or expiry <= now:
            return ready_with(0)
        return min(ready_with(extra), max(expiry, ready_with(0)))


def _describe(limits: dict[float, int]) -> str:
    return ",".join(f"{count}:{window:g}" for window, count in sorted(limits.items()))

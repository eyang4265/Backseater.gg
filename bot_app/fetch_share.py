"""Asking Riot once for what several scans need at the same time."""

from __future__ import annotations

import contextvars
import threading
from contextlib import contextmanager
from typing import Any, Callable, Iterator, TypeVar

from .request_priority import current_priority

T = TypeVar("T")

# Answers kept for the commands queued behind a scan; None outside one.
_KEPT: contextvars.ContextVar[dict | None] = contextvars.ContextVar("kept_riot_answers", default=None)


@contextmanager
def keeping(answers: dict) -> Iterator[None]:
    """Reuse ``answers`` for match lists and unsaved matches in the enclosed work."""
    token = _KEPT.set(answers)
    try:
        yield
    finally:
        _KEPT.reset(token)


def kept_answers() -> dict | None:
    """The answers kept for the current scan, if it is one."""
    return _KEPT.get()


class _Flight:
    def __init__(self, priority: int) -> None:
        self.priority = priority
        self.done = threading.Event()
        self.landed = False
        self.value: Any = None


class SingleFlight:
    """Run one request per key at a time and hand its answer to everyone waiting.

    A failed request is not shared: a waiter tries itself. As in ``TTLCache``, an
    interaction does not wait behind a background request.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._pending: dict[Any, _Flight] = {}

    def run(self, key: Any, produce: Callable[[], T]) -> T:
        priority = current_priority()
        while True:
            with self._lock:
                flight = self._pending.get(key)
                lead = flight is None or priority < flight.priority
                if lead:
                    flight = self._pending[key] = _Flight(priority)
            if lead:
                break
            flight.done.wait()
            if flight.landed:
                return flight.value
        try:
            flight.value = produce()
            flight.landed = True
            return flight.value
        finally:
            with self._lock:
                if self._pending.get(key) is flight:
                    del self._pending[key]
            flight.done.set()

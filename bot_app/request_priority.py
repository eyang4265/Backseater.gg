"""Which Riot work goes first: interactions before pollers and long scans.

The priority travels with the calling context instead of through function
arguments, so shared announcement code never needs to know its caller. Work is
interactive unless something marks it as background.
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
from collections.abc import Callable, Iterator
from concurrent.futures import Executor, ThreadPoolExecutor
from contextlib import contextmanager
from enum import IntEnum
from typing import Any, TypeVar

T = TypeVar("T")


class RequestPriority(IntEnum):
    """Lower values are served first."""

    INTERACTIVE = 0
    BACKGROUND = 1


_PRIORITY: contextvars.ContextVar[RequestPriority] = contextvars.ContextVar(
    "riot_request_priority", default=RequestPriority.INTERACTIVE
)

# asyncio's default pool has only five threads on a one-CPU host. Work that may
# wait minutes for Riot runs here so it cannot leave a command without a thread.
# Pollers and scans are separate so a pile of scans cannot delay announcements.
POLL_EXECUTOR = ThreadPoolExecutor(max_workers=4, thread_name_prefix="riot-poll")
_SCAN_EXECUTOR = ThreadPoolExecutor(max_workers=6, thread_name_prefix="riot-scan")


def current_priority() -> RequestPriority:
    """Priority of the work running in this context."""
    return _PRIORITY.get()


@contextmanager
def request_priority(priority: RequestPriority) -> Iterator[None]:
    """Run the enclosed work, and threads started from it, at ``priority``."""
    token = _PRIORITY.set(priority)
    try:
        yield
    finally:
        _PRIORITY.reset(token)


def background_requests():
    """Mark the enclosed work as background."""
    return request_priority(RequestPriority.BACKGROUND)


def carry_priority(function: Callable[..., T]) -> Callable[..., T]:
    """Keep the current priority when ``function`` runs in a worker thread.

    ``asyncio.to_thread`` copies the context itself; plain executors do not.
    """
    priority = current_priority()

    @functools.wraps(function)
    def run(*args: Any, **kwargs: Any) -> T:
        with request_priority(priority):
            return function(*args, **kwargs)

    return run


async def run_background(
    function: Callable[..., T], /, *args: Any, executor: Executor | None = None, **kwargs: Any
) -> T:
    """``asyncio.to_thread`` for long Riot work, on its own threads and priority."""

    def run() -> T:
        with background_requests():
            return function(*args, **kwargs)

    context = contextvars.copy_context()
    return await asyncio.get_running_loop().run_in_executor(
        executor or _SCAN_EXECUTOR, context.run, run
    )

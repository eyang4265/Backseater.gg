"""The ways to list a player's League and TFT match history."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Iterator

from .history import is_from_dropped_patch
from .match_cache import get_match_cache
from .riot import RiotAPIError

LOGGER = logging.getLogger(__name__)
PAGE_SIZE = 100


@dataclass
class HistoryStatus:
    """Why paging stopped early, and how many listed matches could not be loaded."""

    error: RiotAPIError | None = None
    repeated: bool = False
    unavailable: int = 0

    @property
    def incomplete(self) -> bool:
        """Whether some of the player's matches may be missing."""
        return self.error is not None or self.repeated

    @property
    def partial(self) -> bool:
        """Whether a report over this history must say it is partial."""
        return self.incomplete or self.unavailable > 0


def history_pages(
    client: Any, puuid: str, server: str, status: HistoryStatus, **window: int | None
) -> Iterator[list[str]]:
    """Yield pages of match IDs this player has not listed yet, newest first.

    Paging stops at an empty or short page, at a Riot error, and when Riot
    repeats a page. The last two are recorded in ``status`` so that callers can
    report partial results. Loading the matches is left to the caller, which
    keeps each command's own memory use, filters, and failure counts.
    """
    listed: set[str] = set()
    start = 0
    while True:
        try:
            page = client.match_ids(puuid, server, start=start, count=PAGE_SIZE, **window)
        except RiotAPIError as error:
            status.error = error
            return
        if not page:
            return
        new = [match_id for match_id in dict.fromkeys(page) if match_id not in listed]
        if not new:
            status.repeated = True
            return
        listed.update(new)
        yield new
        start += len(page)
        if len(page) < PAGE_SIZE:
            return


def every_match(
    client: Any, puuid: str, server: str, status: HistoryStatus, *,
    saved: Iterable[str] = (), progress: Callable[[int, int], None] | None = None,
) -> Iterator[dict[str, Any]]:
    """Yield each counted match since ``MATCH_LIST_START``, loading one at a time.

    ``saved`` match IDs come first and are included even if Riot does not list them.
    ``RiotClient.match`` reads saved games before asking Riot. Failures go to
    ``status``; games from dropped patches are skipped. ``progress(done, total)`` is
    called after each match, from the calling thread.
    """
    wanted = dict.fromkeys(saved)
    for page in history_pages(client, puuid, server, status):
        wanted.update(dict.fromkeys(page))
    if status.error is not None:
        LOGGER.warning("Could not list all of a player's matches: %s", status.error)
    for done, match_id in enumerate(wanted, start=1):
        try:
            payload = client.match(match_id, server)
        except RiotAPIError as error:
            LOGGER.warning("Could not load match %s: %s", match_id, error)
            status.unavailable += 1
        else:
            if not is_from_dropped_patch(payload):
                yield payload
        if progress is not None:
            progress(done, len(wanted))


def saved_match_ids(puuid: str, limit: int | None = None, *, tft: bool = False) -> list[str]:
    """Return the player's match IDs saved on this machine, newest first."""
    cache = get_match_cache()
    if not tft:
        return cache.recent_match_ids(puuid, limit)
    return [match["metadata"]["match_id"] for match in cache.player_tft_payloads(puuid)[:limit]]


def saved_first_pages(
    client: Any, puuid: str, server: str, status: HistoryStatus, *,
    count: int, every_page: bool = False, tft: bool = False,
) -> Iterator[list[str]]:
    """Yield one page of recent match IDs, or every page, newest first.

    When Riot cannot list any matches, saved ones are yielded instead and
    ``status`` says so. Without saved matches, or after the first page, the Riot
    error is raised. Use ``history_pages`` for scans that keep partial results.
    """
    list_ids = client.tft_match_ids if tft else client.match_ids
    window = {"start": 0, "end_time": int(time.time())} if every_page else {}
    seen: set[str] = set()
    while True:
        try:
            page = list_ids(puuid, server, count=count, **window)
        except RiotAPIError as error:
            saved = [] if seen else saved_match_ids(puuid, None if every_page else count, tft=tft)
            if not saved:
                raise
            status.error = error
            yield saved
            return
        ids = [match_id for match_id in dict.fromkeys(page) if match_id not in seen]
        if page and not ids:
            raise RiotAPIError("Riot returned a repeated match history page.")
        if ids:
            seen.update(ids)
            yield ids
        if not every_page or len(page) < count:
            return
        window["start"] += len(page)

"""What happens to games played while the bot was turned off for a while.

Only one file is used, and it is made while the bot is stopped:

* ``data/missed_games.json`` with ``{"ended_after_ms": <when the bot stopped>}`` posts
  every game that ended since then, however many there are. See ``tracker_missed``.
  Games that ended earlier are never posted, also after the catch-up has finished.
* ``data/quiet_catch_up.json`` with ``{}`` in it does the opposite: the next run
  remembers, without posting, every game that ended more than 30 minutes before its
  first match check. Ranks are still brought up to date.

The first file wins when both exist.
"""

from __future__ import annotations

import logging
import time

from .config import DATA_DIR
from .state_files import StateFileError, read_json, write_json

LOGGER = logging.getLogger(__name__)

PATH = DATA_DIR / "quiet_catch_up.json"
MISSED_PATH = DATA_DIR / "missed_games.json"
_GRACE_MS = 30 * 60 * 1000

# How long games that Riot will not return are retried once the rest are posted.
_GIVE_UP_MS = 60 * 60 * 1000
# Days since the stop get their recap even beyond the usual limit, until this long after.
_RECAP_GRACE_MS = 24 * 60 * 60 * 1000


def _now_ms() -> int:
    return int(time.time() * 1000)


def _missed() -> dict:
    """The missed-games request, or an empty one; a damaged file stops the poll."""
    saved = read_json(MISSED_PATH, None)
    if saved is None:
        return {}
    if not isinstance(saved, dict) or type(saved.get("ended_after_ms")) is not int:
        raise StateFileError(f"{MISSED_PATH.name} has no whole number ended_after_ms")
    return saved


def missed_since_ms() -> int:
    """When the bot stopped, while games missed since then are still to be posted, else zero."""
    saved = _missed()
    return 0 if saved.get("finished_ms") else saved.get("ended_after_ms", 0)


def recaps_since_ms() -> int:
    """When the bot stopped, until the recaps of the days since then had time to go out."""
    saved = _missed()
    finished = saved.get("finished_ms")
    return 0 if finished and _now_ms() - finished > _RECAP_GRACE_MS else saved.get("ended_after_ms", 0)


def finish_missed(failed: int = 0) -> None:
    """Close the catch-up, waiting up to an hour for ``failed`` games or accounts."""
    saved, now = _missed(), _now_ms()
    if not saved or saved.get("finished_ms"):
        return
    if failed and now - saved.setdefault("failing_since_ms", now) < _GIVE_UP_MS:
        LOGGER.warning("Missed games: still waiting for Riot to return %d", failed)
    else:
        saved["finished_ms"] = now
        LOGGER.info("Missed games: every one found was posted | given up on: %d", failed)
    write_json(MISSED_PATH, saved)


def cutoff_ms() -> int:
    """Games that ended before this are not posted; zero when nothing was asked."""
    missed = _missed()
    if missed:
        return missed["ended_after_ms"]
    saved = read_json(PATH, None)
    if saved is None:
        return 0
    if not saved.get("ended_before_ms"):
        saved = {"ended_before_ms": int(time.time() * 1000) - _GRACE_MS}
        write_json(PATH, saved)
        LOGGER.info("Games that ended before now are remembered without being posted")
    return saved["ended_before_ms"]

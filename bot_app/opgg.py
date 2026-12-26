"""Small OP.GG adapter for champion win rates by game length."""

from __future__ import annotations

import logging
import re
import threading
import time
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass

import requests

LOGGER = logging.getLogger(__name__)
_session = requests.Session()

_TIMEOUT_SECONDS = 20.0
_FRESH_SECONDS = 60 * 60.0
_MAX_AGE_SECONDS = 12 * 60 * 60.0


class OPGGError(RuntimeError):
    """The OP.GG page could not be fetched or parsed."""


@dataclass(frozen=True)
class ChampionTrend:
    """One champion's win rate at an OP.GG game-length timestamp."""

    name: str
    internal_id: str
    win_rate: float


_TREND_ROLES = frozenset(("top", "jungle", "mid", "adc", "support"))
_ROLE_CHAMPION_PATTERN = re.compile(
    r'\\?"key\\?":\\?"([^"\\]+)\\?",'
    r'\\?"name\\?":\\?"([^"\\]+)\\?",'
    r'.{0,300}?\\?"positionName\\?":\\?"([A-Z]+)\\?"',
    re.DOTALL,
)
_GAME_LENGTH_PATTERN = re.compile(
    r'\\?"game_length\\?":(\d+),\\?"rate\\?":([0-9.]+),'
    r'\\?"average\\?":[0-9.]+,\\?"rank\\?":\d+'
)


_cache_lock = threading.Lock()
_fetch_locks: dict[str, threading.Lock] = {}
_preloading: set[str] = set()
_trend_cache: dict[
    str, tuple[float, dict[int, tuple[ChampionTrend, ...]]]
] = {}


def _fetch_lock(key: str) -> threading.Lock:
    """Per-URL lock that coalesces concurrent cache misses."""
    with _cache_lock:
        return _fetch_locks.setdefault(key, threading.Lock())


def opgg_trends_url(role: str) -> str:
    """Return OP.GG's global champion listing for one role."""
    if role not in _TREND_ROLES:
        raise ValueError("Unsupported OP.GG trends role")
    return f"https://op.gg/lol/champions?position={role}&region=global&hl=en_US"


def parse_role_champions(html: str, role: str) -> tuple[tuple[str, str], ...]:
    """Extract every champion in the selected OP.GG role table."""
    expected = role.upper()
    champions = {
        internal_id: name
        for internal_id, name, position in _ROLE_CHAMPION_PATTERN.findall(html)
        if position == expected
    }
    if not champions:
        raise OPGGError("OP.GG returned a role page without champions")
    return tuple((name, internal_id) for internal_id, name in champions.items())


def parse_game_length_win_rates(html: str) -> dict[int, float]:
    """Extract a champion's win rate at every OP.GG game-length timestamp."""
    rates = {
        int(game_length): float(rate)
        for game_length, rate in _GAME_LENGTH_PATTERN.findall(html)
    }
    if not rates:
        raise OPGGError("OP.GG returned no win rates by game length")
    return rates


def _fetch_champion_time_curve(
    role: str, name: str, internal_id: str
) -> tuple[str, str, dict[int, float]]:
    """Fetch one champion's Trends tab, retrying one transient failure."""
    url = (
        f"https://op.gg/lol/champions/{internal_id}/trends/{role}"
        "?region=global&hl=en_US"
    )
    for attempt in range(2):
        try:
            response = _session.get(
                url,
                timeout=_TIMEOUT_SECONDS,
                headers={"User-Agent": "VibeCode Bot/1.0"},
            )
            response.raise_for_status()
            return name, internal_id, parse_game_length_win_rates(response.text)
        except (requests.RequestException, OPGGError):
            if attempt:
                raise
    raise OPGGError("OP.GG champion trend request failed")


def _cached_trends(role: str, max_age: float) -> dict[int, tuple[ChampionTrend, ...]] | None:
    """A role's saved scan, unless it is older than ``max_age`` seconds."""
    with _cache_lock:
        cached = _trend_cache.get(opgg_trends_url(role))
    if cached and time.monotonic() - cached[0] < max_age:
        return cached[1]
    return None


def trends_ready(role: str) -> bool:
    """Whether ``fetch_champion_trends`` would answer without waiting for OP.GG."""
    return _cached_trends(role, _MAX_AGE_SECONDS) is not None


def fetch_champion_trends(role: str) -> dict[int, tuple[ChampionTrend, ...]]:
    """Every champion in a role, ranked by win rate at every game length.

    A scan reads one page per champion, so it is kept for an hour. For the next
    eleven it is still returned at once, while a new scan runs in the background.
    """
    cached = _cached_trends(role, _MAX_AGE_SECONDS)
    if cached is None:
        return _load_trends(role)
    preload_champion_trends((role,))
    return cached


def _load_trends(role: str) -> dict[int, tuple[ChampionTrend, ...]]:
    """Scan a role unless it is fresh; simultaneous callers share one scan."""
    url = opgg_trends_url(role)
    with _fetch_lock(url):
        cached = _cached_trends(role, _FRESH_SECONDS)
        if cached is not None:
            return cached
        trends = _scan_champion_trends(role)
        with _cache_lock:
            _trend_cache[url] = (time.monotonic(), trends)
        return trends


def preload_champion_trends(roles: Iterable[str]) -> threading.Thread | None:
    """Scan the roles that are not fresh, one at a time, in a background thread.

    Roles already queued are skipped. A failure is only logged and saves nothing.
    """
    with _cache_lock:
        queued = [role for role in roles if role not in _preloading]
        _preloading.update(queued)
    waiting = [role for role in queued if _cached_trends(role, _FRESH_SECONDS) is None]
    with _cache_lock:
        _preloading.difference_update(set(queued) - set(waiting))
    if not waiting:
        return None

    def load() -> None:
        """Load each role, whatever happens to the others."""
        for role in waiting:
            try:
                _load_trends(role)
            except Exception as error:
                LOGGER.info("Could not preload OP.GG %s trends: %s", role, error)
            finally:
                with _cache_lock:
                    _preloading.discard(role)

    thread = threading.Thread(target=load, name="opgg-preload", daemon=True)
    thread.start()
    return thread


def _scan_champion_trends(role: str) -> dict[int, tuple[ChampionTrend, ...]]:
    """Read a role's champion list, then each champion's Trends page."""
    url = opgg_trends_url(role)
    LOGGER.info("Fetching OP.GG champion trends from %s", url)
    try:
        response = _session.get(
            url,
            timeout=_TIMEOUT_SECONDS,
            headers={"User-Agent": "VibeCode Bot/1.0"},
        )
        response.raise_for_status()
        champions = parse_role_champions(response.text, role)
    except (requests.RequestException, OPGGError, ValueError) as error:
        LOGGER.warning("Could not fetch OP.GG champion trends from %s: %s", url, error)
        if isinstance(error, OPGGError):
            raise
        raise OPGGError("OP.GG did not respond with a usable role list") from error

    results: dict[int, list[ChampionTrend]] = {}
    failures = 0
    with ThreadPoolExecutor(max_workers=8) as executor:
        futures = {
            executor.submit(_fetch_champion_time_curve, role, name, internal_id): name
            for name, internal_id in champions
        }
        for future in as_completed(futures):
            try:
                name, internal_id, rates = future.result()
            except (requests.RequestException, OPGGError, ValueError) as error:
                failures += 1
                LOGGER.warning(
                    "Could not fetch OP.GG time trends for %s: %s",
                    futures[future],
                    error,
                )
                continue
            for game_length, win_rate in rates.items():
                results.setdefault(game_length, []).append(
                    ChampionTrend(name, internal_id, win_rate)
                )
    if failures:
        raise OPGGError(
            f"OP.GG returned incomplete game-length data for {failures} champion(s)"
        )
    if not results:
        raise OPGGError("OP.GG returned no champion win rates by game length")
    trends = {
        game_length: tuple(
            sorted(rows, key=lambda row: (-row.win_rate, row.name))
        )
        for game_length, rows in results.items()
    }
    LOGGER.info(
        "Scanned %d/%d OP.GG %s champions across %d timestamps",
        len(champions) - failures,
        len(champions),
        role,
        len(trends),
    )
    return trends

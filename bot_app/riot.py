"""Riot API client: rate limiting, bounded retries, caching, typed endpoints.

Replaces the three near-identical ``requests.get`` wrappers the previous
layout carried (``core.riot_get``, ``tracker._riot_get``,
``live_game._active_game``), each of which retried 429s in an *unbounded*
loop — a persistent 429 or a malformed ``Retry-After`` parked the polling
thread forever.

Three changes carry most of the throughput win:

* one pooled :class:`requests.Session` instead of a fresh connection (and TLS
  handshake) per call;
* short-TTL response caching, so the ten-player column builders stop
  re-resolving the same riot ids and league entries on every announcement;
* one league-entries request serving both Solo/Duo and Flex, instead of the
  two identical requests ``update_all_rank_snapshots`` used to issue per
  account.
"""

from __future__ import annotations

import logging
import random
import threading
import time
from typing import Any, Callable, Sequence, TypeVar
from urllib.parse import quote

import requests
from requests.adapters import HTTPAdapter

from .config import get_settings
from .history import MATCH_LIST_START
from .fetch_share import SingleFlight, kept_answers
from .match_cache import MatchCache, get_match_cache
from .rate_limit import RateLimiter, method_key
from .request_priority import RequestPriority, current_priority
from .routing import DEFAULT_PLATFORM, account_route, lookup_attempts, match_route

LOGGER = logging.getLogger(__name__)

T = TypeVar("T")


_NOT_FOUND = object()


class RiotAPIError(RuntimeError):
    """A Riot API request failed after exhausting its retries."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        """Initialize the instance."""
        super().__init__(message)
        self.status_code = status_code


class RiotUnavailableError(RiotAPIError):
    """Riot could not say whether a player exists; the text is the reply."""

    def __init__(self, *, status_code: int | None = None) -> None:
        """Use the one message shown for every such failure."""
        super().__init__(
            "Riot is having trouble right now. Try again in a minute.", status_code=status_code
        )


class TTLCache:
    """Small thread-safe TTL cache.

    Sized rather than unbounded so a long-running process can't accumulate an
    entry per puuid it has ever seen.
    """

    def __init__(self, ttl_seconds: float, max_entries: int = 2048) -> None:
        """Initialize the instance."""
        self._ttl = ttl_seconds
        self._max_entries = max_entries
        self._entries: dict[Any, tuple[float, Any]] = {}
        self._lock = threading.Lock()
        self._pending: dict[Any, tuple[threading.Event, RequestPriority]] = {}

    def get_or_set(
        self, key: Any, produce: Callable[[], T], *, cache_none: bool = False
    ) -> T:
        """Return the cached value, producing it once for concurrent callers.

        An interaction does not wait for a background producer, which may be
        far back in the Riot queue; it fetches the value itself.
        """
        priority = current_priority()
        while True:
            now = time.monotonic()
            with self._lock:
                hit = self._entries.get(key)
                if hit is not None and hit[0] > now:
                    return hit[1]
                pending = self._pending.get(key)
                if pending is None or priority < pending[1]:
                    pending = (threading.Event(), priority)
                    self._pending[key] = pending
                    producer = True
                else:
                    producer = False

            if not producer:
                pending[0].wait()
                continue

            try:
                value = produce()
                if value is not None or cache_none:
                    with self._lock:
                        if len(self._entries) >= self._max_entries:
                            self._evict_expired(now)
                        self._entries[key] = (time.monotonic() + self._ttl, value)
                return value
            finally:
                with self._lock:
                    if self._pending.get(key) is pending:
                        del self._pending[key]
                    pending[0].set()

    def _evict_expired(self, now: float) -> None:
        """Handle expired."""
        expired = [
            key for key, (deadline, _) in self._entries.items() if deadline <= now
        ]
        for key in expired:
            del self._entries[key]
        if len(self._entries) >= self._max_entries:
            for key in list(self._entries)[: self._max_entries // 4]:
                del self._entries[key]

    def invalidate(self, key: Any) -> None:
        """Handle invalidate."""
        with self._lock:
            self._entries.pop(key, None)

    def clear(self) -> None:
        """Handle clear."""
        with self._lock:
            self._entries.clear()


def _retry_after_seconds(response: requests.Response, default: float) -> float:
    """Handle after seconds."""
    raw = response.headers.get("Retry-After")
    if raw is None:
        return default
    try:
        return min(max(float(raw), 0.0), 120.0)
    except ValueError:
        return default


class RiotClient:
    """Thread-safe client for the Riot Games API."""

    _flights = SingleFlight()  # Match requests in progress, shared by every caller.

    def __init__(self, match_cache: MatchCache | None = None) -> None:
        """Initialize the instance."""
        settings = get_settings()
        self._api_key = settings.riot_api_key
        self._tft_api_key = settings.tft_api_key
        self._timeout = settings.request_timeout_seconds
        self._max_retries = settings.max_retries
        # Riot counts each key separately in each region, so every pair has its
        # own budget; sharing one made regions and keys use up each other's.
        self._limiters: dict[tuple[str, str], RateLimiter] = {}
        self._limiters_lock = threading.Lock()
        self._limiter_options = {
            "limits": settings.riot_rate_limits,
            "margin": settings.riot_rate_limit_margin_seconds,
            "background_share": settings.riot_background_share,
            "background_max_wait": settings.riot_background_max_wait_seconds,
        }
        self._match_cache = (
            match_cache or get_match_cache() if settings.match_cache_enabled else None
        )

        self._session = requests.Session()

        adapter = HTTPAdapter(pool_connections=8, pool_maxsize=16)
        self._session.mount("https://", adapter)
        self._session.headers.update(
            {"X-Riot-Token": self._api_key, "Accept": "application/json"}
        )

        self._riot_id_cache = TTLCache(ttl_seconds=6 * 3600)
        self._summoner_cache = TTLCache(ttl_seconds=600)
        self._league_cache = TTLCache(ttl_seconds=60)
        self._timeline_cache = TTLCache(ttl_seconds=6 * 3600, max_entries=32)

    def _limiter_for(self, host: str, api_key: str | None = None) -> RateLimiter:
        """The budget for the key a request will use on one routing host.

        When both settings hold the same key there is only one real quota per
        host, so League and TFT share it.
        """
        is_tft = bool(api_key) and api_key == self._tft_api_key and api_key != self._api_key
        name = ("tft" if is_tft else "league", host.lower())
        with self._limiters_lock:
            limiter = self._limiters.get(name)
            if limiter is None:
                limiter = RateLimiter(**self._limiter_options, label=" ".join(name))
                self._limiters[name] = limiter
            return limiter

    def _get(
        self,
        host: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        none_on_404: bool = False,
        api_key: str | None = None,
    ) -> Any:
        """GET a Riot endpoint, honouring rate limits and retrying transient failures.

        Raises :class:`RiotAPIError` once the retry budget is spent, rather
        than looping indefinitely. An application 429 pauses this key and host
        for everyone, a method 429 only that endpoint, and any other 429 only
        this request.
        """
        url = f"https://{host}.api.riotgames.com{path}"
        last_error: str = "no attempt made"
        last_status: int | None = None

        LOGGER.debug("GET %s params=%s", path, params)
        limiter = self._limiter_for(host, api_key)
        priority = current_priority()
        method = method_key(path)
        start = time.monotonic()
        for attempt in range(self._max_retries):
            limiter.acquire(priority, method=method, since=start)
            try:
                response = self._session.get(
                    url,
                    params=params,
                    timeout=self._timeout,
                    headers={"X-Riot-Token": api_key} if api_key else None,
                )
            except requests.RequestException as error:
                last_error = str(error)
                last_status = None
                LOGGER.debug("GET %s failed (attempt %d): %s", path, attempt + 1, error)
                time.sleep(self._backoff(attempt))
                continue

            limiter.observe(
                response.headers.get("X-App-Rate-Limit"),
                response.headers.get("X-App-Rate-Limit-Count"),
            )

            if response.status_code == 404 and none_on_404:
                return _NOT_FOUND

            if response.status_code == 429:
                last_error, last_status = "HTTP 429", 429
                delay = _retry_after_seconds(response, self._backoff(attempt))
                kind = str(response.headers.get("X-Rate-Limit-Type") or "unspecified").lower()
                LOGGER.info(
                    "Riot returned 429 (%s) on %s %s; retrying in %.1fs", kind, host, method, delay
                )
                if kind == "application":
                    limiter.pause(delay)
                elif kind == "method":
                    limiter.pause(delay, method=method)
                else:
                    time.sleep(delay)
                continue

            if response.status_code >= 500:
                last_error = f"HTTP {response.status_code}"
                last_status = response.status_code
                LOGGER.debug(
                    "GET %s got %s (attempt %d); retrying", path, last_error, attempt + 1
                )
                time.sleep(self._backoff(attempt))
                continue

            if response.status_code >= 400:
                raise RiotAPIError(
                    f"GET {response.url or url} returned HTTP {response.status_code}",
                    status_code=response.status_code,
                )

            try:
                payload = response.json()
            except ValueError as error:
                raise RiotAPIError(
                    f"GET {response.url or url} returned malformed JSON: {error}"
                ) from error
            LOGGER.debug(
                "GET %s -> %d in %.2fs (attempt %d)",
                path,
                response.status_code,
                time.monotonic() - start,
                attempt + 1,
            )
            return payload

        raise RiotAPIError(
            f"GET {url} failed after {self._max_retries} attempts: {last_error}",
            status_code=last_status,
        )

    @staticmethod
    def _backoff(attempt: int) -> float:
        """Exponential backoff with jitter, capped so a retry never stalls a poll."""
        return min(0.5 * (2**attempt), 8.0) * (0.75 + random.random() * 0.5)

    def _require_tft_api_key(self) -> str:
        """Return the independent TFT key or fail without using the League key."""
        if not self._tft_api_key:
            raise RiotAPIError("TFT_API_KEY is required for TFT commands and polling")
        return self._tft_api_key

    def riot_id(
        self, puuid: str, server: str = DEFAULT_PLATFORM, *, refresh: bool = False
    ) -> str | None:
        """``Name#Tag`` for a puuid. Cached — riot ids change rarely.

        ``refresh`` bypasses the cache, for the roster-refresh command whose
        entire job is to notice name changes.
        """
        if not puuid:
            return None
        if refresh:
            self._riot_id_cache.invalidate(("riot_id", puuid))

        def fetch() -> str | None:
            """Fetch one item for the enclosing operation."""
            route = account_route(server)
            if route is None:
                LOGGER.warning(
                    "Unknown platform %r; cannot resolve puuid %s", server, puuid
                )
                return None
            try:
                account = self._get(
                    route, f"/riot/account/v1/accounts/by-puuid/{puuid}"
                )
            except RiotAPIError as error:
                LOGGER.warning("Could not resolve puuid %s: %s", puuid, error)
                return None
            game_name = account.get("gameName")
            tag_line = account.get("tagLine")
            return f"{game_name}#{tag_line}" if game_name and tag_line else None

        return self._riot_id_cache.get_or_set(("riot_id", puuid), fetch)

    def puuid(self, summoner: str, tag: str, server: str) -> str | None:
        """Resolve a ``Name``/``Tag`` pair to a puuid, or None if Riot has no such ID.

        HTTP 404 and 400 (a malformed ID) are answers about the ID. Any other
        failure, including a rejected API key, raises ``RiotUnavailableError``.
        """
        route = account_route(server)
        if route is None:
            LOGGER.warning(
                "Unknown platform %r; cannot resolve %s#%s", server, summoner, tag
            )
            return None
        try:
            account = self._get(
                route,
                f"/riot/account/v1/accounts/by-riot-id/{quote(summoner)}/{quote(tag)}",
            )
        except RiotAPIError as error:
            LOGGER.warning(
                "Could not resolve %s#%s on %s: %s", summoner, tag, server, error
            )
            if error.status_code in (400, 404):
                return None
            raise RiotUnavailableError(status_code=error.status_code) from error
        return account.get("puuid")

    def tft_puuid(self, summoner: str, tag: str, server: str) -> str | None:
        """Resolve a TFT Riot ID with the separately configured TFT API key."""
        route = account_route(server)
        if route is None:
            return None
        api_key = self._require_tft_api_key()
        try:
            account = self._get(
                route,
                f"/riot/account/v1/accounts/by-riot-id/{quote(summoner)}/{quote(tag)}",
                api_key=api_key,
            )
        except RiotAPIError as error:
            LOGGER.warning("Could not resolve TFT account %s#%s: %s", summoner, tag, error)
            return None
        return account.get("puuid")

    def tft_riot_id(self, puuid: str, server: str) -> str | None:
        """Return ``Name#Tag`` for a TFT PUUID using the TFT API key."""
        if not puuid:
            return None
        api_key = self._require_tft_api_key()

        def fetch() -> str | None:
            route = account_route(server)
            if route is None:
                return None
            try:
                account = self._get(
                    route,
                    f"/riot/account/v1/accounts/by-puuid/{puuid}",
                    api_key=api_key,
                )
            except RiotAPIError as error:
                LOGGER.warning("Could not resolve TFT puuid %s: %s", puuid, error)
                return None
            game_name = account.get("gameName")
            tag_line = account.get("tagLine")
            return f"{game_name}#{tag_line}" if game_name and tag_line else None

        return self._riot_id_cache.get_or_set(("tft_riot_id", puuid), fetch)

    def tft_summoner(self, puuid: str, server: str) -> dict[str, Any] | None:
        """Return the platform-specific TFT summoner record for a PUUID."""
        api_key = self._require_tft_api_key()
        try:
            result = self._get(
                server,
                f"/tft/summoner/v1/summoners/by-puuid/{puuid}",
                none_on_404=True,
                api_key=api_key,
            )
        except RiotAPIError as error:
            LOGGER.warning("Could not fetch TFT summoner %s on %s: %s", puuid, server, error)
            return None
        return None if result is _NOT_FOUND else result

    def tft_home_platform(
        self, puuid: str, candidates: Sequence[str]
    ) -> str | None:
        """First candidate platform that hosts the separately resolved TFT PUUID."""
        for candidate in candidates:
            if self.tft_summoner(puuid, candidate):
                return candidate
        return None

    def home_platform(self, puuid: str, candidates: Sequence[str]) -> str | None:
        """First candidate platform that actually hosts ``puuid``.

        ``puuid`` alone can't say where an account lives: account-v1 is routed
        regionally but answers for every region, so a riot-id lookup resolves
        even against the wrong route. Summoner-v4 *is* per-platform, so probing
        it is what distinguishes an NA account from an EUW or KR one.
        """
        for candidate in candidates:
            if self.summoner(puuid, candidate):
                LOGGER.debug("Home platform for %s resolved to %s", puuid, candidate)
                return candidate
        LOGGER.debug("Home platform for %s not found among %s", puuid, candidates)
        return None

    def summoner(self, puuid: str, server: str) -> dict[str, Any] | None:
        """Summoner record (level, profile icon). Cached briefly."""
        if not puuid:
            return None

        def fetch() -> dict[str, Any] | None:
            """Fetch one item for the enclosing operation."""
            try:
                return self._get(server, f"/lol/summoner/v4/summoners/by-puuid/{puuid}")
            except RiotAPIError as error:
                LOGGER.warning("Could not fetch summoner %s: %s", puuid, error)
                return None

        return self._summoner_cache.get_or_set(("summoner", server, puuid), fetch)

    def summoner_level(self, puuid: str, server: str) -> int | None:
        """Handle level."""
        record = self.summoner(puuid, server)
        return record.get("summonerLevel") if record else None

    def profile_icon_id(self, puuid: str, server: str) -> int | None:
        """Handle icon id."""
        record = self.summoner(puuid, server)
        return record.get("profileIconId") if record else None

    def league_entries(self, puuid: str, server: str) -> list[dict[str, Any]] | None:
        """Every ranked entry for an account, or None if the fetch failed.

        Cached for a minute so building a ten-player rank column costs one
        request per player instead of one per player *per queue*.
        """
        if not puuid:
            return None

        def fetch() -> list[dict[str, Any]] | None:
            """Fetch one item for the enclosing operation."""
            try:
                return self._get(server, f"/lol/league/v4/entries/by-puuid/{puuid}")
            except RiotAPIError as error:
                LOGGER.warning(
                    "Could not fetch league entries for %s: %s", puuid, error
                )
                return None

        return self._league_cache.get_or_set(("league", server, puuid), fetch)

    def tft_league_entries(
        self, puuid: str, server: str
    ) -> list[dict[str, Any]] | None:
        """Every TFT ranked entry for a PUUID, using the separate TFT API key.

        Returns ``None`` when the fetch fails and ``[]`` when the account
        simply has no TFT ranked standing, so callers can tell "no rank" from
        "could not check".
        """
        if not puuid:
            return None
        api_key = self._require_tft_api_key()
        try:
            result = self._get(
                server,
                f"/tft/league/v1/by-puuid/{puuid}",
                none_on_404=True,
                api_key=api_key,
            )
        except RiotAPIError as error:
            LOGGER.warning(
                "Could not fetch TFT league entries for %s on %s: %s",
                puuid,
                server,
                error,
            )
            return None
        if result is _NOT_FOUND or result is None:
            return []
        return result

    def apex_league(self, tier: str, queue_type: str, server: str) -> dict[str, Any]:
        """One apex league's entries: ``tier`` is challenger/grandmaster/master.

        Used only by the offline laning-phase-counter-pick harvester
        (:mod:`bot_app.lane_matchups.collect`) to seed its snowball crawl from
        a known skill tier, per PLAN.md §7. Not called from any live-tracking
        path.
        """
        return self._get(server, f"/lol/league/v4/{tier}leagues/by-queue/{queue_type}")

    def match_ids(
        self, puuid: str, server: str, *, start: int = 0, count: int = 20,
        start_time: int | None = None, end_time: int | None = None,
    ) -> list[str]:
        """Return a Match-V5 history page, optionally bounded by epoch seconds.

        Games before ``MATCH_LIST_START`` are never listed.
        """
        start_time = max(start_time or 0, MATCH_LIST_START)
        if end_time is not None and end_time <= start_time:
            return []
        route = match_route(server)
        if route is None:
            LOGGER.warning("Unknown platform %r; cannot list matches", server)
            return []
        params = {"start": start, "count": count, "startTime": start_time}
        if end_time is not None:
            params["endTime"] = end_time
        return self._once(
            ("match ids", route, puuid, *sorted(params.items())),
            lambda: self._get(
                route,
                f"/lol/match/v5/matches/by-puuid/{puuid}/ids",
                params=params,
            ),
        )

    def _once(self, key: tuple, produce: Callable[[], Any]) -> Any:
        """Share a request in progress, and keep its answer for queued scans."""
        kept = kept_answers()
        if kept is not None and key in kept:
            return kept[key]
        value = self._flights.run(key, produce)
        if kept is not None:
            kept[key] = value
        return value

    def match(self, match_id: str, server: str) -> dict[str, Any]:
        """Return one finished match: saved, or asked of Riot once however many want it."""
        kept = kept_answers()
        if kept is not None and ("match", match_id) in kept:
            return kept[("match", match_id)]
        return self._flights.run(("match", match_id), lambda: self._saved_or_fetched(match_id, server))

    def _saved_or_fetched(self, match_id: str, server: str) -> dict[str, Any]:
        if self._match_cache is not None:
            cached = self._match_cache.get(match_id)
            if cached is not None:
                LOGGER.debug("Match cache hit for %s", match_id)
                return cached
        route = match_route(server) or match_route(DEFAULT_PLATFORM)
        if route is None:
            raise RiotAPIError(f"No match-v5 route is configured for {server!r}.")
        LOGGER.info("Fetching match %s from Riot API", match_id)
        payload = self._get(route, f"/lol/match/v5/matches/{quote(match_id, safe='')}")
        saved = self._match_cache is not None and self._match_cache.put(match_id, server, payload)
        kept = kept_answers()
        if not saved and kept is not None:  # Otherwise a queued scan would ask again.
            kept[("match", match_id)] = payload
        return payload

    def match_timeline(self, match_id: str, server: str) -> dict[str, Any]:
        """Return an immutable Match-V5 timeline, backed by ``MatchCache``."""
        def fetch() -> dict[str, Any]:
            if self._match_cache is not None:
                cached = self._match_cache.get_timeline(match_id)
                if cached is not None:
                    LOGGER.debug("Timeline cache hit for %s", match_id)
                    return cached
            route = match_route(server) or match_route(DEFAULT_PLATFORM)
            if route is None:
                raise RiotAPIError(f"No match-v5 route is configured for {server!r}.")
            LOGGER.info("Fetching timeline %s from Riot API", match_id)
            payload = self._get(route, f"/lol/match/v5/matches/{quote(match_id, safe='')}/timeline")
            if self._match_cache is not None:
                self._match_cache.put_timeline(match_id, payload)
            return payload

        return self._timeline_cache.get_or_set(("timeline", match_id), fetch)

    def active_game(self, puuid: str, server: str) -> dict[str, Any] | None:
        """The player's live game, or None when they aren't in one."""
        result = self._get(
            server,
            f"/lol/spectator/v5/active-games/by-summoner/{puuid}",
            none_on_404=True,
        )
        return None if result is _NOT_FOUND else result

    def tft_match_ids(
        self, puuid: str, server: str, *, start: int = 0, count: int = 20
    ) -> list[str]:
        """Return one TFT Match-V1 history page for an account."""
        route = match_route(server)
        if route is None:
            LOGGER.warning("Unknown platform %r; cannot list TFT matches", server)
            return []
        return self._get(
            route,
            f"/tft/match/v1/matches/by-puuid/{puuid}/ids",
            params={"start": start, "count": count},
            api_key=self._require_tft_api_key(),
        )

    def tft_match(self, match_id: str, server: str) -> dict[str, Any]:
        """Return a completed TFT match, saved ones first, then Riot's Match-V1."""
        if self._match_cache is not None:
            cached = self._match_cache.get_tft(match_id)
            if cached is not None:
                LOGGER.debug("TFT match cache hit for %s", match_id)
                return cached
        route = match_route(server) or match_route(DEFAULT_PLATFORM)
        if route is None:
            raise RiotAPIError(f"No TFT match route is configured for {server!r}.")
        LOGGER.info("Fetching TFT match %s from Riot API", match_id)
        payload = self._get(
            route,
            f"/tft/match/v1/matches/{quote(match_id, safe='')}",
            api_key=self._require_tft_api_key(),
        )
        if self._match_cache is not None:
            self._match_cache.put_tft(match_id, payload)
        return payload

    def tft_active_game(self, puuid: str, server: str) -> dict[str, Any] | None:
        """The player's live TFT game, or None when they are not in one."""
        result = self._get(
            server,
            f"/lol/spectator/tft/v5/active-games/by-puuid/{puuid}",
            none_on_404=True,
            api_key=self._require_tft_api_key(),
        )
        return None if result is _NOT_FOUND else result

    def champion_masteries(self, puuid: str, server: str) -> list[dict[str, Any]]:
        """Handle masteries."""
        return self._get(
            server, f"/lol/champion-mastery/v4/champion-masteries/by-puuid/{puuid}"
        )

    def top_champion_masteries(
        self, puuid: str, server: str, *, count: int = 3
    ) -> list[dict[str, Any]]:
        """Handle champion masteries."""
        return self._get(
            server,
            f"/lol/champion-mastery/v4/champion-masteries/by-puuid/{puuid}/top",
            params={"count": count},
        )

    def champion_mastery(
        self, puuid: str, server: str, champion_id: int
    ) -> dict[str, Any] | None:
        """Handle mastery."""
        result = self._get(
            server,
            f"/lol/champion-mastery/v4/champion-masteries/by-puuid/{puuid}/by-champion/{champion_id}",
            none_on_404=True,
        )
        return None if result is _NOT_FOUND else result

    def champion_rotation(self, server: str = DEFAULT_PLATFORM) -> list[int]:
        """Handle rotation."""
        payload = self._get(server, "/lol/platform/v3/champion-rotations")
        return payload.get("sr", payload.get("freeChampionIds", []))

    def platform_status(self, server: str) -> dict[str, Any]:
        """Handle status."""
        return self._get(server, "/lol/status/v4/platform-data")


def find_puuid(client: RiotClient, name: str, tag: str | None, server: str | None) -> str | None:
    """Try each of ``lookup_attempts`` until one names a player; None if none exists.

    Without a typed tag every attempt is a different Riot ID, so one that could
    not be checked ends the lookup rather than settling on a later player. A typed
    tag is the same ID on every route, so a later route may still find it.
    """
    trouble: RiotUnavailableError | None = None
    for tried_tag, platform in lookup_attempts(tag, server):
        try:
            puuid = client.puuid(name, tried_tag, platform)
        except RiotUnavailableError as error:
            if not tag:
                raise
            trouble = trouble or error
            continue
        if puuid:
            LOGGER.debug("Resolved %s#%s through %s", name, tried_tag, platform)
            return puuid
    if trouble is not None:
        raise trouble
    return None


_client: RiotClient | None = None
_client_lock = threading.Lock()


def get_client() -> RiotClient:
    """The process-wide client, created on first use."""
    global _client
    if _client is None:
        with _client_lock:
            if _client is None:
                LOGGER.info("Creating process-wide Riot API client")
                _client = RiotClient()
    return _client

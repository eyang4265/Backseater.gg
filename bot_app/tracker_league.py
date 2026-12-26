"""Collect new League matches and live lobbies."""

from __future__ import annotations

import logging
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Collection

from . import catch_up, deliveries
from .announce import (
    LiveGameAnnouncement,
    MatchAnnouncement,
    TrackedPlayer,
    format_live_game,
    format_match,
    live_game_key_from_match_id,
)
from .live_roles import log_live_role_result
from .config import get_settings
from .queues import (
    CLASH_QUEUE_IDS,
    LIMITED_RESULT_QUEUE_IDS,
    RANKED_QUEUE_IDS,
    STAY_TO_END_QUEUE_IDS,
)
from .history import is_remake
from .ranks import RankSnapshot, fetch_ranks, lp_change
from .request_priority import carry_priority
from .riot import RiotAPIError, get_client
from .store import (
    Account,
    PlayerState,
    load_accounts,
    load_embed_button_states,
    load_live_game_messages,
    load_live_game_snapshots,
    load_live_game_state,
    load_processed_match_ids,
    load_teammates,
    load_tracker_state,
    league_state_transaction,
    save_live_game_state,
    remember_processed_match_ids,
    save_tracker_state,
)
from .tracker_missed import MissedGames, teammate_change_is_certain
from .tracker_ranks import _FETCH_WORKERS

LOGGER = logging.getLogger(__name__)

MATCH_LOOKBACK = 20

# A lobby still "live" after this long is no longer trusted to be running.
_LONGEST_TRUSTED_GAME_SECONDS = 60 * 60

# Match polls that ask for an ended lobby's result before leaving it to history.
_ENDED_LOBBY_ATTEMPTS = 3

# A history read this long after a lobby was first seen also lists the games
# before it, which Riot can publish late.
_HISTORY_SETTLE_SECONDS = 5 * 60


@dataclass
class _LiveSighting:
    """When Spectator first and last confirmed a lobby, and its queue.

    ``settled`` holds when each player's history was last read successfully,
    counting only reads late enough to include every earlier game.
    """

    first_seen: float
    last_seen: float
    queue_id: int | None
    settled: dict[str, float] = field(default_factory=dict)


@dataclass
class _EndedLobby:
    """Accounts whose lobby just ended, and remaining direct result requests."""

    discord_ids: set[str]
    attempts: int = _ENDED_LOBBY_ATTEMPTS


class _LobbyWatch:
    """In-memory evidence that a lobby is running or has just ended.

    It also remembers each player's latest lobby, so players who queue together
    are checked through one of them first. Asking for a running game's result
    only wastes a request. Without recent evidence, such as after a restart or
    failed live polls, callers ask anyway.
    Only the two League collectors use this, both under the League state lock.
    """

    def __init__(self) -> None:
        self.live: dict[str, _LiveSighting] = {}
        self.ended: dict[str, _EndedLobby] = {}
        self.latest: dict[str, str] = {}

    def clear(self) -> None:
        """Forget everything, as after a restart."""
        self.live.clear()
        self.ended.clear()
        self.latest.clear()

    def confirm(self, key: str, queue_id: int | None) -> None:
        """Record that Spectator just reported this lobby."""
        now = time.monotonic()
        seen = self.live.setdefault(key, _LiveSighting(now, now, queue_id))
        seen.last_seen, seen.queue_id = now, queue_id
        self.ended.pop(key, None)

    def retire(self, previous: dict[str, str], current: dict[str, str]) -> None:
        """Queue result requests for lobbies no tracked account is in any more."""
        remaining = set(current.values())
        for discord_id, key in previous.items():
            if key not in remaining:
                self.ended.setdefault(key, _EndedLobby(set())).discord_ids.add(discord_id)
        for key in set(self.live) - remaining:
            del self.live[key]

    def is_running(self, key: str) -> bool:
        """Whether a result request would certainly be too early.

        Clash results can be available directly but not in match history, so
        Clash lobbies are always worth asking about.
        """
        seen = self.live.get(key)
        if seen is None or seen.queue_id is None or seen.queue_id in CLASH_QUEUE_IDS:
            return False
        now = time.monotonic()
        return (
            now - seen.last_seen < 2 * get_settings().poll_interval_seconds
            and now - seen.first_seen < _LONGEST_TRUSTED_GAME_SECONDS
        )

    def history_read(self, key: str, discord_id: str) -> None:
        """Record a successful history read for a player in a running lobby."""
        seen = self.live.get(key)
        now = time.monotonic()
        if seen is not None and now - seen.first_seen >= _HISTORY_SETTLE_SECONDS:
            seen.settled[discord_id] = now

    def is_settled(self, key: str, discord_id: str) -> bool:
        """Whether this lobby's game is the only one the player can be missing."""
        seen = self.live.get(key)
        return seen is not None and discord_id in seen.settled

    def covered_histories(self, live_state: dict[str, str]) -> set[str]:
        """Players whose history one lobby mate can answer for in this poll.

        Only a confirmed running game that nobody can leave early counts, and
        only for players whose earlier games are all known. One player per lobby
        stays out, the one read longest ago, so its end is still noticed here.
        """
        lobbies: dict[str, list[str]] = {}
        for discord_id, key in live_state.items():
            lobbies.setdefault(key, []).append(discord_id)
        covered: set[str] = set()
        for key, members in lobbies.items():
            if not self.is_running(key) or self.live[key].queue_id not in STAY_TO_END_QUEUE_IDS:
                continue
            settled = self.live[key].settled
            known = sorted(filter(settled.__contains__, members), key=settled.__getitem__)
            covered.update(known if len(known) < len(members) else known[1:])
        return covered

    def take_ended(self) -> dict[str, set[str]]:
        """Ended lobbies to ask about in this poll, spending one attempt each."""
        due = {key: lobby.discord_ids for key, lobby in self.ended.items()}
        for key in due:
            self.ended[key].attempts -= 1
            if self.ended[key].attempts <= 0:
                del self.ended[key]
        return due


_LOBBIES = _LobbyWatch()

# Whether Riot answered for at least one account in the latest check of each kind.
_ANSWERED = {"live": False, "matches": False}


def riot_answered(kind: str) -> bool:
    """Whether the latest ``live`` or ``matches`` check could read any account.

    One unreadable account does not void a check; daily recaps wait while all are.
    """
    return _ANSWERED[kind]


def live_lobbies() -> dict[str, dict[str, Any]]:
    """Return each running lobby's announced players and start in ms, by match ID."""
    accounts = load_accounts()
    snapshots = load_live_game_snapshots()
    lobbies: dict[str, dict[str, Any]] = {}
    for discord_id, key in load_live_game_state().items():
        match_id = _match_id_from_live_key(key)
        if match_id is None or discord_id not in accounts:
            continue
        payload = snapshots.get(key, {})
        lobby = lobbies.setdefault(match_id, {
            "players": {str(puuid) for puuid in payload.get("highlight_puuids", []) if puuid},
            "start_ms": payload.get("game", {}).get("gameStartTime") or None,
        })
        lobby["players"].add(accounts[discord_id].puuid)
    return lobbies


def _teammate_state_key(puuid: str) -> str:
    """Stable tracker-state key for a teammate that is never independently polled."""
    return f"teammate:{puuid}"


def _match_id_from_live_key(key: str) -> str | None:
    """Convert a persisted ``platform:gameId`` lobby key to a Match-V5 id."""
    platform, separator, game_id = key.partition(":")
    if not separator or not platform or not game_id.isdigit():
        return None
    return f"{platform}_{game_id}"


@dataclass
class _AccountPoll:
    """One account's unseen matches, and how much of its history was read.

    ``history_skipped`` means a lobby mate answered for it. ``lp_uncertain``
    means its history failed to load and may hold another new game.
    """

    account: Account
    state: PlayerState
    new_match_ids: list[str] = field(default_factory=list)
    match_sources: dict[str, str] = field(default_factory=dict)
    expected_pending_match_ids: set[str] = field(default_factory=set)
    finished_live_match_payloads: dict[str, dict[str, Any]] = field(default_factory=dict)
    live_key: str | None = None
    history_skipped: bool = False
    history_failed: bool = False
    lp_uncertain: bool = False


@dataclass(frozen=True)
class _PendingRank:
    poll: _AccountPoll
    queue_id: int
    snapshot: RankSnapshot
    participant: dict[str, Any]
    attributable: bool
    recorded: bool = True  # Otherwise only the baseline moves: this is not the rank after the game.


def _read_histories(polls: list[_AccountPoll], processed_match_ids: set[str]) -> None:
    """Add each account's unseen match ids from Match-V5 history, oldest first."""
    if not polls:
        return
    client = get_client()

    def fetch(poll: _AccountPoll) -> list[str] | None:
        """Fetch one item for the enclosing operation."""
        account = poll.account
        try:
            return client.match_ids(account.puuid, account.server, count=MATCH_LOOKBACK)
        except RiotAPIError as error:
            LOGGER.warning(
                "Could not fetch match ids for %s: %s", account.riot_id, error
            )
            return None

    with ThreadPoolExecutor(max_workers=min(_FETCH_WORKERS, len(polls))) as pool:
        histories = list(pool.map(carry_priority(fetch), polls))
    for poll, match_ids in zip(polls, histories):
        poll.history_skipped = False
        poll.history_failed = match_ids is None
        if match_ids is None:
            continue
        if poll.live_key is not None:
            _LOBBIES.history_read(poll.live_key, poll.account.discord_id)
        poll.new_match_ids.extend(
            match_id
            for match_id in reversed(match_ids)
            if match_id not in processed_match_ids and match_id not in poll.new_match_ids
        )


def _poll_accounts(
    accounts: dict[str, Account],
    state: dict[str, PlayerState],
    processed_match_ids: set[str],
) -> list[_AccountPoll]:
    """List each account's unseen match ids, oldest first.

    While a shared lobby is running, one of its players is asked for all of them
    (``_LobbyWatch.covered_histories``). If nobody in it could be read, the
    others are asked in the same poll.
    """
    if not accounts:
        return []
    live_state = load_live_game_state()
    covered = _LOBBIES.covered_histories(
        {discord_id: key for discord_id, key in live_state.items() if discord_id in accounts}
    )
    polls = [
        _AccountPoll(
            account=account,
            state=state.setdefault(account.discord_id, PlayerState()),
            live_key=live_state.get(account.discord_id),
            history_skipped=account.discord_id in covered,
        )
        for account in accounts.values()
    ]
    _read_histories([poll for poll in polls if not poll.history_skipped], processed_match_ids)
    answered = {
        poll.live_key
        for poll in polls
        if not poll.history_skipped and not poll.history_failed
    }
    _read_histories(
        [poll for poll in polls if poll.history_skipped and poll.live_key not in answered],
        processed_match_ids,
    )

    # Some modes (including ARAM: Mayhem and Clash) appear in Spectator-V5 but
    # are absent from Match-V5's by-PUUID id listing.  A live announcement
    # gives us the canonical platform/game id, so try that match directly once
    # the lobby has ended or can no longer be confirmed as running.
    # Recorded message keys remain available for one poll after a lobby ends,
    # which also covers the short delay before Match-V5 publishes the payload.
    active_candidates = {
        discord_id: match_id
        for discord_id, key in live_state.items()
        if (match_id := _match_id_from_live_key(key)) is not None
        and not _LOBBIES.is_running(key)
    }
    active_keys = set(live_state.values())
    stale_keys = set(load_live_game_messages()) - active_keys
    stale_announcement_candidates: dict[str, dict[str, Any]] = {}
    snapshots = load_live_game_snapshots()
    for key in stale_keys:
        payload = snapshots.get(key)
        match_id = _match_id_from_live_key(key)
        if payload is not None and match_id is not None:
            stale_announcement_candidates[match_id] = payload

    # Persistent component state predates dedicated live snapshots. Keep it as
    # a migration fallback for announcements posted before this feature deployed,
    # and query it only when a finished lobby has no snapshot.
    missing_snapshots = stale_keys - set(snapshots)
    records = (
        load_embed_button_states(kinds=("live_game",)) if missing_snapshots else ()
    )
    for record in records:
        payload = record.get("payload", {})
        game = payload.get("game", {}) if isinstance(payload, dict) else {}
        platform = game.get("platformId") or game.get("platform")
        game_id = game.get("gameId")
        if not platform or game_id is None:
            continue
        key = f"{platform}:{game_id}"
        if key not in stale_keys:
            continue
        match_id = _match_id_from_live_key(key)
        if match_id is None:
            continue
        stale_announcement_candidates.setdefault(match_id, payload)
    ended_candidates = {
        match_id: discord_ids
        for key, discord_ids in _LOBBIES.take_ended().items()
        if (match_id := _match_id_from_live_key(key)) is not None
    }
    for poll in polls:
        active_match_id = active_candidates.get(poll.account.discord_id)
        if (
            active_match_id is not None
            and active_match_id not in processed_match_ids
            and active_match_id not in poll.new_match_ids
        ):
            poll.new_match_ids.append(active_match_id)
            poll.match_sources[active_match_id] = poll.account.riot_id
            poll.expected_pending_match_ids.add(active_match_id)
        for match_id, payload in sorted(stale_announcement_candidates.items()):
            puuids = {
                str(puuid) for puuid in payload.get("highlight_puuids", []) if puuid
            }
            if (
                poll.account.puuid in puuids
                and match_id not in processed_match_ids
                and match_id not in poll.new_match_ids
            ):
                poll.new_match_ids.append(match_id)
                poll.match_sources[match_id] = "saved live-game announcement"
                poll.expected_pending_match_ids.add(match_id)
                poll.finished_live_match_payloads[match_id] = payload
        # Last, so a saved announcement's payload is attached when there is one.
        for match_id, discord_ids in ended_candidates.items():
            if (
                poll.account.discord_id in discord_ids
                and match_id not in processed_match_ids
                and match_id not in poll.new_match_ids
            ):
                poll.new_match_ids.append(match_id)
                poll.match_sources[match_id] = poll.account.riot_id
                poll.expected_pending_match_ids.add(match_id)
    total_new = sum(len(poll.new_match_ids) for poll in polls)
    LOGGER.debug(
        "Polled %d accounts (%d through a lobby mate); %d unseen match ids found",
        len(accounts),
        sum(poll.history_skipped for poll in polls),
        total_new,
    )
    return polls


def _fetch_matches(
    polls: list[_AccountPoll], requested: Collection[str] = ()
) -> dict[str, dict[str, Any]]:
    """Fetch matches or saved-lobby completion notices after confirmed ends.

    Match ids already ``requested`` in this poll are not asked for again.
    Estimated notice durations subtract two minutes for polling delay. Active
    lobbies and other HTTP failures never become unavailable-result notices.
    """
    servers: dict[str, str] = {}
    sources: dict[str, list[str]] = {}
    fallback_candidates: set[str] = set()
    normal_history_matches: set[str] = set()
    finished_live_payloads: dict[str, dict[str, Any]] = {}
    candidate_players: dict[str, list[Account]] = {}
    for poll in polls:
        for match_id in poll.new_match_ids:
            if match_id in requested:
                continue
            platform, separator, _game_id = match_id.partition("_")
            servers.setdefault(
                match_id,
                platform if separator and platform else poll.account.server,
            )
            match_sources = sources.setdefault(match_id, [])
            source = poll.match_sources.get(match_id, poll.account.riot_id)
            if source not in match_sources:
                match_sources.append(source)
            if match_id in poll.expected_pending_match_ids:
                fallback_candidates.add(match_id)
            else:
                normal_history_matches.add(match_id)
            if match_id in poll.finished_live_match_payloads:
                finished_live_payloads.setdefault(
                    match_id, poll.finished_live_match_payloads[match_id]
                )
                candidate_players.setdefault(match_id, []).append(poll.account)

    expected_pending = fallback_candidates - normal_history_matches

    if not servers:
        return {}

    def fetch(item: tuple[str, str]) -> tuple[str, dict[str, Any] | None]:
        """Fetch one item for the enclosing operation."""
        match_id, server = item
        try:
            return match_id, get_client().match(match_id, server)
        except RiotAPIError as error:
            payload = finished_live_payloads.get(match_id, {})
            game = payload.get("game", {}) if isinstance(payload, dict) else {}
            queue_id = game.get("gameQueueConfigId")
            if (
                (error.status_code == 403 or (error.status_code == 404 and queue_id in {700, 720}))
                and queue_id in LIMITED_RESULT_QUEUE_IDS
            ):
                detected_end_ms = int(time.time() * 1000)
                game_start_ms = game.get("gameStartTime")
                estimated_duration = None
                if isinstance(game_start_ms, (int, float)) and game_start_ms > 0:
                    estimated_duration = max(
                        0, int((detected_end_ms - game_start_ms) / 1000) - 120
                    )
                LOGGER.info(
                    "Match %s ended but Riot returned no results; posting a completion notice",
                    match_id,
                )
                return match_id, {
                    "metadata": {"matchId": match_id},
                    "info": {
                        "platformId": server,
                        "queueId": queue_id,
                        "gameEndTimestamp": detected_end_ms,
                        "estimatedGameDuration": estimated_duration,
                        "resultUnavailable": True,
                        "participants": game.get("participants", [])
                        or [
                            {"puuid": account.puuid}
                            for account in candidate_players.get(match_id, [])
                        ],
                    },
                    "liveGameSnapshot": payload,
                }
            if error.status_code == 404 and match_id in expected_pending:
                LOGGER.debug(
                    "Match %s for %s is not published yet: %s",
                    match_id,
                    ", ".join(sources[match_id]),
                    error,
                )
            else:
                LOGGER.warning(
                    "Could not fetch match %s for %s: %s",
                    match_id,
                    ", ".join(sources[match_id]),
                    error,
                )
            return match_id, None

    with ThreadPoolExecutor(max_workers=min(_FETCH_WORKERS, len(servers))) as pool:
        results = pool.map(carry_priority(fetch), servers.items())
        fetched = {match_id: match for match_id, match in results if match is not None}
    LOGGER.debug("Fetched %d/%d new matches", len(fetched), len(servers))
    return fetched


def _add_lobby_mates(
    polls: list[_AccountPoll],
    matches: dict[str, dict[str, Any]],
    processed_match_ids: set[str],
) -> None:
    """Give every tracked player of a fetched match their share of it.

    A match is announced once and then never collected again, so a player whose
    history was skipped has it read now, before the match is attributed. That also
    finds any other new game, which decides whether an LP change belongs to one
    game. A finished lobby is then added for everyone recorded in it, even when
    Riot has not listed it for each of them yet.
    """
    requested = {match_id for poll in polls for match_id in poll.new_match_ids}
    while True:
        puuids = {
            participant.get("puuid")
            for match in matches.values()
            for participant in match.get("info", {}).get("participants", []) or []
        }
        late = [poll for poll in polls if poll.history_skipped and poll.account.puuid in puuids]
        if not late:
            break
        _read_histories(late, processed_match_ids)
        matches.update(_fetch_matches(late, requested))
        requested.update(match_id for poll in late for match_id in poll.new_match_ids)

    for poll in polls:
        match_id = _match_id_from_live_key(poll.live_key) if poll.live_key else None
        if match_id not in matches or match_id in poll.new_match_ids:
            continue
        poll.new_match_ids.append(match_id)
        # With every earlier game known, a failed read hides nothing else.
        poll.lp_uncertain = poll.history_failed and not _LOBBIES.is_settled(
            poll.live_key, poll.account.discord_id
        )


def _ranked_matches_per_player(
    match_order: list[str],
    matches: dict[str, dict[str, Any]],
    participants: dict[str, list[_AccountPoll]],
) -> dict[tuple[str, int], list[str]]:
    """Each (player, ranked queue) pair's new match ids this poll, in order.

    With exactly one new game in a queue the LP swing is unambiguous. With
    more than one there's no way to attribute LP to any single game, so those
    only resync the stored baseline.
    """
    grouped: dict[tuple[str, int], list[str]] = {}
    for match_id in match_order:
        queue_id = matches[match_id].get("info", {}).get("queueId")
        if queue_id not in RANKED_QUEUE_IDS:
            continue
        for poll in participants[match_id]:
            grouped.setdefault((poll.account.discord_id, queue_id), []).append(match_id)
    return grouped


def _spans_more_games(before: RankSnapshot | None, now: RankSnapshot | None) -> bool:
    """Whether a rank counts more than one game since the saved one, as after an outage."""
    return bool(before and now and before.is_ranked and before.games and now.games > before.games + 1)


@league_state_transaction()
def collect_new_matches(
    missed: MissedGames | None = None, missed_id: str | None = None
) -> list[MatchAnnouncement]:
    """Collect announcements for matches not yet seen. Blocking; call in a thread.

    Every completed queue a tracked player finishes is rendered through the
    shared match announcement renderer; there is no queue filter. Only Ranked
    Solo/Duo and Ranked Flex (``RANKED_QUEUE_IDS``) fetch ranks and record LP
    changes — every other queue is announced without a rank lookup. Linked
    teammates present join the summary in every queue without initiating polls.

    Each tracked player's stored rank for the match's queue is the pre-match baseline.
    When a ranked match is announced, the current rank is fetched, the swing is
    reported, and the new rank becomes the next baseline. Multi-game batches
    are still announced, but receive one unattributed resync point because an
    individual LP change cannot be assigned safely. The same applies to a
    player added through a lobby mate whose own history failed to load. Teammates encountered and
    snapshotted by the live-game collector use that live baseline when the same
    lobby is later surfaced by a tracked player's completed-match poll.
    Compare saved ranked live roles with completed results when both are available.

    With ``missed``, only its game ``missed_id`` is collected, for every tracked player
    in it. Its rank and LP are then left out unless ``missed`` proves them.
    """
    accounts = load_accounts()
    state = load_tracker_state()
    processed_match_ids = load_processed_match_ids(state)

    if missed is not None:
        polls = [
            _AccountPoll(account, state.setdefault(account.discord_id, PlayerState()), [missed_id])
            for account in accounts.values()
            if missed_id not in processed_match_ids
        ]
        matches = _fetch_matches(polls)
    else:
        polls = _poll_accounts(accounts, state, processed_match_ids)
        _ANSWERED["matches"] = not polls or any(
            not poll.history_skipped and not poll.history_failed for poll in polls
        )
        matches = _fetch_matches(polls)
        _add_lobby_mates(polls, matches, processed_match_ids)
    quiet_before = catch_up.cutoff_ms()
    if quiet_before:
        # A full page after time off may hide older ranked games, so no LP is assigned.
        for poll in polls:
            if len(poll.new_match_ids) >= MATCH_LOOKBACK:
                poll.lp_uncertain = True

    participants: dict[str, list[_AccountPoll]] = {}
    match_order: list[str] = []
    for poll in polls:
        for match_id in poll.new_match_ids:
            if match_id not in matches:
                continue
            match_puuids = {
                participant.get("puuid")
                for participant in matches[match_id].get("info", {}).get("participants", []) or []
            }
            if poll.account.puuid not in match_puuids:
                continue
            if match_id not in participants:
                participants[match_id] = []
                match_order.append(match_id)
            participants[match_id].append(poll)

    match_order.sort(
        key=lambda mid: matches[mid].get("info", {}).get("gameEndTimestamp", 0)
    )
    ranked_by_player = _ranked_matches_per_player(match_order, matches, participants)
    live_snapshots = load_live_game_snapshots() if ranked_by_player else {}

    announcements: list[MatchAnnouncement] = []
    announced_ids: set[str] = set()
    dirty = False

    for match_id in match_order:
        match = matches[match_id]
        match_info = match.get("info", {})
        queue_id = match_info.get("queueId")
        players: list[TrackedPlayer] = []
        pending_ranks: list[_PendingRank] = []
        match_participants = match_info.get("participants", []) or []
        participants_by_puuid = {
            item.get("puuid"): item
            for item in match_participants
            if item.get("puuid") is not None
        }
        for poll in participants[match_id]:
            account = poll.account
            if queue_id not in RANKED_QUEUE_IDS:
                players.append(
                    TrackedPlayer(
                        puuid=account.puuid,
                        riot_id=account.riot_id,
                        server=account.server,
                    )
                )
                continue

            in_queue = ranked_by_player.get((account.discord_id, queue_id), [])
            is_only_game = len(in_queue) == 1 and not poll.lp_uncertain
            is_last_game = bool(in_queue) and in_queue[-1] == match_id
            participant = participants_by_puuid.get(account.puuid)
            if participant is None:
                continue
            before = poll.state.ranks.get(queue_id)
            evidence = None
            if missed is not None:
                evidence = missed.evidence(match_id, queue_id, account.puuid, poll.state)
                is_only_game, is_last_game = False, evidence.last

            current = None
            if is_only_game or is_last_game:
                current = (fetch_ranks(account.puuid, account.server) or {}).get(
                    queue_id
                )
                if evidence is not None:
                    is_only_game = evidence.attributable(before, current)
                elif _spans_more_games(before, current):
                    is_only_game = False
                if current is not None:
                    pending_ranks.append(
                        _PendingRank(
                            poll=poll,
                            queue_id=queue_id,
                            snapshot=current,
                            participant=participant,
                            attributable=is_only_game,
                            recorded=evidence is None or evidence.certain(before, current),
                        )
                    )

            shown = current if is_only_game else before
            if evidence is not None:
                # The saved rank is from before the bot stopped, so it is not shown.
                shown = current if evidence.certain(before, current) else None
            players.append(
                TrackedPlayer(
                    puuid=account.puuid,
                    riot_id=account.riot_id,
                    server=account.server,
                    lp_change=(
                        lp_change(before, current, participant.get("win"))
                        if is_only_game
                        else None
                    ),
                    rank=shown,
                    previous_rank=before if is_only_game else None,
                )
            )

        # Teammates join every shared match summary, but only a ranked lobby
        # with a saved baseline can attribute their LP change.
        included_puuids = {player.puuid for player in players}
        for teammate in load_teammates().values():
            participant = participants_by_puuid.get(teammate.puuid)
            if participant is None or teammate.puuid in included_puuids:
                continue
            teammate_state = state.get(_teammate_state_key(teammate.puuid))
            before = teammate_state.ranks.get(queue_id) if teammate_state else None
            current = None
            if queue_id in RANKED_QUEUE_IDS and before is not None:
                current = (fetch_ranks(teammate.puuid, teammate.server) or {}).get(queue_id)
            certain = (
                teammate_change_is_certain(is_remake(match_info), before, current)
                if missed is not None else not _spans_more_games(before, current)
            )
            players.append(
                TrackedPlayer(
                    puuid=teammate.puuid,
                    riot_id=teammate.riot_id,
                    server=teammate.server,
                    lp_change=lp_change(before, current, participant.get("win")) if certain else None,
                    rank=(current or before) if certain or missed is None else None,
                    previous_rank=before if certain else None,
                )
            )
            included_puuids.add(teammate.puuid)
            if current is not None:
                teammate_poll = _AccountPoll(teammate, teammate_state)
                pending_ranks.append(
                    _PendingRank(
                        poll=teammate_poll,
                        queue_id=queue_id,
                        snapshot=current,
                        participant=participant,
                        attributable=certain,
                        recorded=certain or missed is None,
                    )
                )

        announcement = format_match(
            match,
            players,
            require_ranked_queue=False,
        )

        game_end_timestamp = match_info.get("gameEndTimestamp")
        finished = bool(game_end_timestamp)
        for pending in pending_ranks:
            if not finished or (announcement is None and pending.attributable):
                continue
            if not pending.recorded:
                pending.poll.state.ranks[pending.queue_id] = pending.snapshot
                dirty = True
                continue
            changed = pending.poll.state.record_rank(
                pending.queue_id,
                pending.snapshot,
                match_id=match_id,
                won=pending.participant.get("win"),
                attributable=pending.attributable,
                timestamp=int((game_end_timestamp or 0) / 1000) or None,
            )
            dirty = dirty or changed
        if announcement is None:
            continue

        announced_ids.add(match_id)
        if (game_end_timestamp or 0) < quiet_before:
            continue
        announcements.append(announcement)
        snapshot = live_snapshots.get(live_game_key_from_match_id(match_id))
        if snapshot:
            log_live_role_result(match_id, snapshot, match_info)

    handled_ids = {
        match_id
        for match_id in match_order
        if (
            matches[match_id].get("info", {}).get("queueId") not in RANKED_QUEUE_IDS
            or match_id in announced_ids
        )
    }
    legacy_ids_present = any(player.matches for player in state.values())
    # Save the posts first: once a match is marked as handled it is not collected again.
    deliveries.queue(announcements)
    if handled_ids or legacy_ids_present:
        remember_processed_match_ids(processed_match_ids | handled_ids)
    if legacy_ids_present:
        for player in state.values():
            player.matches = []
        dirty = True

    if dirty:
        save_tracker_state(state)

    if announcements:
        LOGGER.info("Collected %d new match announcement(s)", len(announcements))
    return announcements


def _fetch_live_games(
    accounts: dict[str, Account], previous: dict[str, str]
) -> list[tuple[Account, dict[str, Any] | None, bool]]:
    """Each account's ``(account, live game, answered)``, asking once per known group.

    Players last seen in one lobby are checked through the first of them. The
    others are asked only if no answer lists them in a game nobody can leave
    early; hidden players are never listed. ``answered`` is False only when the
    lookup failed transiently; a clean "not in a game" answer lets the caller
    retire that account's stale live-game key.
    """
    client = get_client()
    answers: dict[str, tuple[dict[str, Any] | None, bool]] = {}
    listed: dict[tuple[str, str], dict[Any, dict[str, Any]]] = {}

    def fetch(account: Account) -> tuple[dict[str, Any] | None, bool]:
        """Fetch one item for the enclosing operation."""
        try:
            return client.active_game(account.puuid, account.server), True
        except RiotAPIError as error:
            LOGGER.warning(
                "Could not fetch active game for %s: %s", account.riot_id, error
            )
            return None, False

    def ask(asked: list[Account]) -> None:
        """Check these accounts and note who else their games list."""
        if not asked:
            return
        with ThreadPoolExecutor(max_workers=min(_FETCH_WORKERS, len(asked))) as pool:
            results = list(pool.map(carry_priority(fetch), asked))
        for account, (game, ok) in zip(asked, results):
            answers[account.discord_id] = (game, ok)
            if (
                not game
                or game.get("gameId") is None
                or game.get("gameQueueConfigId") not in STAY_TO_END_QUEUE_IDS
            ):
                continue
            for participant in game.get("participants", []) or []:
                if puuid := participant.get("puuid"):
                    games = listed.setdefault((account.server, puuid), {})
                    games.setdefault(game["gameId"], game)

    def shared_game(account: Account) -> dict[str, Any] | None:
        """The one game other players' answers place this account in."""
        games = listed.get((account.server, account.puuid), {})
        return next(iter(games.values())) if len(games) == 1 else None

    first: list[Account] = []
    groups: set[str] = set()
    for account in accounts.values():
        group = previous.get(account.discord_id) or _LOBBIES.latest.get(account.discord_id)
        if group is None or group not in groups:
            first.append(account)
        if group is not None:
            groups.add(group)
    ask(first)
    ask([
        account
        for account in accounts.values()
        if account.discord_id not in answers and shared_game(account) is None
    ])

    games = []
    for account in accounts.values():
        game, ok = answers.get(account.discord_id, (None, False))
        if not ok and (shared := shared_game(account)) is not None:
            game, ok = shared, True
        games.append((account, game, ok))
    LOGGER.debug("Checked %d accounts with %d live requests", len(accounts), len(answers))
    return games


@league_state_transaction()
def collect_new_live_games() -> list[LiveGameAnnouncement]:
    """Find games that tracked accounts entered since the previous poll.

    Linked teammates present in any queue join the summary without being polled.
    Ranked teammates in a newly announced shared lobby have their current queue
    rank saved as the pre-game baseline for completed-match LP attribution. They
    remain excluded from polling and cannot surface a lobby on their own.

    Players sharing a lobby are checked through one of them where that is
    certain; see :func:`_fetch_live_games`.

    An account's stored live-game key is also retired here the moment
    ``active_game`` confirms — without erroring — that the player is in no game,
    so the saved live state only ever names lobbies that are still in progress
    and :func:`_stale_live_game_message_keys` can spot finished ones. The same
    answers tell the match poller which results are not worth requesting yet.
    """
    accounts = load_accounts()
    teammates = load_teammates()
    previous = load_live_game_state()
    tracker_state = load_tracker_state()
    tracker_state_dirty = False

    current = {
        discord_id: previous[discord_id]
        for discord_id in accounts
        if discord_id in previous
    }
    grouped: dict[
        str, tuple[dict[str, Any], list[TrackedPlayer], str, int]
    ] = {}
    previous_keys = set(previous.values())

    if not accounts:
        _ANSWERED["live"] = True
        return []
    games = _fetch_live_games(accounts, previous)
    _ANSWERED["live"] = any(ok for _account, _game, ok in games)

    for account, game, ok in games:
        if not game:
            # Confirmed out of any game: forget the finished lobby so the live
            # state keeps reflecting only games actually in progress.
            if ok:
                current.pop(account.discord_id, None)
            continue
        game_id = game.get("gameId")
        if game_id is None:
            LOGGER.warning("Active game for %s had no gameId", account.riot_id)
            continue
        game_id = int(game_id)
        key = f"{account.server}:{game_id}"
        current[account.discord_id] = key
        _LOBBIES.confirm(key, game.get("gameQueueConfigId"))

        if key in previous_keys:
            continue
        if key not in grouped:
            grouped[key] = (game, [], account.server, game_id)
        grouped[key][1].append(
            TrackedPlayer(
                puuid=account.puuid,
                riot_id=account.riot_id,
                server=account.server,
            )
        )

    _LOBBIES.retire(previous, current)
    _LOBBIES.latest.update(current)
    if current != previous:
        save_live_game_state(current)

    LOGGER.debug("%d new live-game lobbies to verify", len(grouped))
    announcements: list[LiveGameAnnouncement] = []
    for key, (game, players, server, game_id) in grouped.items():
        # Verify each distinct lobby once even when several tracked accounts
        # share it. Ongoing games are deliberately not stored in MatchCache.
        try:
            match = get_client().match(f"{server}_{game_id}", server)
        except RiotAPIError as error:
            LOGGER.debug(
                "Could not verify whether live game %s has finished: %s", key, error
            )
            match = None
        if isinstance(match, dict) and match.get("info", {}).get("gameEndTimestamp"):
            continue
        queue_id = game.get("gameQueueConfigId")
        lobby_puuids = {
            participant.get("puuid")
            for participant in game.get("participants", []) or []
        }
        included_puuids = {player.puuid for player in players}
        for teammate in teammates.values():
            if teammate.puuid not in lobby_puuids or teammate.puuid in included_puuids:
                continue
            snapshot = None
            if queue_id in RANKED_QUEUE_IDS:
                ranks = fetch_ranks(teammate.puuid, teammate.server)
                snapshot = (ranks or {}).get(queue_id)
                if snapshot is not None:
                    state_key = _teammate_state_key(teammate.puuid)
                    teammate_state = tracker_state.setdefault(state_key, PlayerState())
                    if teammate_state.ranks.get(queue_id) != snapshot:
                        teammate_state.ranks[queue_id] = snapshot
                        tracker_state_dirty = True
            players.append(
                TrackedPlayer(
                    puuid=teammate.puuid,
                    riot_id=teammate.riot_id,
                    server=teammate.server,
                    rank=snapshot,
                )
            )
            included_puuids.add(teammate.puuid)
        announcement = format_live_game(game, players)
        if announcement is not None:
            announcements.append(announcement)
    if announcements:
        LOGGER.info("Collected %d new live-game announcement(s)", len(announcements))
    if tracker_state_dirty:
        save_tracker_state(tracker_state)
    return announcements

"""SQLite storage for immutable matches/timelines, aggregates, and component state.

Only games with a tracked player are written to the files. Games fetched for a lookup
of anyone else stay for a while in ``LOOKUPS``, an in-memory database on the same
connection, so every query about one player finds them the same way.
"""

from __future__ import annotations

import hashlib
import heapq
import json
import logging
import sqlite3
import threading
import time
import weakref
import zlib
from collections import OrderedDict, defaultdict
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Sequence

from .config import DATA_DIR, JSON_DIR, MATCH_DB_NAME
from .lane_matchups.extract import LaneOutcome
from .ddragon import champion_key
from .history import game_span, is_from_dropped_patch, is_remake, remake_result
from .queues import ARENA_QUEUE_IDS, FLEX_QUEUE_ID, SOLO_QUEUE_ID
from .store_accounts import puuids_to_save
from .winrate import opened_ranked_years, season_year

LOGGER = logging.getLogger(__name__)
# The first season file also holds saved controls and the patch-keyed tables.
# Later seasons get a file each for their match rows, attached to the same connection.
FIRST_SEASON = 2026
MATCH_CACHE_PATH = DATA_DIR / MATCH_DB_NAME.format(FIRST_SEASON % 100)
# Names this file had before. Either one without a rename would mean starting empty.
OLD_MATCH_CACHE_NAME = "matches.sqlite"
LEGACY_MATCH_CACHE_PATH = JSON_DIR / OLD_MATCH_CACHE_NAME

CURRENT_SCHEMA_VERSION = 6

# The in-memory database for games without a tracked player, and its limits. A game leaves
# after this long without use, sooner when the limit is reached. A long scan takes about
# an hour, and 1,000 games with timelines take about 80 MB.
LOOKUPS = "lookups"
LOOKUP_SECONDS = 2 * 3600
LOOKUP_BYTES = 256 * 1024 * 1024
_GAME_TABLES = ("matches", "participants", "match_timelines", "live_teammate_history")
_MOVE_BATCH = 100

# Saved controls whose reports can be rebuilt; they hold no match of their own.
# "champ" and "coachless" belong to removed commands and let their last records expire.
POST_KINDS_WITHOUT_MATCH_DATA = frozenset({
    "winrate", "winrate_groups", "daily_recap", "champ", "coachless", "trends", "champstats", "counterstats",
    "account_switch",
})


@dataclass(frozen=True)
class ExpiredBatch:
    """What one cleanup batch did, and the message ID to continue after."""

    last_id: int
    removed: int
    saved: int
    kept: int


def _finished_tft(payload: Any) -> bool:
    """Whether a TFT-Match-V1 payload is complete enough to keep as final."""
    try:
        players = payload["info"]["participants"]
        return bool(payload["metadata"]["match_id"]) and bool(players) and all(
            isinstance(row["placement"], int) and row["placement"] > 0 for row in players
        )
    except (KeyError, TypeError):
        return False


def _post_match_id(kind: str, payload: dict[str, Any]) -> str:
    """Return the match a post record is about, or raise when it is unrecognized."""
    if payload["game_type"] not in ("lol", "tft"):
        raise ValueError("unknown game type")
    if kind == "match":
        metadata = payload["match"]["metadata"]
        match_id = metadata.get("matchId") or metadata.get("match_id")
    elif kind == "live_game":
        game = payload["game"]
        platform = game.get("platformId") or game.get("platform")
        match_id = f"{platform}_{game['gameId']}" if platform and game["gameId"] else None
    else:
        raise ValueError(f"unknown post kind {kind}")
    if not isinstance(match_id, str) or not match_id:
        raise ValueError("no match ID")
    return match_id


def _player_puuids(info: Any) -> list[str]:
    """The PUUIDs in a match or lobby."""
    return [player["puuid"] for player in (info or {}).get("participants") or () if player.get("puuid")]


def _start_seconds(payload: Any) -> float | None:
    """When the game in a match, timeline or saved post began, if it says."""
    try:
        match = payload.get("match") or payload
        info = match.get("info") or {}
        began = info.get("gameStartTimestamp") or info.get("gameCreation")
        if not began and info.get("game_datetime"):  # TFT records when the game ended.
            began = info["game_datetime"] - 1000 * (info.get("game_length") or 0)
        if not began:
            began = (payload.get("game") or {}).get("gameStartTime")
        if not began:
            began = next((event["realTimestamp"] for frame in info.get("frames") or ()
                          for event in frame.get("events") or () if event.get("realTimestamp")), None)
        return began / 1000 if began else None
    except (AttributeError, KeyError, TypeError):
        return None


def _pack(payload: Any) -> bytes:
    """Encode a payload as compressed JSON."""
    return zlib.compress(json.dumps(payload, separators=(",", ":")).encode("utf-8"), 6)


def _unpack(stored: str | bytes) -> Any:
    """Decode a payload column saved as plain JSON text or as compressed JSON."""
    if isinstance(stored, bytes):
        try:
            stored = zlib.decompress(stored).decode("utf-8")
        except (zlib.error, UnicodeDecodeError) as error:
            # Callers already skip rows that raise this for damaged JSON.
            raise json.JSONDecodeError(f"damaged compressed payload: {error}", "", 0) from error
    return json.loads(stored)


_ARENA_QUEUES = ", ".join(str(queue_id) for queue_id in sorted(ARENA_QUEUE_IDS))


def _same_arena_team(stored: str | bytes, first_puuid: str, second_puuid: str) -> bool:
    """Whether two players shared an Arena team, going by ``playerSubteamId``."""
    try:
        teams = {player.get("puuid"): player.get("playerSubteamId")
                 for player in _unpack(stored)["info"]["participants"]}
    except (KeyError, TypeError, ValueError):
        return False
    return bool(teams.get(first_puuid)) and teams[first_puuid] == teams.get(second_puuid)


def _saved_player(stored: str | bytes, puuid: str) -> dict[str, Any]:
    """One player's entry in a saved match, or an empty one if the match is unreadable."""
    try:
        return next(player for player in _unpack(stored)["info"]["participants"]
                    if player.get("puuid") == puuid)
    except (KeyError, StopIteration, TypeError, ValueError):
        return {}


# Weights from PLAN.md §2.3. Gold dominates deliberately; the rest mostly
# break ties and stabilise games where a lead was taken as XP or tempo.
LANE_SCORE_WEIGHTS: dict[str, float] = {
    "gold_diff": 0.55,
    "xp_diff": 0.20,
    "cs_diff": 0.15,
    "solo_kill_diff": 0.10,
}


@dataclass(frozen=True)
class LaneMatchupStat:
    """One aggregated (patch, position, champion, opponent) row."""

    patch: str
    position: str
    champion_id: int
    opponent_id: int
    games: int
    sum_score: float
    sum_score_sq: float
    sum_gold: float
    sum_gold_sq: float
    blue_games: int


@dataclass(frozen=True)
class RatingSample:
    """One player's raw value for one rating metric in one match.

    Emitted by :func:`bot_app.rating.rating_samples` and folded straight
    into ``rating_baselines``' running sums; like ``lane_matchups``, no
    per-game row is ever stored.
    """

    patch: str
    position: str
    metric: str
    value: float


@dataclass(frozen=True)
class RatingBaselineStat:
    """One aggregated ``(patch, position, metric)`` row."""

    patch: str
    position: str
    metric: str
    samples: int
    sum_value: float
    sum_value_sq: float


def _population_stats(values: list[float | None]) -> tuple[float, float] | None:
    """Mean and standard deviation of the present values, or None if too few."""
    present = [value for value in values if value is not None]
    if len(present) < 2:
        return None
    mean = sum(present) / len(present)
    variance = sum((value - mean) ** 2 for value in present) / len(present)
    return mean, variance**0.5


def _z(value: float | None, stats: tuple[float, float] | None) -> float | None:
    """Handle z."""
    if value is None or stats is None:
        return None
    mean, deviation = stats
    if deviation <= 1e-9:
        return 0.0
    return (value - mean) / deviation


def lane_composite_scores(outcomes: Sequence[LaneOutcome]) -> list[float]:
    """Composite §2.3 lane score for each outcome, standardised against the batch.

    Each metric is z-scored against the population of outcomes sharing the
    same ``(patch, position)`` within this batch — "that role's population on
    the current patch" per PLAN.md §2.3. A row missing a metric (``cs_diff``
    is always None for UTILITY rows) renormalises the remaining weights
    rather than treating it as zero, the same bucket-and-renormalise idiom
    :mod:`bot_app.rating` uses.

    Returns scores in the same order as ``outcomes``.
    """
    grouped: dict[tuple[str, str], list[int]] = defaultdict(list)
    for index, outcome in enumerate(outcomes):
        grouped[(outcome.patch, outcome.position)].append(index)

    scores: list[float] = [0.0] * len(outcomes)
    for (patch, position), indices in grouped.items():
        rows = [outcomes[index] for index in indices]
        stats = {
            name: _population_stats([getattr(row, name) for row in rows])
            for name in LANE_SCORE_WEIGHTS
        }
        for index in indices:
            outcome = outcomes[index]
            total = 0.0
            weight = 0.0
            for name, metric_weight in LANE_SCORE_WEIGHTS.items():
                z_value = _z(getattr(outcome, name), stats[name])
                if z_value is None:
                    continue
                total += metric_weight * z_value
                weight += metric_weight
            scores[index] = total / weight if weight else 0.0
    return scores


@dataclass(frozen=True)
class ChampionStats:
    champion: str
    games: int
    wins: int
    kills: int
    deaths: int
    assists: int
    cs: int
    damage: int


def _names_another_match(match_id: str, payload: dict[str, Any]) -> bool:
    """Whether a League match or timeline carries a different ID than the one requested.

    Saving it under the requested ID would count one game twice.
    """
    actual = (payload.get("metadata") or {}).get("matchId")
    if actual is None or actual == match_id:
        return False
    LOGGER.warning("Not saving match data requested as %r: it belongs to %r", match_id, actual)
    return True


class MatchDatabaseError(RuntimeError):
    """The match database files are not where they should be."""


def _check_database_files(path: Path) -> None:
    """Stop rather than start an empty database while an older one is waiting."""
    if path.name != MATCH_CACHE_PATH.name:
        return
    if not path.exists():
        later = sorted(path.parent.glob(MATCH_DB_NAME.replace("{:02d}", "[0-9][0-9]")))
        if later:
            raise MatchDatabaseError(f"{path} is missing although {later[0].name} exists. Restore it first.")
    old = path.with_name(OLD_MATCH_CACHE_NAME)
    if old.exists():
        if path.exists():
            raise MatchDatabaseError(
                f"Both {old} and {path} exist. Keep the right one as {path.name} and move the other away.")
        raise MatchDatabaseError(f"{old} has not been renamed to {path.name}. Rename it while the bot is stopped.")
    if not path.exists() and path == MATCH_CACHE_PATH and LEGACY_MATCH_CACHE_PATH.exists():
        raise MatchDatabaseError(f"{path} is missing and only the old {LEGACY_MATCH_CACHE_PATH} exists.")


class MatchCache:
    def __init__(self, path: Path | str = MATCH_CACHE_PATH) -> None:
        """Initialize the instance."""
        _check_database_files(Path(path))
        self.path = str(path)
        self._by_season = Path(path).name == MATCH_CACHE_PATH.name
        self._seasons: dict[int, str] = {}  # Attached later season -> its schema name.
        self._ready = False  # Later seasons attach only once the first file has its tables.
        self._lock = threading.RLock()
        self._usable = True
        self._connection: sqlite3.Connection | None = None
        self._connection_finalizer: weakref.finalize | None = None
        self._lane_statistics_revision = 0
        self._has_lookups = False
        self._lookups: OrderedDict[str, float] = OrderedDict()  # Match ID -> last use, oldest first.
        self._settled: frozenset[str] | None = None  # Accounts known to have no game in LOOKUPS.
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        """Handle connect."""
        if self._connection is None:
            self._connection = sqlite3.connect(self.path, check_same_thread=False)
            self._connection.row_factory = sqlite3.Row
            self._connection_finalizer = weakref.finalize(self, self._connection.close)
        return self._connection

    @contextmanager
    def _database(self):
        """Handle database."""
        connection = self._connect()
        self._attach_seasons(connection)  # SQLite cannot attach inside a transaction.
        self._attach_lookups(connection)
        self._tidy_lookups(connection)
        with connection:
            yield connection

    def _attach_seasons(self, connection: sqlite3.Connection) -> None:
        """Attach each later season that has opened or has a file, creating its file once."""
        if not self._by_season or not self._ready:
            return
        folder = Path(self.path).parent
        opened = set(opened_ranked_years())
        for year in sorted(opened | set(range(FIRST_SEASON + 1, FIRST_SEASON + 10))):
            if year <= FIRST_SEASON or year in self._seasons:
                continue
            path = folder / MATCH_DB_NAME.format(year % 100)
            if year not in opened and not path.exists():
                continue
            schema = f"s{year % 100:02d}"
            try:
                # Its own connection gives the file the same tables before it is attached.
                own = sqlite3.connect(path)
                try:
                    with own:
                        self._create_tables(own)
                finally:
                    own.close()
                path.chmod(Path(self.path).stat().st_mode & 0o777)
                connection.execute(f"ATTACH DATABASE ? AS {schema}", (str(path),))
            except (OSError, sqlite3.Error):
                # Earlier seasons must keep working; this year's games are not saved
                # elsewhere, and the next operation tries again.
                LOGGER.error("Could not open the %s match database at %s", year, path, exc_info=True)
                continue
            self._seasons[year] = schema
            LOGGER.info("Match database for %s attached at %s", year, path)

    def _attach_lookups(self, connection: sqlite3.Connection) -> None:
        """Attach the in-memory database, with the same game tables as the first file."""
        if self._has_lookups or not self._ready:
            return
        try:
            connection.execute(f"ATTACH DATABASE ':memory:' AS {LOOKUPS}")
            connection.execute(f"PRAGMA {LOOKUPS}.auto_vacuum = FULL")  # Give memory back.
            tables = (*_GAME_TABLES, "post_matches")
            for row in connection.execute(
                f"SELECT type, sql FROM main.sqlite_master WHERE sql IS NOT NULL AND tbl_name IN "
                f"({','.join('?' * len(tables))}) ORDER BY type DESC", tables,
            ).fetchall():
                kind = f"CREATE {row['type'].upper()} "
                connection.execute(row["sql"].replace(kind, f"{kind}{LOOKUPS}.", 1))
        except sqlite3.Error:
            # The files must keep working; such lookups then ask Riot every time.
            LOGGER.error("Could not set up memory for games without a tracked player", exc_info=True)
            if any(row["name"] == LOOKUPS for row in connection.execute("PRAGMA database_list")):
                connection.execute(f"DETACH DATABASE {LOOKUPS}")
            return
        self._has_lookups = True

    def _tidy_lookups(self, connection: sqlite3.Connection) -> None:
        """Save games of accounts tracked since, then drop what is old or over the limit."""
        if not self._lookups:
            return
        try:
            tracked = puuids_to_save()
            if tracked is not None and tracked != self._settled:
                self._save_lookups_of(connection, tracked)
            deadline = time.monotonic() - LOOKUP_SECONDS
            while self._lookups:
                oldest = next(iter(self._lookups))
                if self._lookups[oldest] > deadline and (
                        len(self._lookups) == 1 or self._lookup_bytes(connection) <= LOOKUP_BYTES):
                    break
                with connection:
                    self._forget_lookup(connection, oldest)
                del self._lookups[oldest]
        except (sqlite3.DatabaseError, TypeError, ValueError) as error:
            LOGGER.warning("Could not tidy the games kept in memory: %s", error)

    @staticmethod
    def _forget_lookup(db: sqlite3.Connection, match_id: str) -> None:
        for table in _GAME_TABLES:
            db.execute(f"DELETE FROM {LOOKUPS}.{table} WHERE match_id = ?", (match_id,))

    @staticmethod
    def _lookup_bytes(db: sqlite3.Connection) -> int:
        pages, free, size = (db.execute(f"PRAGMA {LOOKUPS}.{name}").fetchone()[0]
                             for name in ("page_count", "freelist_count", "page_size"))
        return (pages - free) * size

    def lookup_bytes(self) -> int:
        """Memory held by games without a tracked player."""
        with self._lock, self._database() as db:
            return self._lookup_bytes(db) if self._has_lookups else 0

    def _save_lookups_of(self, connection: sqlite3.Connection, tracked: frozenset[str]) -> None:
        """Move a batch of games in memory that these accounts played to their season files.

        Reads cover both places, so nobody notices a move that takes several batches.
        """
        players, wanted = tuple(tracked), ",".join("?" * len(tracked))
        found = [f"SELECT match_id FROM {LOOKUPS}.{table} WHERE puuid IN ({wanted})"
                 for table in ("participants", "live_teammate_history")]
        # A timeline can be here while its match is in a file.
        found += [f"SELECT match_id FROM {schema}.participants WHERE puuid IN ({wanted}) "
                  f"AND match_id IN (SELECT match_id FROM {LOOKUPS}.match_timelines)" for schema in self._files()]
        with connection:
            ids = [row["match_id"] for row in connection.execute(
                f"{' UNION '.join(found)} LIMIT {_MOVE_BATCH}", players * len(found))]
            for match_id in ids:
                row = connection.execute(
                    f"SELECT payload FROM {LOOKUPS}.matches WHERE match_id = ?", (match_id,)).fetchone()
                lobby = connection.execute(
                    f"SELECT game_start_ms FROM {LOOKUPS}.live_teammate_history WHERE match_id = ?",
                    (match_id,)).fetchone()
                start = _start_seconds(_unpack(row["payload"])) if row else (
                    lobby["game_start_ms"] / 1000 if lobby else None)
                schema = self._holder(connection, match_id) or self._schema_for(match_id, start)
                for table in _GAME_TABLES:
                    connection.execute(f"INSERT OR REPLACE INTO {schema}.{table} "
                                       f"SELECT * FROM {LOOKUPS}.{table} WHERE match_id = ?", (match_id,))
                self._forget_lookup(connection, match_id)
        for match_id in ids:
            self._lookups.pop(match_id, None)
        if len(ids) < _MOVE_BATCH:
            self._settled = tracked
        if ids:
            LOGGER.info("Saved %d looked-up games of an account that is tracked now", len(ids))

    def _keeps(self, puuids: Iterable[str]) -> bool:
        """Whether a game with these players belongs in a file; an unknown player list does."""
        tracked, puuids = puuids_to_save(), set(puuids)
        if tracked != self._settled:
            self._settled = None  # Compare the games in memory with this list again.
        return tracked is None or not puuids or not tracked.isdisjoint(puuids)

    def _place(self, db: sqlite3.Connection, table: str, match_id: str, puuids: Iterable[str],
               seconds: float | None) -> str:
        """Where to write a game: its season file, or memory when nobody tracked played.

        A row that a file already has is replaced there, which repairs a damaged one.
        """
        if self._keeps(puuids) or any(
            db.execute(f"SELECT 1 FROM {schema}.{table} WHERE match_id = ?", (match_id,)).fetchone()
            for schema in self._files()
        ):
            return self._schema_for(match_id, seconds)
        self._lookups[match_id] = time.monotonic()
        self._lookups.move_to_end(match_id)
        return LOOKUPS

    def _used(self, match_ids: Iterable[str]) -> None:
        """Keep these games in memory for longer, if they are there."""
        now = time.monotonic()
        for match_id in match_ids:
            if match_id in self._lookups:
                self._lookups[match_id] = now
                self._lookups.move_to_end(match_id)

    def _files(self) -> list[str]:
        """Every season file on the connection, oldest first."""
        return ["main", *(self._seasons[year] for year in sorted(self._seasons))]

    def _schemas(self) -> list[str]:
        """Every season file, then the games in memory."""
        return [*self._files(), LOOKUPS] if self._has_lookups else self._files()

    def _schema_for(self, match_id: str, seconds: float | None) -> str:
        """The file for a game that began at ``seconds``; an unknown start means now."""
        if not self._by_season:
            return "main"
        year = season_year(match_id.partition("_")[0], time.time() if seconds is None else seconds)
        if year <= FIRST_SEASON:
            return "main"
        if year not in self._seasons:
            raise sqlite3.OperationalError(f"the {year} match database is not open")
        return self._seasons[year]

    def _holder(self, db: sqlite3.Connection, match_id: str) -> str | None:
        """The season file that already has this match or a post about it."""
        for schema in self._files():
            if db.execute(f"SELECT 1 FROM {schema}.matches WHERE match_id = ? UNION ALL "
                          f"SELECT 1 FROM {schema}.post_matches WHERE match_id = ? LIMIT 1",
                          (match_id, match_id)).fetchone():
                return schema
        return None

    def _rows(self, db: sqlite3.Connection, query: str, params: Sequence[Any] = ()) -> list[sqlite3.Row]:
        """Run ``query`` on each season file and memory, ``{db}`` naming it, keeping the first copy of a match."""
        rows: list[sqlite3.Row] = []
        seen: set[str] = set()
        for schema in self._schemas():
            found = db.execute(query.replace("{db}", schema), tuple(params)).fetchall()
            rows += [row for row in found if row["match_id"] not in seen]
            seen.update(row["match_id"] for row in found)
        return rows

    def _row(self, db: sqlite3.Connection, query: str, params: Sequence[Any]) -> sqlite3.Row | None:
        """The first answer to ``query`` from the season files, then memory."""
        for schema in self._schemas():
            row = db.execute(query.replace("{db}", schema), tuple(params)).fetchone()
            if row is not None:
                return row
        return None

    def close(self) -> None:
        """Handle close."""
        with self._lock:
            if self._connection is not None:
                if self._connection_finalizer is not None:
                    self._connection_finalizer()
                    self._connection_finalizer = None
                else:
                    self._connection.close()
                self._connection = None
                self._has_lookups, self._settled = False, None
                self._lookups.clear()

    @property
    def lane_statistics_revision(self) -> int:
        """In-process revision used to invalidate cached counter-model fits."""
        with self._lock:
            return self._lane_statistics_revision

    @staticmethod
    def _participant_rows(match_id: str, info: dict[str, Any]) -> list[tuple[Any, ...]]:
        """Handle rows."""
        participants = info.get("participants", []) or []
        remake = int(is_remake(info))
        return [
            (
                match_id,
                participant.get("puuid", ""),
                int(participant.get("teamId", 0)),
                remake,
                participant.get("championName", "Unknown"),
                int(bool(participant.get("win"))),
                int(participant.get("kills", 0)),
                int(participant.get("deaths", 0)),
                int(participant.get("assists", 0)),
                int(participant.get("totalMinionsKilled", 0))
                + int(participant.get("neutralMinionsKilled", 0)),
                int(participant.get("totalDamageDealtToChampions", 0)),
            )
            for participant in participants
            if participant.get("puuid")
        ]

    @staticmethod
    def _create_tables(db: sqlite3.Connection) -> int:
        """Create any missing table and return the schema version found."""
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS matches (
                match_id TEXT PRIMARY KEY,
                platform TEXT NOT NULL,
                queue_id INTEGER,
                game_end_ms INTEGER NOT NULL,
                payload TEXT NOT NULL
            )
            """
        )
        version = int(db.execute("PRAGMA user_version").fetchone()[0])
        if version < 2:
            db.execute("DROP TABLE IF EXISTS participants")
        if version < 4:
            # v4 introduced rating_baselines. Any table of that name
            # in an older database predates the released schema, so
            # drop rather than migrate it; the rows are pure
            # aggregates and are rebuilt by
            # bot_app.lane_matchups.collect.backfill_rating_baselines.
            db.execute("DROP TABLE IF EXISTS rating_baselines")
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS participants (
                match_id TEXT NOT NULL,
                puuid TEXT NOT NULL,
                team_id INTEGER NOT NULL,
                remake INTEGER NOT NULL,
                champion TEXT NOT NULL,
                win INTEGER NOT NULL,
                kills INTEGER NOT NULL,
                deaths INTEGER NOT NULL,
                assists INTEGER NOT NULL,
                cs INTEGER NOT NULL,
                damage INTEGER NOT NULL,
                PRIMARY KEY (match_id, puuid),
                FOREIGN KEY (match_id) REFERENCES matches(match_id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS participants_puuid ON participants(puuid);
            CREATE INDEX IF NOT EXISTS matches_game_end_ms ON matches(game_end_ms);

            CREATE TABLE IF NOT EXISTS live_teammate_history (
                match_id TEXT NOT NULL,
                puuid TEXT NOT NULL,
                queue_id INTEGER NOT NULL,
                game_start_ms INTEGER NOT NULL,
                team_id INTEGER NOT NULL,
                PRIMARY KEY (match_id, puuid)
            );
            CREATE INDEX IF NOT EXISTS live_teammate_history_puuid_start
                ON live_teammate_history(puuid, queue_id, game_start_ms);

            CREATE TABLE IF NOT EXISTS lane_matchups (
                patch        TEXT    NOT NULL,
                position     TEXT    NOT NULL,
                champion_id  INTEGER NOT NULL,
                opponent_id  INTEGER NOT NULL,
                games        INTEGER NOT NULL,
                sum_score    REAL    NOT NULL,
                sum_score_sq REAL    NOT NULL,
                sum_gold     REAL    NOT NULL,
                sum_gold_sq  REAL    NOT NULL,
                blue_games   INTEGER NOT NULL,
                PRIMARY KEY (patch, position, champion_id, opponent_id)
            );
            CREATE INDEX IF NOT EXISTS lane_matchups_position_patch
                ON lane_matchups(position, patch);

            CREATE TABLE IF NOT EXISTS lane_ratings (
                patch       TEXT    NOT NULL,
                position    TEXT    NOT NULL,
                champion_id INTEGER NOT NULL,
                rating      REAL    NOT NULL,
                games       INTEGER NOT NULL,
                PRIMARY KEY (patch, position, champion_id)
            );
            CREATE INDEX IF NOT EXISTS lane_ratings_position_patch
                ON lane_ratings(position, patch);

            CREATE TABLE IF NOT EXISTS rating_baselines (
                patch        TEXT    NOT NULL,
                position     TEXT    NOT NULL,
                metric       TEXT    NOT NULL,
                samples      INTEGER NOT NULL,
                sum_value    REAL    NOT NULL,
                sum_value_sq REAL    NOT NULL,
                PRIMARY KEY (patch, position, metric)
            );

            CREATE TABLE IF NOT EXISTS match_timelines (
                match_id TEXT PRIMARY KEY,
                payload  TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS embed_button_states (
                message_id INTEGER PRIMARY KEY,
                channel_id INTEGER NOT NULL,
                kind       TEXT    NOT NULL,
                payload    TEXT    NOT NULL,
                updated_at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS embed_button_states_updated_at
                ON embed_button_states(updated_at);
            CREATE INDEX IF NOT EXISTS embed_button_states_kind
                ON embed_button_states(kind, updated_at);

            CREATE TABLE IF NOT EXISTS post_matches (
                match_id TEXT NOT NULL,
                kind     TEXT NOT NULL,
                digest   TEXT NOT NULL,
                payload  BLOB NOT NULL,
                PRIMARY KEY (match_id, kind, digest)
            );

            PRAGMA user_version = 6;
            """
        )
        return version

    def _initialize(self) -> None:
        """Handle initialize."""
        try:
            if self.path != ":memory:":
                Path(self.path).parent.mkdir(parents=True, exist_ok=True)
            with self._database() as db:
                version = self._create_tables(db)
                if version < 2:
                    for row in db.execute(
                        "SELECT match_id, payload FROM matches"
                    ).fetchall():
                        try:
                            payload = _unpack(row["payload"])
                            db.executemany(
                                "INSERT OR REPLACE INTO participants VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                                self._participant_rows(
                                    row["match_id"], payload.get("info", {})
                                ),
                            )
                        except (json.JSONDecodeError, TypeError, ValueError):
                            LOGGER.warning(
                                "Skipping malformed cached match %s during migration",
                                row["match_id"],
                            )
            # Now, so a damaged later file shows at startup rather than on first use.
            self._ready = True
            with self._database():
                pass
            LOGGER.info("Match cache initialized at %s", self.path)
        except sqlite3.DatabaseError as error:
            self._usable = False
            LOGGER.warning("Match cache is unavailable: %s", error)
            self.close()

    def get(self, match_id: str) -> dict[str, Any] | None:
        """Return get."""
        if not self._usable:
            return None
        try:
            with self._lock, self._database() as db:
                row = self._row(db, "SELECT payload FROM {db}.matches WHERE match_id = ?", (match_id,))
                self._used((match_id,))
            LOGGER.debug("Match cache %s: %s", "hit" if row else "miss", match_id)
            return _unpack(row["payload"]) if row else None
        except (sqlite3.DatabaseError, json.JSONDecodeError) as error:
            LOGGER.warning("Could not read match %s from cache: %s", match_id, error)
            return None

    def match_queue_id(self, match_id: str) -> int | None:
        """Return a League match's saved queue ID, or None when it is unknown.

        Matches without results from Riot, such as ARAM: Mayhem, are never saved, so
        their queue comes from the lobby recorded while they were live.
        """
        if not self._usable:
            return None
        try:
            with self._lock, self._database() as db:
                row = self._row(
                    db, "SELECT queue_id FROM {db}.matches WHERE match_id = ? AND queue_id IS NOT NULL", (match_id,)
                ) or self._row(
                    db, "SELECT queue_id FROM {db}.live_teammate_history WHERE match_id = ? LIMIT 1", (match_id,)
                )
            return row["queue_id"] if row else None
        except sqlite3.DatabaseError as error:
            LOGGER.warning("Could not read the queue of match %s: %s", match_id, error)
            return None

    def game_times(self, match_ids: Sequence[str]) -> dict[str, tuple[int, int]]:
        """Return the start and end in ms of these League matches, from results, else their saved post."""
        times: dict[str, tuple[int, int]] = {}
        if not self._usable:
            return times
        try:
            with self._lock, self._database() as db:
                for match_id in match_ids:
                    row = self._row(db, "SELECT payload FROM {db}.matches WHERE match_id = ?", (match_id,))
                    post = None if row else self._row(
                        db, "SELECT payload FROM {db}.post_matches WHERE match_id = ? AND kind = 'match'", (match_id,))
                    try:
                        match = _unpack(row["payload"]) if row else _unpack(post["payload"])["match"] if post else {}
                        span = game_span(match)
                    except (AttributeError, KeyError, TypeError, ValueError):
                        LOGGER.warning("Skipping the damaged times of match %s", match_id)
                        continue
                    if span:
                        times[match_id] = span
        except sqlite3.DatabaseError as error:
            LOGGER.warning("Could not read the times of saved matches: %s", error)
        return times

    def champions_played(self, match_ids: Sequence[str]) -> dict[str, dict[str, str | int]]:
        """Return each match's champions by PUUID: names from results, else live-game champion IDs.

        Matches without results from Riot, such as ARAM: Mayhem, are only in their saved post.
        """
        champions: dict[str, dict[str, str | int]] = {}
        if not self._usable:
            return champions
        try:
            with self._lock, self._database() as db:
                for match_id in match_ids:
                    found = {row["puuid"]: row["champion"] for row in db.execute(
                        f"SELECT puuid, champion FROM {self._holder(db, match_id) or 'main'}.participants "
                        "WHERE match_id = ?", (match_id,))}
                    for row in () if found else self._rows(
                            db, "SELECT match_id, payload FROM {db}.post_matches WHERE match_id = ? AND kind = 'match'",
                            (match_id,)):
                        try:
                            for player in _unpack(row["payload"])["match"]["info"]["participants"]:
                                champion = player.get("championName") or player.get("championId")
                                if champion and player.get("puuid"):
                                    found.setdefault(player["puuid"], champion)
                        except (AttributeError, KeyError, TypeError, ValueError):
                            LOGGER.warning("Skipping the damaged saved post of match %s", match_id)
                    champions[match_id] = found
        except sqlite3.DatabaseError as error:
            LOGGER.warning("Could not read the champions of saved matches: %s", error)
        return champions

    def put(self, match_id: str, platform: str, payload: dict[str, Any]) -> bool:
        """Save one finished League match under its own ID; return whether it can be read back.

        Without a tracked player it stays in memory only. Games from before patch 26.1
        are not saved.
        """
        if _names_another_match(match_id, payload):
            return False
        if is_from_dropped_patch(payload):
            LOGGER.debug("Not saving match %s: it is from before patch 26.1", match_id)
            return False
        info = payload.get("info", {})
        game_end_ms = info.get("gameEndTimestamp")
        if not game_end_ms:
            LOGGER.debug("Skipping cache write for %s: no gameEndTimestamp", match_id)
            return False
        if not info.get("participants"):
            LOGGER.warning("Not saving match %s: it has no players", match_id)
            return False
        try:
            with self._lock, self._database() as db:
                schema = self._place(db, "matches", match_id, _player_puuids(info),
                                     _start_seconds(payload) or int(game_end_ms) / 1000)
                db.execute(
                    f"INSERT OR REPLACE INTO {schema}.matches VALUES (?, ?, ?, ?, ?)",
                    (
                        match_id,
                        platform,
                        info.get("queueId"),
                        int(game_end_ms),
                        _pack(payload),
                    ),
                )
                db.execute(f"DELETE FROM {schema}.participants WHERE match_id = ?", (match_id,))
                db.executemany(
                    f"INSERT OR REPLACE INTO {schema}.participants VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    self._participant_rows(match_id, info),
                )
            LOGGER.debug("Cached match %s (platform=%s)", match_id, platform)
            return True
        except (sqlite3.DatabaseError, TypeError, ValueError) as error:
            LOGGER.warning("Could not cache match %s: %s", match_id, error)
            return False

    def recent_match_ids(self, puuid: str, limit: int | None = None) -> list[str]:
        """List a player's saved League matches, newest first, remakes included."""
        if not self._usable:
            return []
        try:
            with self._lock, self._database() as db:
                rows = self._rows(
                    db,
                    """
                    SELECT m.match_id, m.game_end_ms FROM {db}.participants AS p
                    JOIN {db}.matches AS m ON m.match_id = p.match_id
                    WHERE p.puuid = ? ORDER BY m.game_end_ms DESC LIMIT ?
                    """,
                    (puuid, -1 if limit is None else limit),
                )
                self._used(row["match_id"] for row in rows)
            rows.sort(key=lambda row: row["game_end_ms"], reverse=True)
            return [row["match_id"] for row in rows[:limit]]
        except sqlite3.DatabaseError as error:
            LOGGER.warning("Could not list saved matches: %s", error)
            return []

    def get_tft(self, match_id: str) -> dict[str, Any] | None:
        """Return a saved finished TFT match, also from an old post's record."""
        return next(iter(self._tft_payloads("AND match_id = ?", (match_id,))), None)

    def player_tft_payloads(self, puuid: str) -> list[dict[str, Any]]:
        """Return a player's saved TFT matches, newest first."""
        found = {}
        for payload in self._tft_payloads():
            if any(row.get("puuid") == puuid for row in payload["info"]["participants"]):
                found.setdefault(payload["metadata"]["match_id"], payload)
        return sorted(
            found.values(), key=lambda payload: payload["info"].get("game_datetime") or 0, reverse=True
        )

    def _tft_payloads(self, where: str = "", values: tuple = ()) -> list[dict[str, Any]]:
        """Read finished TFT matches, preferring directly saved ones over post records."""
        if not self._usable:
            return []
        try:
            with self._lock, self._database() as db:
                rows = sorted(
                    (row for schema in self._files() for row in db.execute(
                        f"SELECT kind, payload FROM {schema}.post_matches WHERE kind IN ('tft', 'match') {where}",
                        values)),
                    key=lambda row: row["kind"] == "match",
                )
        except sqlite3.DatabaseError as error:
            LOGGER.warning("Could not read saved TFT matches: %s", error)
            return []
        payloads = []
        for row in rows:
            try:
                payload = _unpack(row["payload"])
                if row["kind"] == "match":
                    if payload["game_type"] != "tft":
                        continue
                    payload = payload["match"]
            except (KeyError, TypeError, ValueError):
                LOGGER.warning("Skipping a damaged saved TFT match")
                continue
            if _finished_tft(payload):
                payloads.append(payload)
        return payloads

    def put_tft(self, match_id: str, payload: dict[str, Any]) -> bool:
        """Save one finished TFT match, apart from every League table."""
        if not self._usable or not _finished_tft(payload) or payload["metadata"]["match_id"] != match_id:
            LOGGER.debug("Not saving TFT match %s: unfinished or malformed", match_id)
            return False
        try:
            encoded = _pack(payload)
            with self._lock, self._database() as db:
                # One row per match: Riot never changes a finished result.
                schema = self._schema_for(match_id, _start_seconds(payload))
                db.execute(
                    f"INSERT OR IGNORE INTO {schema}.post_matches VALUES (?, 'tft', '', ?)", (match_id, encoded)
                )
            return True
        except (sqlite3.DatabaseError, TypeError, ValueError) as error:
            LOGGER.warning("Could not save TFT match %s: %s", match_id, error)
            return False

    def get_timeline(self, match_id: str) -> dict[str, Any] | None:
        """Return a cached immutable Match-V5 timeline, if present."""
        if not self._usable:
            return None
        try:
            with self._lock, self._database() as db:
                row = self._row(db, "SELECT payload FROM {db}.match_timelines WHERE match_id = ?", (match_id,))
                self._used((match_id,))
            LOGGER.debug("Timeline cache %s: %s", "hit" if row else "miss", match_id)
            return _unpack(row["payload"]) if row else None
        except (sqlite3.DatabaseError, json.JSONDecodeError) as error:
            LOGGER.warning("Could not read timeline %s from cache: %s", match_id, error)
            return None

    def put_timeline(self, match_id: str, payload: dict[str, Any]) -> bool:
        """Persist one immutable Match-V5 timeline, in memory only without a tracked player."""
        if not self._usable or not match_id or not isinstance(payload, dict):
            return False
        if not (payload.get("info") or {}).get("frames"):
            LOGGER.warning("Not saving timeline %s: it has no frames", match_id)
            return False
        if _names_another_match(match_id, payload):
            return False
        try:
            encoded = _pack(payload)
            with self._lock, self._database() as db:
                players = ((payload.get("metadata") or {}).get("participants")
                           or _player_puuids(payload["info"])
                           or [row[0] for schema in self._schemas() for row in db.execute(
                               f"SELECT puuid FROM {schema}.participants WHERE match_id = ?", (match_id,))])
                schema = self._place(db, "match_timelines", match_id, players, _start_seconds(payload))
                if schema != LOOKUPS:
                    # Beside its match when that is saved, so the two never split.
                    schema = self._holder(db, match_id) or schema
                db.execute(
                    f"INSERT OR REPLACE INTO {schema}.match_timelines VALUES (?, ?)",
                    (match_id, encoded),
                )
            LOGGER.debug("Cached timeline %s", match_id)
            return True
        except (sqlite3.DatabaseError, TypeError, ValueError) as error:
            LOGGER.warning("Could not cache timeline %s: %s", match_id, error)
            return False

    def has_embed_button_states(self) -> bool:
        """Whether any persistent component record is stored, without reading payloads."""
        if not self._usable:
            return False
        try:
            with self._lock, self._database() as db:
                return (db.execute("SELECT 1 FROM embed_button_states LIMIT 1").fetchone() is not None
                        or self._row(db, "SELECT 1 FROM {db}.post_matches LIMIT 1", ()) is not None)
        except sqlite3.DatabaseError as error:
            LOGGER.warning("Could not check persistent view states: %s", error)
            return False

    def load_embed_button_states(
        self, kinds: Sequence[str] | None = None
    ) -> list[dict[str, Any]]:
        """Load persistent Discord component records, oldest first.

        ``kinds`` filters in SQL, so payloads of other kinds are never decoded.
        """
        if not self._usable:
            return []
        where = ""
        if kinds is not None:
            where = f"WHERE kind IN ({','.join('?' * len(kinds))})"
        try:
            with self._lock, self._database() as db:
                rows = db.execute(
                    f"""
                    SELECT message_id, channel_id, kind, payload
                    FROM embed_button_states {where} ORDER BY updated_at
                    """,
                    tuple(kinds or ()),
                ).fetchall()
            states = []
            for row in rows:
                try:
                    payload = _unpack(row["payload"])
                except (json.JSONDecodeError, TypeError, ValueError):
                    LOGGER.warning(
                        "Skipping malformed persistent view state for message %s",
                        row["message_id"],
                    )
                    continue
                states.append(
                    {
                        "message_id": int(row["message_id"]),
                        "channel_id": int(row["channel_id"]),
                        "kind": str(row["kind"]),
                        "payload": payload,
                    }
                )
            return states
        except sqlite3.DatabaseError as error:
            LOGGER.warning("Could not load persistent view states: %s", error)
            return []

    def load_embed_button_state(self, message_id: int) -> dict[str, Any] | None:
        """Load one persistent component record by its message ID."""
        if not self._usable:
            return None
        try:
            with self._lock, self._database() as db:
                row = db.execute(
                    "SELECT kind, payload FROM embed_button_states WHERE message_id = ?",
                    (message_id,),
                ).fetchone()
            return {"kind": row["kind"], "payload": _unpack(row["payload"])} if row else None
        except (sqlite3.DatabaseError, json.JSONDecodeError) as error:
            LOGGER.warning("Could not load view state for message %s: %s", message_id, error)
            return None

    def remember_embed_button_state(
        self, message_id: int, channel_id: int, kind: str, payload: dict[str, Any]
    ) -> bool:
        """Upsert one component record without rewriting every stored payload."""
        if not self._usable:
            return False
        try:
            encoded = _pack(payload)
            with self._lock, self._database() as db:
                db.execute(
                    """
                    INSERT INTO embed_button_states
                        (message_id, channel_id, kind, payload, updated_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(message_id) DO UPDATE SET
                        channel_id = excluded.channel_id,
                        kind = excluded.kind,
                        payload = excluded.payload,
                        updated_at = excluded.updated_at
                    """,
                    (message_id, channel_id, kind, encoded, time.time_ns()),
                )
                if kind == "match":
                    try:
                        self._keep_post_match(db, kind, payload)
                    except (AttributeError, KeyError, TypeError, ValueError):
                        LOGGER.debug("No match to keep from message %s", message_id)
            return True
        except (sqlite3.DatabaseError, TypeError, ValueError) as error:
            LOGGER.warning("Could not persist component state: %s", error)
            return False

    def _keep_post_match(self, db: sqlite3.Connection, kind: str, payload: dict[str, Any]) -> bool:
        """Save a post's match unless the match table has it; return whether it was new.

        These rows stay out of ``matches`` and ``participants``, so a lobby without
        a result or a TFT game never changes League statistics. A League game without
        a tracked player is not saved. Raises when the match is unrecognized or the
        saved copy does not read back the same.
        """
        match_id = _post_match_id(kind, payload)
        if payload["game_type"] == "lol" and not self._keeps(
                _player_puuids(payload["match"].get("info") if kind == "match" else payload["game"])):
            return False
        schema = (self._holder(db, match_id) if _start_seconds(payload) is None else None
                  ) or self._schema_for(match_id, _start_seconds(payload))
        if payload["game_type"] == "lol":
            row = self._row(db, "SELECT payload FROM {db}.matches WHERE match_id = ?", (match_id,))
            try:
                if row and _unpack(row["payload"])["info"]["participants"]:
                    return False
            except (KeyError, TypeError, ValueError):
                pass  # A damaged match row is no reason to drop the post's copy.
        elif kind == "match":
            row = self._row(
                db, "SELECT payload FROM {db}.post_matches WHERE match_id = ? AND kind = 'tft'", (match_id,))
            try:
                if row and _unpack(row["payload"]) == payload["match"]:
                    return False
            except ValueError:
                pass
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()
        added = db.execute(
            f"INSERT OR IGNORE INTO {schema}.post_matches VALUES (?, ?, ?, ?)",
            (match_id, kind, digest, _pack(payload)),
        ).rowcount
        row = db.execute(
            f"SELECT payload FROM {schema}.post_matches WHERE match_id = ? AND kind = ? AND digest = ?",
            (match_id, kind, digest),
        ).fetchone()
        if _unpack(row["payload"]) != payload:
            raise ValueError("saved copy differs")
        return added == 1

    def expire_post_records(
        self, before: int, *, after: int = 0, limit: int = 25
    ) -> ExpiredBatch | None:
        """Remove one batch of post records with IDs between ``after`` and ``before``.

        A match found only in a post is saved in the same transaction. Records
        that cannot be read or recognized are kept. Returns ``None`` when no
        record is left to look at, or when the database refuses.
        """
        if not self._usable:
            return None
        removed = saved = kept = 0
        try:
            with self._lock, self._database() as db:
                rows = db.execute(
                    """
                    SELECT message_id, kind, payload FROM embed_button_states
                    WHERE message_id > ? AND message_id < ? ORDER BY message_id LIMIT ?
                    """,
                    (after, before, limit),
                ).fetchall()
                for row in rows:
                    if row["kind"] not in POST_KINDS_WITHOUT_MATCH_DATA:
                        try:
                            saved += self._keep_post_match(db, row["kind"], _unpack(row["payload"]))
                        except (AttributeError, KeyError, TypeError, ValueError):
                            kept += 1
                            continue
                    db.execute(
                        "DELETE FROM embed_button_states WHERE message_id = ?", (row["message_id"],)
                    )
                    removed += 1
        except sqlite3.DatabaseError as error:
            LOGGER.warning("Could not remove expired post records: %s", error)
            return None
        return ExpiredBatch(rows[-1]["message_id"], removed, saved, kept) if rows else None

    def import_embed_button_states(self, states: Sequence[dict[str, Any]]) -> int:
        """Bulk-import legacy JSON component records into the SQLite store."""
        rows = []
        timestamp = time.time_ns()
        for offset, state in enumerate(states):
            try:
                message_id = int(state["message_id"])
                channel_id = int(state["channel_id"])
                kind = str(state["kind"])
                payload = _pack(state["payload"])
            except (KeyError, TypeError, ValueError):
                continue
            rows.append((message_id, channel_id, kind, payload, timestamp + offset))
        if not rows or not self._usable:
            return 0
        try:
            with self._lock, self._database() as db:
                db.executemany(
                    """
                    INSERT INTO embed_button_states
                        (message_id, channel_id, kind, payload, updated_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(message_id) DO UPDATE SET
                        channel_id = excluded.channel_id,
                        kind = excluded.kind,
                        payload = excluded.payload,
                        updated_at = excluded.updated_at
                    """,
                    rows,
                )
            return len(rows)
        except sqlite3.DatabaseError as error:
            LOGGER.warning("Could not import legacy component states: %s", error)
            return 0

    def prune(self, *, older_than_days: int = 180) -> int:
        """Retain matches, timelines and live observations indefinitely.

        The legacy argument is accepted for maintenance-call compatibility.
        """
        return 0

    def champion_stats(self, puuid: str) -> list[ChampionStats]:
        """Handle stats."""
        if not self._usable:
            return []
        try:
            with self._lock, self._database() as db:
                schemas = self._schemas()
                every = " UNION ALL ".join(
                    f"SELECT * FROM {schema}.participants p WHERE p.puuid = ? AND p.remake = 0" + "".join(
                        f" AND NOT EXISTS (SELECT 1 FROM {older}.matches o WHERE o.match_id = p.match_id)"
                        for older in schemas[:index])
                    for index, schema in enumerate(schemas))
                rows = db.execute(
                    f"""
                    SELECT champion, COUNT(*) games, SUM(win) wins, SUM(kills) kills,
                           SUM(deaths) deaths, SUM(assists) assists, SUM(cs) cs,
                           SUM(damage) damage
                    FROM ({every})
                    GROUP BY champion ORDER BY games DESC, wins DESC, champion
                    """,
                    (puuid,) * len(schemas),
                ).fetchall()
            return [ChampionStats(**dict(row)) for row in rows]
        except sqlite3.DatabaseError as error:
            LOGGER.warning("Could not query champion stats: %s", error)
            return []

    def champion_match_payloads(self, puuid: str, champion: str) -> list[dict[str, Any]]:
        """Return relevant cached, non-remake Match-V5 payloads in game order.

        JSON decoding stays inside the cache boundary: one damaged row is
        logged and skipped rather than making a command fail for all history.
        """
        if not self._usable:
            return []
        try:
            with self._lock, self._database() as db:
                rows = self._rows(
                    db,
                    """
                    SELECT m.match_id, m.game_end_ms, m.payload
                    FROM {db}.participants AS p
                    JOIN {db}.matches AS m ON m.match_id = p.match_id
                    WHERE p.puuid = ? AND lower(p.champion) = ? AND p.remake = 0
                    ORDER BY m.game_end_ms ASC
                    """,
                    (puuid, champion_key(champion)),
                )
                rows.sort(key=lambda row: row["game_end_ms"])
                self._used(row["match_id"] for row in rows)
        except sqlite3.DatabaseError as error:
            LOGGER.warning("Could not query cached champion matches: %s", error)
            return []

        payloads: list[dict[str, Any]] = []
        for row in rows:
            try:
                payload = _unpack(row["payload"])
            except (json.JSONDecodeError, TypeError, ValueError) as error:
                LOGGER.warning("Skipping malformed cached champion match: %s", error)
                continue
            if isinstance(payload, dict):
                payloads.append(payload)
        return payloads

    def remember_live_team_games(
        self, match_id: str, queue_id: int, start_ms: int,
        participants: dict[str, dict[str, Any]],
    ) -> dict[str, dict[str, int]]:
        """Save each live identity once and return ten games including this lobby.

        A lobby without a tracked player is remembered in memory only.

        Live observations are separate from completed statistics/results. The
        inclusive start-time window counts the current lobby, excludes future
        lobbies, and survives repeated formatting and process restarts.
        """
        histories = {puuid: {} for puuid in participants}
        if not self._usable:
            return histories
        try:
            with self._lock, self._database() as db:
                schema = self._place(db, "live_teammate_history", match_id, participants,
                                     start_ms / 1000 if start_ms else None)
                db.executemany(
                    f"INSERT OR IGNORE INTO {schema}.live_teammate_history "
                    "(match_id, puuid, queue_id, game_start_ms, team_id) VALUES (?, ?, ?, ?, ?)",
                    [(match_id, puuid, queue_id, start_ms, p["teamId"])
                     for puuid, p in participants.items()],
                )
                for puuid in participants:
                    histories[puuid] = self._live_games(db, puuid, queue_id, start_ms)
            return histories
        except sqlite3.DatabaseError as error:
            LOGGER.warning("Could not save live teammate history: %s", error)
            return {puuid: {} for puuid in participants}

    def _live_games(self, db: sqlite3.Connection, puuid: str, queue_id: int, start_ms: int) -> dict[str, int]:
        """A player's ten latest observed lobbies in the seven days through ``start_ms``."""
        rows = self._rows(
            db,
            "SELECT match_id, team_id, game_start_ms FROM {db}.live_teammate_history "
            "WHERE puuid = ? AND queue_id = ? AND game_start_ms >= ? AND game_start_ms <= ? "
            "ORDER BY game_start_ms DESC, match_id DESC LIMIT 10",
            (puuid, queue_id, start_ms - 7 * 86400000, start_ms),
        )
        rows.sort(key=lambda row: (row["game_start_ms"], row["match_id"]), reverse=True)
        return {row["match_id"]: int(row["team_id"]) for row in rows[:10]}

    def recent_live_team_games(self, puuid: str, queue_id: int, start_ms: int) -> dict[str, int]:
        """Read ten observed lobbies through this start time within seven days.

        Includes the selected lobby if already observed; rendering never writes
        observations or turns completed Mayhem notices into party evidence.
        """
        if not self._usable or not puuid:
            return {}
        try:
            with self._lock, self._database() as db:
                return self._live_games(db, puuid, queue_id, start_ms)
        except sqlite3.DatabaseError as error:
            LOGGER.warning("Could not query live teammate history: %s", error)
            return {}

    def prior_encounters(self, puuid: str, before_ms: int) -> dict[str, set[bool]]:
        """Allies/enemies from only the immediately previous observed game.

        Select the latest completed match or live observation before this game.
        Older encounters never contribute, even when the previous game has no
        eligible relations (such as a remake or Arena). Cached history may be
        incomplete. Teams are compared within that one game, not blue/red sides.
        """
        if not self._usable or not puuid or before_ms <= 0:
            return {}
        try:
            with self._lock, self._database() as db:
                schemas = self._schemas()
                unfinished = " AND ".join(
                    f"NOT EXISTS (SELECT 1 FROM {schema}.matches m WHERE m.match_id = a.match_id "
                    "AND m.game_end_ms >= ?)" for schema in schemas)
                latest = None
                for schema in schemas:
                    found = db.execute(
                        f"""
                        SELECT match_id, observed_ms FROM (
                            SELECT m.match_id, m.game_end_ms AS observed_ms
                            FROM {schema}.participants a JOIN {schema}.matches m ON m.match_id = a.match_id
                            WHERE a.puuid = ? AND m.game_end_ms < ?
                            UNION ALL
                            SELECT a.match_id, a.game_start_ms AS observed_ms
                            FROM {schema}.live_teammate_history a
                            WHERE a.puuid = ? AND a.game_start_ms < ? AND {unfinished}
                        ) ORDER BY observed_ms DESC, match_id DESC LIMIT 1
                        """, (puuid, before_ms, puuid, before_ms, *[before_ms] * len(schemas)),
                    ).fetchone()
                    if found and (latest is None or (found["observed_ms"], found["match_id"]) > latest):
                        latest = (found["observed_ms"], found["match_id"])
                if latest is None:
                    return {}
                previous = latest[1]
                unsaved = " AND ".join(
                    f"NOT EXISTS (SELECT 1 FROM {schema}.matches m WHERE m.match_id = a.match_id)"
                    for schema in schemas)
                rows = [row for schema in schemas for row in db.execute(
                    f"""
                    SELECT b.puuid, a.team_id = b.team_id AS ally
                    FROM {schema}.participants a JOIN {schema}.participants b ON a.match_id = b.match_id
                    JOIN {schema}.matches m ON m.match_id = a.match_id
                    WHERE a.puuid = ? AND b.puuid != a.puuid
                      AND a.match_id = ?
                      AND a.remake = 0 AND b.remake = 0
                      AND a.team_id IN (100, 200) AND b.team_id IN (100, 200)
                      AND m.queue_id > 0 AND m.queue_id NOT BETWEEN 1700 AND 1799
                    UNION
                    SELECT b.puuid, a.team_id = b.team_id AS ally
                    FROM {schema}.live_teammate_history a JOIN {schema}.live_teammate_history b
                      ON a.match_id = b.match_id
                    WHERE a.puuid = ? AND b.puuid != a.puuid
                      AND a.match_id = ?
                      AND {unsaved}
                      AND a.team_id IN (100, 200) AND b.team_id IN (100, 200)
                      AND a.queue_id > 0 AND a.queue_id NOT BETWEEN 1700 AND 1799
                    """, (puuid, previous, puuid, previous),
                )]
            encounters = {}
            for row in rows:
                encounters.setdefault(row["puuid"], set()).add(bool(row["ally"]))
            return encounters
        except sqlite3.DatabaseError as error:
            LOGGER.warning("Could not query prior encounters: %s", error)
            return {}

    def recent_team_matches(
        self, puuid: str, queue_id: int, before_ms: int
    ) -> dict[str, int]:
        """Last ten cached non-remake games in this queue in the prior seven days.

        The strict end-time cutoff excludes the game being inspected and future
        games when viewing an old match. This is partial cached history, not a
        guarantee that every game the account played has been collected.
        """
        if not self._usable or not puuid:
            return {}
        try:
            with self._lock, self._database() as db:
                rows = self._rows(
                    db,
                    """
                    SELECT m.match_id, p.team_id, m.game_end_ms
                    FROM {db}.participants p JOIN {db}.matches m ON m.match_id = p.match_id
                    WHERE p.puuid = ? AND m.queue_id = ? AND p.remake = 0
                      AND m.game_end_ms >= ? AND m.game_end_ms < ?
                    ORDER BY m.game_end_ms DESC, m.match_id DESC LIMIT 10
                    """,
                    (puuid, queue_id, before_ms - 7 * 86400000, before_ms),
                )
            rows.sort(key=lambda row: (row["game_end_ms"], row["match_id"]), reverse=True)
            return {row["match_id"]: int(row["team_id"]) for row in rows[:10]}
        except sqlite3.DatabaseError as error:
            LOGGER.warning("Could not query premade history: %s", error)
            return {}

    def player_match_payloads(self, puuid: str) -> list[dict[str, Any]]:
        """Read a player's cached games, newest first, skipping bad rows.

        Remakes are included because recorded LP decides whether they count;
        win/loss counters settle that with ``history.player_result``.
        """
        if not self._usable or not puuid:
            return []
        try:
            with self._lock, self._database() as db:
                rows = self._rows(
                    db,
                    """SELECT m.match_id, m.game_end_ms, m.payload FROM {db}.matches m JOIN {db}.participants p
                       ON p.match_id = m.match_id
                       WHERE p.puuid = ?
                       ORDER BY m.game_end_ms DESC, m.match_id DESC""", (puuid,),
                )
                rows.sort(key=lambda row: (row["game_end_ms"], row["match_id"]), reverse=True)
                self._used(row["match_id"] for row in rows)
        except sqlite3.DatabaseError as error:
            LOGGER.warning("Could not query player history: %s", error)
            return []
        payloads = []
        for row in rows:
            try:
                payloads.append(_unpack(row["payload"]))
            except (ValueError, TypeError):
                LOGGER.warning("Skipping malformed cached match %s", row["match_id"])
        return payloads

    def remake_match_ids(self, puuid: str | None = None) -> set[str]:
        """Return the IDs of saved remakes, for one player or for everyone."""
        if not self._usable:
            return set()
        try:
            with self._lock, self._database() as db:
                rows = self._rows(
                    db, "SELECT DISTINCT match_id FROM {db}.participants "
                    "WHERE remake = 1 AND (? IS NULL OR puuid = ?)", (puuid, puuid),
                )
            return {row["match_id"] for row in rows}
        except sqlite3.DatabaseError as error:
            LOGGER.warning("Could not query saved remakes: %s", error)
            return set()

    def duo_record(
        self, first_puuid: str, second_puuid: str, *, queues: frozenset[int] | None = None,
        remake_lp: dict[str, int] | None = None, counts: Callable[[dict[str, Any]], bool] | None = None,
    ) -> tuple[int, int]:
        """Return the games two players shared on one team, and their wins.

        ``queues`` limits them to exact queue IDs. In Arena, only games in the
        same small team count, since ``team_id`` just splits the lobby in two.
        ``counts`` decides from the first player's saved entry whether a game counts.
        ``remake_lp`` holds the first player's recorded LP by match ID, which decides remakes.
        """
        if not self._usable or first_puuid == second_puuid:
            return 0, 0
        try:
            with self._lock, self._database() as db:
                rows = self._rows(
                    db,
                    f"""
                    SELECT m.match_id, m.queue_id, a.win, a.remake,
                           CASE WHEN ? OR m.queue_id IN ({_ARENA_QUEUES}) THEN m.payload END AS payload,
                           m.queue_id IN ({_ARENA_QUEUES}) AS arena
                    FROM {{db}}.participants a
                    JOIN {{db}}.participants b ON a.match_id = b.match_id
                    JOIN {{db}}.matches m ON m.match_id = a.match_id
                    WHERE a.puuid = ? AND b.puuid = ? AND a.team_id = b.team_id
                    """,
                    (counts is not None, first_puuid, second_puuid),
                )
        except sqlite3.DatabaseError as error:
            LOGGER.warning("Could not query duo record: %s", error)
            return 0, 0
        results = [
            remake_result((remake_lp or {}).get(row["match_id"])) if row["remake"] else bool(row["win"])
            for row in rows
            if (queues is None or row["queue_id"] in queues)
            and (not row["arena"] or _same_arena_team(row["payload"], first_puuid, second_puuid))
            and (counts is None or counts(_saved_player(row["payload"], first_puuid)))
        ]
        return results.count(True) + results.count(False), results.count(True)

    def record_lane_outcomes(self, outcomes: Sequence[LaneOutcome]) -> int:
        """Upsert sufficient statistics for a batch of :class:`LaneOutcome` rows.

        Never stores a per-game row (PLAN.md §8): each ``(patch, position,
        champion, opponent)`` pair accumulates running sums instead. Because
        :func:`bot_app.lane_matchups.extract.lane_outcomes` already emits a
        row for both champions in every pair (mirrored TOP blue and TOP red
        rows, etc.), both directions land here automatically, which is what
        keeps ``effect(A, B) == -effect(B, A)`` a stored fact rather than
        something a reader has to derive.
        """
        if not self._usable or not outcomes:
            return 0
        scores = lane_composite_scores(outcomes)
        try:
            with self._lock, self._database() as db:
                for outcome, score in zip(outcomes, scores):
                    db.execute(
                        """
                        INSERT INTO lane_matchups (
                            patch, position, champion_id, opponent_id,
                            games, sum_score, sum_score_sq, sum_gold, sum_gold_sq, blue_games
                        ) VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?, ?)
                        ON CONFLICT (patch, position, champion_id, opponent_id) DO UPDATE SET
                            games = games + 1,
                            sum_score = sum_score + excluded.sum_score,
                            sum_score_sq = sum_score_sq + excluded.sum_score_sq,
                            sum_gold = sum_gold + excluded.sum_gold,
                            sum_gold_sq = sum_gold_sq + excluded.sum_gold_sq,
                            blue_games = blue_games + excluded.blue_games
                        """,
                        (
                            outcome.patch,
                            outcome.position,
                            outcome.champion_id,
                            outcome.opponent_id,
                            score,
                            score * score,
                            outcome.gold_diff,
                            outcome.gold_diff**2,
                            1 if outcome.team_id == 100 else 0,
                        ),
                    )
            with self._lock:
                self._lane_statistics_revision += 1
            LOGGER.debug("Recorded %d lane outcomes", len(outcomes))
            return len(outcomes)
        except sqlite3.DatabaseError as error:
            LOGGER.warning("Could not record lane outcomes: %s", error)
            return 0

    def lane_matchup_stats(
        self, position: str, patches: Sequence[str] | None = None
    ) -> list[LaneMatchupStat]:
        """Every stored pair row for one role, optionally limited to ``patches``."""
        if not self._usable:
            return []
        query = (
            "SELECT patch, position, champion_id, opponent_id, games, sum_score, "
            "sum_score_sq, sum_gold, sum_gold_sq, blue_games FROM lane_matchups "
            "WHERE position = ?"
        )
        params: list[Any] = [position]
        if patches:
            query += f" AND patch IN ({','.join('?' for _ in patches)})"
            params.extend(patches)
        try:
            with self._lock, self._database() as db:
                rows = db.execute(query, params).fetchall()
            return [LaneMatchupStat(**dict(row)) for row in rows]
        except sqlite3.DatabaseError as error:
            LOGGER.warning("Could not query lane matchup stats: %s", error)
            return []

    def write_lane_ratings(
        self, position: str, patch: str, ratings: dict[int, tuple[float, int]]
    ) -> int:
        """Replace one (patch, position)'s rows in ``lane_ratings`` with a fresh fit.

        ``ratings`` maps champion id to ``(rating, games)``. Ratings are a
        full recompute per fit rather than an incremental upsert, since
        :mod:`bot_app.lane_matchups.model`'s alternating-projection solver
        already refits every champion in the role together.
        """
        if not self._usable:
            return 0
        try:
            with self._lock, self._database() as db:
                db.execute(
                    "DELETE FROM lane_ratings WHERE patch = ? AND position = ?",
                    (patch, position),
                )
                db.executemany(
                    "INSERT INTO lane_ratings VALUES (?, ?, ?, ?, ?)",
                    [
                        (patch, position, champion_id, rating, games)
                        for champion_id, (rating, games) in ratings.items()
                    ],
                )
            LOGGER.info(
                "Wrote %d lane ratings for position=%s patch=%s",
                len(ratings), position, patch,
            )
            return len(ratings)
        except sqlite3.DatabaseError as error:
            LOGGER.warning("Could not write lane ratings: %s", error)
            return 0

    def lane_ratings(
        self, position: str, patches: Sequence[str] | None = None
    ) -> dict[int, float]:
        """Champion id -> rating for one role, latest patch winning on overlap."""
        if not self._usable:
            return {}
        query = "SELECT champion_id, rating FROM lane_ratings WHERE position = ?"
        params: list[Any] = [position]
        if patches:
            query += f" AND patch IN ({','.join('?' for _ in patches)})"
            params.extend(patches)
        try:
            with self._lock, self._database() as db:
                rows = db.execute(query, params).fetchall()
            return {int(row["champion_id"]): float(row["rating"]) for row in rows}
        except sqlite3.DatabaseError as error:
            LOGGER.warning("Could not query lane ratings: %s", error)
            return {}

    def record_rating_samples(self, samples: Sequence[RatingSample]) -> int:
        """Upsert sufficient statistics for a batch of :class:`RatingSample` rows.

        Stores only ``games``/``sum_value``/``sum_value_sq`` per ``(patch,
        position, metric)`` — the same no-per-game-rows discipline
        :meth:`record_lane_outcomes` follows. That is all
        :mod:`bot_app.rating_baselines` needs to recover a population mean
        and standard deviation, which is what lets a rating be a statement
        about a player rather than a ranking within one lobby.
        """
        if not self._usable or not samples:
            return 0
        try:
            with self._lock, self._database() as db:
                db.executemany(
                    """
                    INSERT INTO rating_baselines (
                        patch, position, metric, samples, sum_value, sum_value_sq
                    ) VALUES (?, ?, ?, 1, ?, ?)
                    ON CONFLICT (patch, position, metric) DO UPDATE SET
                        samples = samples + 1,
                        sum_value = sum_value + excluded.sum_value,
                        sum_value_sq = sum_value_sq + excluded.sum_value_sq
                    """,
                    [
                        (
                            sample.patch,
                            sample.position,
                            sample.metric,
                            sample.value,
                            sample.value * sample.value,
                        )
                        for sample in samples
                    ],
                )
            LOGGER.debug("Recorded %d rating samples", len(samples))
            return len(samples)
        except sqlite3.DatabaseError as error:
            LOGGER.warning("Could not record rating samples: %s", error)
            return 0

    def replace_rating_baselines(self, stats: Sequence[RatingBaselineStat]) -> int:
        """Overwrite the given ``(patch, position, metric)`` rows wholesale.

        Unlike :meth:`record_rating_samples`, which accumulates one match at
        a time, this replaces each supplied key's totals outright — so a
        backfill recomputed from the cached match corpus can be re-run
        without double-counting the games it already contributed. Keys not
        present in ``stats`` are left alone, which is what keeps a
        box-score-only backfill from erasing timeline-derived baselines
        gathered during a harvest.
        """
        if not self._usable or not stats:
            return 0
        try:
            with self._lock, self._database() as db:
                db.executemany(
                    """
                    INSERT OR REPLACE INTO rating_baselines (
                        patch, position, metric, samples, sum_value, sum_value_sq
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            stat.patch,
                            stat.position,
                            stat.metric,
                            stat.samples,
                            stat.sum_value,
                            stat.sum_value_sq,
                        )
                        for stat in stats
                    ],
                )
            LOGGER.info("Replaced %d rating baseline rows", len(stats))
            return len(stats)
        except sqlite3.DatabaseError as error:
            LOGGER.warning("Could not replace rating baselines: %s", error)
            return 0

    def ranked_role_matches(
        self, since_ms: int, until_ms: int, versions: dict[str, int]
    ) -> Iterator[tuple[str, int, int, dict[str, Any]]]:
        """Yield recent ranked matches in the files whose cached row has changed."""
        if not self._usable:
            return
        with self._lock, self._database() as db:
            found = [(schema, db.execute(
                f"""
                SELECT match_id, rowid FROM {schema}.matches
                WHERE game_end_ms BETWEEN ? AND ? AND queue_id IN (?, ?)
                """,
                (since_ms, until_ms, SOLO_QUEUE_ID, FLEX_QUEUE_ID),
            ).fetchall()) for schema in self._files()]

        for schema, rows in found:
            changed = [
                row["rowid"] for row in rows
                if versions.get(row["match_id"]) != row["rowid"]
            ]
            for first in range(0, len(changed), 32):
                batch = changed[first:first + 32]
                placeholders = ",".join("?" for _ in batch)
                with self._lock, self._database() as db:
                    payloads = db.execute(
                        f"""
                        SELECT match_id, rowid, game_end_ms, payload FROM {schema}.matches
                        WHERE rowid IN ({placeholders})
                          AND game_end_ms BETWEEN ? AND ? AND queue_id IN (?, ?)
                        """,
                        (*batch, since_ms, until_ms, SOLO_QUEUE_ID, FLEX_QUEUE_ID),
                    ).fetchall()
                for row in payloads:
                    try:
                        info = _unpack(row["payload"]).get("info") or {}
                    except (json.JSONDecodeError, AttributeError):
                        info = {}
                    if not isinstance(info, dict):
                        info = {}
                    yield row["match_id"], row["rowid"], row["game_end_ms"], info

    def iter_match_payloads(self):
        """Yield every match payload in the files, oldest first.

        Streams rather than materialising the corpus: the backfill in
        :func:`bot_app.lane_matchups.collect.backfill_rating_baselines` walks
        every stored match, and holding thousands of Match-V5 payloads in
        memory at once is avoidable.
        """
        if not self._usable:
            return
        with self._lock, self._database():
            schemas = self._files()
        previous = None
        for row in heapq.merge(*(self._stored_matches(schema) for schema in schemas),
                               key=lambda row: (row["game_end_ms"], row["match_id"])):
            if row["match_id"] == previous:
                continue
            previous = row["match_id"]
            try:
                yield _unpack(row["payload"])
            except (json.JSONDecodeError, TypeError, ValueError):
                LOGGER.warning("Skipping malformed cached match %s", row["match_id"])

    def _stored_matches(self, schema: str) -> Iterator[sqlite3.Row]:
        """One season file's match rows, oldest first, a batch at a time."""
        last_end = -1
        last_match_id = ""
        batch_size = 100
        while True:
            try:
                with self._lock, self._database() as db:
                    rows = db.execute(
                        f"""
                        SELECT match_id, game_end_ms, payload FROM {schema}.matches
                        WHERE game_end_ms > ?
                           OR (game_end_ms = ? AND match_id > ?)
                        ORDER BY game_end_ms, match_id LIMIT ?
                        """,
                        (last_end, last_end, last_match_id, batch_size),
                    ).fetchall()
            except sqlite3.DatabaseError as error:
                LOGGER.warning("Could not iterate cached matches: %s", error)
                return
            if not rows:
                return
            yield from rows
            last_end = int(rows[-1]["game_end_ms"])
            last_match_id = str(rows[-1]["match_id"])

    def rating_baseline_stats(
        self, patches: Sequence[str] | None = None
    ) -> list[RatingBaselineStat]:
        """Every stored baseline row, optionally limited to ``patches``.

        Returned unpooled, one row per patch: pooling across the patch
        window is :func:`bot_app.rating_baselines.load_baselines`' job, so
        callers that want a single patch can still have one.
        """
        if not self._usable:
            return []
        query = (
            "SELECT patch, position, metric, samples, sum_value, sum_value_sq "
            "FROM rating_baselines"
        )
        params: list[Any] = []
        if patches:
            query += f" WHERE patch IN ({','.join('?' for _ in patches)})"
            params.extend(patches)
        try:
            with self._lock, self._database() as db:
                rows = db.execute(query, params).fetchall()
            return [RatingBaselineStat(**dict(row)) for row in rows]
        except sqlite3.DatabaseError as error:
            LOGGER.warning("Could not query rating baselines: %s", error)
            return []

    def prune_lane_statistics(self, keep_patches: Sequence[str]) -> int:
        """Retain all historical patch aggregates; accept legacy callers."""
        return 0


_default_cache: MatchCache | None = None
_default_lock = threading.Lock()


def get_match_cache() -> MatchCache:
    """Return match cache."""
    global _default_cache
    if _default_cache is None:
        with _default_lock:
            if _default_cache is None:
                _default_cache = MatchCache()
    return _default_cache

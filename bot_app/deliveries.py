"""Durable record of which match posts still have to reach which channels.

A post is saved here before its match is marked as handled, so a crash or a
Discord failure cannot lose it. Each channel is tracked separately. A send whose
result is unknown is repeated only within a short window and with the same
Discord nonce, which makes Discord return the first message instead of posting
twice. After that window it is never repeated automatically.
"""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import threading
import time
import zlib
from contextlib import closing, contextmanager
from dataclasses import dataclass
from typing import Any, Iterable, Iterator

from .announcement_models import (
    MatchAnnouncement,
    match_announcement_from_payload,
    match_announcement_payload,
)
from .config import DATA_DIR

LOGGER = logging.getLogger(__name__)
PATH = DATA_DIR / "deliveries.sqlite"
_LOCK = threading.RLock()

# Discord checks an enforced nonce against "the past few minutes" of messages.
NONCE_WINDOW_MS = 2 * 60 * 1000
MAX_ATTEMPTS = 5
MAX_AGE_MS = 24 * 3600 * 1000
KEEP_FINISHED_MS = 30 * 24 * 3600 * 1000

# pending: not sent; sending: result not known yet; sent: posted, but the recap
# entry and saved controls still have to be written. The rest are final.
OPEN_STATUSES = ("pending", "sending", "sent")


@dataclass(frozen=True)
class Delivery:
    """One channel's progress for one post."""

    channel_id: int
    status: str
    message_id: int | None
    sent_ms: int | None
    due: bool


def _now_ms() -> int:
    return int(time.time() * 1000)


@contextmanager
def _database() -> Iterator[sqlite3.Connection]:
    """Open the ledger, commit on success, and always close it."""
    with _LOCK:
        PATH.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(PATH, timeout=10)) as db:
            db.row_factory = sqlite3.Row
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS pending_announcements (
                    key         TEXT PRIMARY KEY,
                    payload     BLOB,
                    created_ms  INTEGER NOT NULL,
                    finished_ms INTEGER
                );
                CREATE TABLE IF NOT EXISTS deliveries (
                    key        TEXT    NOT NULL,
                    channel_id INTEGER NOT NULL,
                    status     TEXT    NOT NULL,
                    message_id INTEGER,
                    attempts   INTEGER NOT NULL DEFAULT 0,
                    started_ms INTEGER,
                    sent_ms    INTEGER,
                    next_ms    INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (key, channel_id)
                );
                """
            )
            with db:
                yield db


def announcement_key(announcement: MatchAnnouncement) -> str:
    """Identify a post by game and match, or by its content without a match ID."""
    metadata = announcement.match.get("metadata", {})
    match_id = metadata.get("matchId") or metadata.get("match_id")
    if not match_id:
        text = json.dumps(match_announcement_payload(announcement), sort_keys=True)
        match_id = "content-" + hashlib.sha256(text.encode("utf-8")).hexdigest()
    return f"{announcement.game_type}:{match_id}"


def nonce(key: str, channel_id: int) -> str:
    """Return the same short nonce every time for one post in one channel."""
    return hashlib.sha256(f"{key}:{channel_id}".encode("utf-8")).hexdigest()[:24]


def queue(announcements: Iterable[MatchAnnouncement]) -> None:
    """Save posts before their matches are marked as handled; repeats are ignored."""
    rows = [
        (
            announcement_key(announcement),
            zlib.compress(json.dumps(match_announcement_payload(announcement)).encode("utf-8")),
            _now_ms(),
        )
        for announcement in announcements
    ]
    if rows:
        with _database() as db:
            db.executemany(
                "INSERT OR IGNORE INTO pending_announcements (key, payload, created_ms) "
                "VALUES (?, ?, ?)", rows,
            )


def unfinished() -> list[MatchAnnouncement]:
    """Return saved posts that still need work, oldest first."""
    now = _now_ms()
    with _database() as db:
        db.execute("DELETE FROM deliveries WHERE key IN (SELECT key FROM pending_announcements "
                   "WHERE finished_ms < ?)", (now - KEEP_FINISHED_MS,))
        db.execute("DELETE FROM pending_announcements WHERE finished_ms < ?",
                   (now - KEEP_FINISHED_MS,))
        rows = db.execute(
            "SELECT key, payload FROM pending_announcements WHERE finished_ms IS NULL "
            "ORDER BY created_ms, rowid"
        ).fetchall()
    announcements = []
    for row in rows:
        try:
            payload = json.loads(zlib.decompress(row["payload"]))
            announcements.append(match_announcement_from_payload(payload))
        except (AttributeError, TypeError, ValueError, zlib.error):
            LOGGER.error("Dropping unreadable saved post %s", row["key"])
            finish(row["key"])
    return announcements


def open_post(key: str) -> dict[int, Delivery] | None:
    """Return each channel's progress, or ``None`` when the post needs no more work.

    An empty result means its channels have not been chosen yet.
    """
    now = _now_ms()
    with _database() as db:
        post = db.execute(
            "SELECT created_ms, finished_ms FROM pending_announcements WHERE key = ?", (key,)
        ).fetchone()
        if post is None or post["finished_ms"] is not None:
            return None
        if db.execute(
            "UPDATE deliveries SET status = 'unknown' "
            "WHERE key = ? AND status = 'sending' AND started_ms < ?",
            (key, now - NONCE_WINDOW_MS),
        ).rowcount:
            LOGGER.error("Not repeating %s: Discord may already have received it", key)
        if post["created_ms"] < now - MAX_AGE_MS:
            if db.execute("UPDATE deliveries SET status = 'failed' WHERE key = ? "
                          "AND status = 'pending' AND attempts > 0", (key,)).rowcount:
                LOGGER.error("Giving up on %s: it is more than a day old", key)
        rows = db.execute("SELECT * FROM deliveries WHERE key = ?", (key,)).fetchall()
        if rows and all(row["status"] not in OPEN_STATUSES for row in rows):
            _finish(db, key)
            return None
    return {
        row["channel_id"]: Delivery(
            row["channel_id"], row["status"], row["message_id"], row["sent_ms"],
            row["next_ms"] <= now,
        )
        for row in rows
    }


def choose_channels(key: str, channel_ids: Iterable[int]) -> None:
    """Fix the channels for a post so a retry cannot add or repeat one."""
    with _database() as db:
        db.executemany(
            "INSERT OR IGNORE INTO deliveries (key, channel_id, status) VALUES (?, ?, 'pending')",
            [(key, channel_id) for channel_id in channel_ids],
        )


def start(key: str, channel_id: int) -> str | None:
    """Record that a send is about to happen.

    Returns ``first``, or ``repeat`` when an earlier result is still unknown, or
    ``None`` when repeating could post twice.
    """
    now = _now_ms()
    with _database() as db:
        row = db.execute("SELECT status, started_ms FROM deliveries WHERE key = ? AND channel_id = ?",
                         (key, channel_id)).fetchone()
        repeated = row["status"] == "sending"
        if repeated and row["started_ms"] < now - NONCE_WINDOW_MS:
            return None
        db.execute(
            "UPDATE deliveries SET status = 'sending', started_ms = ?, attempts = attempts + 1 "
            "WHERE key = ? AND channel_id = ?",
            (row["started_ms"] if repeated else now, key, channel_id),
        )
    return "repeat" if repeated else "first"


def sent(key: str, channel_id: int, message_id: int) -> None:
    """Record Discord's confirmation before any follow-up work."""
    with _database() as db:
        db.execute(
            "UPDATE deliveries SET status = 'sent', message_id = ?, sent_ms = ?, attempts = 0, "
            "next_ms = 0 WHERE key = ? AND channel_id = ?",
            (message_id, _now_ms(), key, channel_id),
        )


def close(key: str, channel_id: int, status: str) -> None:
    """Set a final status: ``done`` or ``failed``."""
    with _database() as db:
        db.execute("UPDATE deliveries SET status = ? WHERE key = ? AND channel_id = ?",
                   (status, key, channel_id))


def retry(key: str, channel_id: int, *, attempted: bool = False) -> None:
    """Wait longer after each clear failure, and stop after the last attempt.

    ``attempted`` means :func:`start` already counted this attempt.
    """
    with _database() as db:
        row = db.execute("SELECT status, attempts FROM deliveries WHERE key = ? AND channel_id = ?",
                         (key, channel_id)).fetchone()
        attempts = row["attempts"] + (0 if attempted else 1)
        posted = row["status"] == "sent"
        if attempts >= MAX_ATTEMPTS:
            status = "done" if posted else "failed"
            LOGGER.error("Giving up on %s in %s after %d attempts", key, channel_id, attempts)
        else:
            status = "sent" if posted else "pending"
        db.execute(
            "UPDATE deliveries SET status = ?, attempts = ?, next_ms = ? "
            "WHERE key = ? AND channel_id = ?",
            (status, attempts, _now_ms() + 60_000 * 2 ** attempts, key, channel_id),
        )


def _finish(db: sqlite3.Connection, key: str) -> None:
    db.execute("UPDATE pending_announcements SET finished_ms = ?, payload = NULL WHERE key = ?",
               (_now_ms(), key))


def finish(key: str) -> None:
    """Mark a post as needing no more work and drop its saved match data."""
    with _database() as db:
        _finish(db, key)


def finish_if_complete(key: str) -> None:
    """Finish a post once every channel has a final status."""
    with _database() as db:
        rows = db.execute("SELECT status FROM deliveries WHERE key = ?", (key,)).fetchall()
        if rows and all(row["status"] not in OPEN_STATUSES for row in rows):
            _finish(db, key)

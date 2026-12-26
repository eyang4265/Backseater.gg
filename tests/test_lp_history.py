"""LP history schema, arithmetic, retention, and timezone windows."""

import unittest
from datetime import datetime
from zoneinfo import ZoneInfo

from bot_app import daily_summary
from bot_app.store import Account, save_accounts, save_tracker_state, write_json
from tests.support import temporary_state

from bot_app.lp_history import (
    SESSION_GAP_SECONDS,
    recent_standings,
    ranked_match_lp_changes,
    tft_match_lp_changes,
    summarize,
    summary_text,
)
from bot_app.queues import FLEX_QUEUE_ID, SOLO_QUEUE_ID
from bot_app.ranks import RankSnapshot
from bot_app.store import PlayerState


class MatchDeltaLookupTests(unittest.TestCase):
    def test_tracker_precedence_teammates_and_legacy_journal_are_player_specific(self):
        games = ["one", "two", "batch", "old"]
        history = PlayerState(history={SOLO_QUEUE_ID: [
            {"m": "one", "d": 0}, {"s": "batch", "m": None, "d": None},
        ]})
        with temporary_state():
            save_accounts({"1": Account("1", "league", "NA1", "One#NA1")})
            save_tracker_state({"1": history, "teammate:league": PlayerState(
                history={SOLO_QUEUE_ID: [{"m": "two", "d": -15}], FLEX_QUEUE_ID: [{"m": "flex", "d": 7}]})})
            events = {
                "lol:one": {"players": [{"puuid": "league", "lp": 10}]},
                "lol:batch": {"players": [{"puuid": "league", "lp": 99}]},
                "lol:old": {"players": [{"puuid": "other", "lp": 20}, {"puuid": "league", "lp": -9}]},
                "tft:old": {"players": [{"puuid": "tft", "lp": 35}]},
            }
            write_json(daily_summary.STATE_PATH, {"channels": {"1": {"events": events}}})
            self.assertEqual(ranked_match_lp_changes("league", games + ["flex"]),
                             {"one": 0, "two": -15, "old": -9, "flex": 7})
            self.assertEqual(tft_match_lp_changes("tft", games), {"old": 35})
            self.assertEqual(tft_match_lp_changes("league", games), {})


class LpHistoryTests(unittest.TestCase):
    def test_summary_omits_unattributed_count(self) -> None:
        """Keep resync bookkeeping out of the user-facing LP summary."""
        summary = summarize([{"t": 1, "d": None}])
        self.assertNotIn("Unattributed games/resyncs", summary_text(summary))

    def test_promotion_delta_and_resync(self) -> None:
        """Verify that promotion delta and resync."""
        state = PlayerState(ranks={SOLO_QUEUE_ID: RankSnapshot("GOLD", "I", 90, 10, 8)})
        state.record_rank(
            SOLO_QUEUE_ID,
            RankSnapshot("PLATINUM", "IV", 12, 11, 8),
            match_id="m1",
            won=True,
            timestamp=100,
        )
        state.record_rank(
            SOLO_QUEUE_ID,
            RankSnapshot("PLATINUM", "IV", 30, 12, 9),
            match_id="m2",
            won=None,
            attributable=False,
            timestamp=200,
        )
        self.assertEqual(state.history[SOLO_QUEUE_ID][0]["d"], 22)
        self.assertIsNone(state.history[SOLO_QUEUE_ID][1]["d"])

    def test_history_retains_all_points_and_legacy_round_trip(self) -> None:
        """Verify history beyond 500 points survives a round trip."""
        state = PlayerState.from_json({"matches": ["m"], "solo": None, "flex": None})
        for index in range(510):
            state.record_rank(
                SOLO_QUEUE_ID,
                RankSnapshot("IRON", "IV", index),
                match_id=str(index),
                won=True,
                timestamp=index,
            )
        loaded = PlayerState.from_json(state.to_json())
        self.assertEqual(len(loaded.history[SOLO_QUEUE_ID]), 510)
        self.assertEqual(loaded.history[SOLO_QUEUE_ID][0]["m"], "0")

    def test_season_reset_has_null_delta(self) -> None:
        """Verify that season reset has null delta."""
        state = PlayerState(
            ranks={SOLO_QUEUE_ID: RankSnapshot("DIAMOND", "I", 50, 100, 80)}
        )
        state.record_rank(
            SOLO_QUEUE_ID,
            RankSnapshot("EMERALD", "IV", 0, 1, 0),
            match_id="placement",
            won=True,
        )
        self.assertIsNone(state.history[SOLO_QUEUE_ID][-1]["d"])

    def test_first_rank_after_an_unranked_snapshot_is_marked_as_a_placement(self) -> None:
        """Only a saved unranked standing right before the game shows a placement."""
        rank = RankSnapshot("GOLD", "II", 10, 3, 2)
        for before, match_id, attributable, placed in (
            (RankSnapshot(), "m", True, True), (None, "m", True, False), (RankSnapshot(), None, True, False),
            (RankSnapshot(), "m", False, False), (RankSnapshot("GOLD", "III", 90, 2, 2), "m", True, False),
        ):
            state = PlayerState(ranks={SOLO_QUEUE_ID: before})
            state.record_rank(SOLO_QUEUE_ID, rank, match_id=match_id, won=True, attributable=attributable)
            loaded = PlayerState.from_json(state.to_json()).history[SOLO_QUEUE_ID][0]
            self.assertEqual(loaded.get("placed", False), placed)

    def test_local_midnight_boundary(self) -> None:
        """Verify that local midnight boundary."""
        zone = ZoneInfo("America/Los_Angeles")
        now = datetime(2026, 8, 14, 12, tzinfo=zone)
        midnight = now.replace(hour=0).timestamp()
        state = PlayerState(
            history={
                SOLO_QUEUE_ID: [
                    {"t": midnight - SESSION_GAP_SECONDS - 1, "v": 1500, "d": 99},
                    {"t": midnight, "v": 1500, "d": 12, "w": True},
                ]
            }
        )
        entries = recent_standings(state.history[SOLO_QUEUE_ID], 1, now=now)
        self.assertEqual(len(entries), 1)
        self.assertEqual(summarize(entries).net, 12)

    def test_multiple_local_days_start_at_earliest_midnight(self) -> None:
        """Include today plus the requested number of preceding calendar days."""
        zone = ZoneInfo("America/Los_Angeles")
        now = datetime(2026, 8, 14, 12, tzinfo=zone)
        first_midnight = datetime(2026, 8, 12, tzinfo=zone).timestamp()
        state = PlayerState(
            history={
                SOLO_QUEUE_ID: [
                    {"t": first_midnight - SESSION_GAP_SECONDS - 1, "v": 1500, "d": 99},
                    {"t": first_midnight, "v": 1500, "d": 10, "w": True},
                    {
                        "t": datetime(2026, 8, 13, 8, tzinfo=zone).timestamp(),
                        "v": 1500,
                        "d": -8,
                        "w": False,
                    },
                    {
                        "t": datetime(2026, 8, 14, 11, tzinfo=zone).timestamp(),
                        "v": 1500,
                        "d": 12,
                        "w": True,
                    },
                ]
            }
        )

        entries = recent_standings(state.history[SOLO_QUEUE_ID], 3, now=now)

        self.assertEqual(len(entries), 3)
        self.assertEqual(summarize(entries).net, 14)

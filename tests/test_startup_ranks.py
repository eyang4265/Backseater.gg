"""Startup may move a saved rank only when no game's LP could be lost."""

import copy
import time
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch

from bot_app import tracker_league, tracker_ranks
from bot_app.queues import FLEX_QUEUE_ID, SOLO_QUEUE_ID
from bot_app.ranks import RankSnapshot
from bot_app.riot import RiotAPIError
from bot_app.store import (
    Account, PlayerState, load_tracker_state, remember_processed_match_ids, save_accounts,
    save_live_game_state, save_tracker_state,
)
from tests.support import temporary_state

NOW = int(datetime(2026, 12, 20, tzinfo=timezone.utc).timestamp())


def rank(lp, wins=50, losses=40, *, tier="DIAMOND", at=NOW):
    """A Diamond IV standing."""
    return RankSnapshot(tier, "IV", lp, wins, losses, at)


class StartupRankTests(unittest.TestCase):
    def setUp(self):
        """One tracked account with a saved Solo and Flex rank and one recorded game."""
        state = temporary_state()
        state.__enter__()
        self.addCleanup(state.__exit__, None, None, None)
        save_accounts({"1": Account("1", "p1", "NA1", "One#NA1")})
        self.before = PlayerState(
            ranks={SOLO_QUEUE_ID: rank(60, at=NOW - 86400 * 40), FLEX_QUEUE_ID: rank(10, 5, 5, at=NOW - 86400)},
            history={SOLO_QUEUE_ID: [{"t": NOW - 86400 * 40, "v": 2460, "d": 20, "m": "NA1_1", "w": True}]})
        save_tracker_state({"1": self.before})
        remember_processed_match_ids({"NA1_1", "NA1_2"})
        self.saved = {number: {"info": {"gameDuration": 1800, "participants": [{"puuid": "p1"}]}}
                      for number in ("NA1_1", "NA1_2")}
        self.listed = Mock(return_value=["NA1_2", "NA1_1"])

    def start(self, solo=None, flex=None):
        """Run the startup refresh and return the saved state."""
        fetched = {SOLO_QUEUE_ID: solo or rank(60), FLEX_QUEUE_ID: flex or rank(10, 5, 5)}
        with patch.object(tracker_ranks, "fetch_ranks", return_value=fetched), \
                patch.object(tracker_ranks, "get_client", return_value=SimpleNamespace(match_ids=self.listed)), \
                patch.object(tracker_ranks, "get_match_cache", return_value=self.saved):
            self.assertEqual(tracker_ranks.update_all_rank_snapshots(), (1, 0))
        after = load_tracker_state()["1"]
        self.assertEqual(after.history, self.before.history)
        return after.ranks

    def unchanged(self, **fetched):
        """The saved ranks must stay exactly as they were."""
        self.assertEqual(self.start(**fetched), self.before.ranks)

    def test_decay_is_followed_without_a_history_entry(self):
        """Each queue is judged alone, and one request covers both."""
        ranks = self.start(solo=rank(10), flex=rank(30, 6, 5))
        self.assertEqual(ranks[SOLO_QUEUE_ID], rank(10))
        self.assertEqual(ranks[FLEX_QUEUE_ID], self.before.ranks[FLEX_QUEUE_ID])
        self.listed.assert_called_once()

    def test_an_unmoved_rank_costs_no_request(self):
        """Nearly every account at a normal start."""
        self.unchanged()
        self.listed.assert_not_called()

    def test_a_counted_game_keeps_the_rank(self):
        """It may be unprocessed, or processed while its LP was still pending."""
        for after in (rank(80, 51, 40), rank(42, 50, 41), rank(60, 51, 41)):
            with self.subTest(after=after):
                self.unchanged(solo=after)
        self.listed.assert_not_called()

    def test_an_unprocessed_game_keeps_the_rank(self):
        """A game can end around the fetch, and a remake can cost LP but no loss."""
        self.listed.return_value = ["NA1_3", "NA1_2", "NA1_1"]
        self.unchanged(solo=rank(55))

    def test_a_recent_remake_or_an_unsaved_game_keeps_the_rank(self):
        """A remake's LP can arrive after the game was handled, with no new loss."""
        self.saved["NA1_2"] = {"info": {"gameDuration": 180, "participants": [
            {"puuid": "p1", "gameEndedInEarlySurrender": True}]}}
        self.unchanged(solo=rank(55))
        del self.saved["NA1_2"]
        self.unchanged(solo=rank(55))

    def test_a_game_played_before_the_start_keeps_its_own_lp(self):
        """The poller handles it after the start, against the rank from before it."""
        self.listed.return_value = ["NA1_3", "NA1_2", "NA1_1"]
        self.start(solo=rank(82, 51, 40))
        state = load_tracker_state()["1"]
        state.record_rank(SOLO_QUEUE_ID, rank(82, 51, 40), match_id="NA1_3", won=True, timestamp=NOW)
        self.assertEqual(state.history[SOLO_QUEUE_ID][-1]["d"], 22)
        self.assertEqual(len(state.history[SOLO_QUEUE_ID]), 2)

    def test_the_games_are_listed_after_the_rank(self):
        """A game that is in the rank can then also be in the list."""
        order = []
        self.listed.side_effect = lambda *_a: order.append("games") or ["NA1_1"]
        real = tracker_ranks.fetch_all_rank_snapshots
        with patch.object(tracker_ranks, "fetch_all_rank_snapshots",
                          side_effect=lambda: (real(), order.append("ranks"))[0]):
            self.start(solo=rank(10))
        self.assertEqual(order, ["ranks", "games"])

    def test_a_failed_or_empty_list_keeps_the_rank(self):
        """Neither proves anything."""
        self.listed.return_value = []
        self.unchanged(solo=rank(10))
        self.listed.side_effect = RiotAPIError("busy")
        self.unchanged(solo=rank(10))

    def test_a_running_or_unfinished_lobby_keeps_the_rank(self):
        """Its result has not been handled yet."""
        save_live_game_state({"1": "NA1:9"})
        self.unchanged(solo=rank(10))
        self.listed.assert_not_called()

    def test_a_season_reset_keeps_the_rank(self):
        """Also when the new season happens to show the same record."""
        self.unchanged(solo=RankSnapshot(updated_at=NOW))
        later = int(datetime(2027, 1, 10, tzinfo=timezone.utc).timestamp())
        self.unchanged(solo=rank(10, at=later))
        self.listed.assert_not_called()

    def test_a_rank_without_a_date_is_kept(self):
        """Its season is unknown."""
        self.before.ranks[SOLO_QUEUE_ID] = rank(60, at=None)
        save_tracker_state({"1": self.before})
        self.unchanged(solo=rank(10))

    def test_a_failed_rank_fetch_keeps_the_rank(self):
        """The account is only counted as failed."""
        with patch.object(tracker_ranks, "fetch_ranks", return_value=None):
            self.assertEqual(tracker_ranks.update_all_rank_snapshots(), (0, 1))
        self.assertEqual(load_tracker_state()["1"], self.before)

    def test_the_next_game_gets_only_its_own_lp(self):
        """Decay no longer hides inside the next win, whichever start came first."""
        for restart, delta in ((False, -30), (True, 20)):
            with self.subTest(restart=restart):
                save_tracker_state({"1": copy.deepcopy(self.before)})
                if restart:
                    self.start(solo=rank(10))
                state = load_tracker_state()["1"]
                state.record_rank(SOLO_QUEUE_ID, rank(30, 51, 40), match_id="NA1_3", won=True, timestamp=NOW)
                self.assertEqual(state.history[SOLO_QUEUE_ID][-1]["d"], delta)

    def test_the_match_poller_waits_for_the_refresh(self):
        """Both hold the League state lock, so neither saves over the other."""
        import threading
        order, inside = [], threading.Event()

        def slow_list(*_args):
            """Let the poller try to start while the refresh is still deciding."""
            inside.set()
            time.sleep(0.1)
            order.append("refresh")
            return ["NA1_1"]

        def poll():
            """Start a poll in the middle of the refresh."""
            inside.wait(5)
            with patch.object(tracker_league, "_poll_accounts", side_effect=lambda *_a: order.append("poll") or []):
                tracker_league.collect_new_matches()
        self.listed.side_effect = slow_list
        thread = threading.Thread(target=poll)
        thread.start()
        ranks = self.start(solo=rank(10))
        thread.join(5)
        self.assertEqual(order, ["refresh", "poll"])
        self.assertEqual(ranks[SOLO_QUEUE_ID], rank(10))


if __name__ == "__main__":
    unittest.main()

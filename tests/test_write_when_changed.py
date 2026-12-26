"""Quiet polls leave saved files alone; real changes are still saved."""

import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from bot_app import daily_summary as daily, store, tracker

from tests.support import patch_all, temporary_state


class WriteWhenChangedTests(unittest.TestCase):
    def test_recap_poll_saves_new_channels_once(self):
        now = datetime(2026, 12, 24, 20, tzinfo=timezone.utc)
        with temporary_state(), patch.object(daily, "write_json", wraps=daily.write_json) as write:
            def poll(channels, minutes):
                moment = now + timedelta(minutes=minutes)
                return daily._load_due(channels, moment, *daily.completed_window(moment))

            poll({1}, 0)
            started = daily.read_json(daily.STATE_PATH, {})["started_ms"]
            self.assertEqual(write.call_count, 1)
            poll({1}, 1)
            self.assertEqual(write.call_count, 1)
            poll({1, 2}, 2)
            self.assertEqual(write.call_count, 2)
            state = daily.read_json(daily.STATE_PATH, {})
            self.assertEqual(state["started_ms"], started)
            self.assertEqual(set(state["channels"]), {"1", "2"})

    def test_an_unsent_day_is_still_due_on_every_poll(self):
        first = datetime(2026, 12, 24, 20, tzinfo=timezone.utc)
        later = first + timedelta(days=1)
        with temporary_state():
            daily._load_due({1}, first, *daily.completed_window(first))
            for _ in range(2):
                self.assertEqual(len(daily._load_due({1}, later, *daily.completed_window(later))), 1)

    def test_quiet_match_poll_does_not_rewrite_the_ledger(self):
        with temporary_state(), patch_all("get_client", ("tracker_league", "tracker_tft")):
            store.remember_processed_match_ids(["NA1_1"])
            with patch("bot_app.tracker_league.remember_processed_match_ids") as remember:
                tracker.collect_new_matches()
            remember.assert_not_called()

    def test_old_per_player_ids_reach_the_ledger_before_they_are_cleared(self):
        with temporary_state(), patch_all("get_client", ("tracker_league", "tracker_tft")):
            store.remember_processed_match_ids(["NA1_1"])
            store.save_tracker_state({"1": store.PlayerState(matches=["NA1_2"])})
            tracker.collect_new_matches()
            self.assertEqual(store.load_processed_match_ids(), {"NA1_1", "NA1_2"})
            self.assertEqual(store.load_tracker_state()["1"].matches, [])


if __name__ == "__main__":
    unittest.main()

"""After time off, old games are remembered without being posted."""

import time
import unittest
from unittest.mock import Mock, patch

from bot_app import catch_up
from bot_app.store import Account, PlayerState, load_processed_match_ids
from bot_app.tracker_league import collect_new_matches

from tests.support import patch_all, temporary_state

_LEAGUE = ("tracker_ranks", "tracker_league")


def game(match_id, ended_ms):
    return {"metadata": {"matchId": match_id}, "info": {
        "queueId": 420, "platformId": "NA1", "gameDuration": 1800,
        "gameEndTimestamp": ended_ms,
        "participants": [{"puuid": "p1", "teamId": 100, "win": True, "championName": "Jinx"}]}}


class CatchUpTests(unittest.TestCase):
    def setUp(self):
        state = temporary_state()
        state.__enter__()
        self.addCleanup(state.__exit__, None, None, None)
        self.now_ms = int(time.time() * 1000)

    def collect(self, games):
        state = {"1": PlayerState()}
        client = Mock()
        client.match_ids.return_value = [g["metadata"]["matchId"] for g in reversed(games)]
        client.match.side_effect = lambda match_id, server: next(
            g for g in games if g["metadata"]["matchId"] == match_id)
        with (
            patch_all("load_accounts", _LEAGUE, return_value={"1": Account("1", "p1", "NA1", "One#NA1")}),
            patch_all("load_tracker_state", _LEAGUE, return_value=state),
            patch_all("save_tracker_state", _LEAGUE),
            patch_all("get_client", ("tracker_league", "tracker_tft"), return_value=client),
            patch_all("fetch_ranks", _LEAGUE, return_value=None),
            patch("bot_app.tracker_league.format_match", lambda match, *args, **kwargs: Mock(match=match)),
            patch("bot_app.deliveries.queue"),
        ):
            return [a.match["metadata"]["matchId"] for a in collect_new_matches()]

    def test_nothing_changes_unless_asked(self):
        self.assertEqual(catch_up.cutoff_ms(), 0)
        self.assertEqual(self.collect([game("NA1_1", self.now_ms - 7200000)]), ["NA1_1"])

    def test_old_games_are_remembered_and_recent_ones_posted(self):
        catch_up.PATH.write_text("{}")
        posted = self.collect([game("NA1_1", self.now_ms - 7200000), game("NA1_2", self.now_ms - 60000)])
        self.assertEqual(posted, ["NA1_2"])
        self.assertEqual(load_processed_match_ids(), {"NA1_1", "NA1_2"})

    def test_cutoff_is_fixed_at_the_first_check(self):
        catch_up.PATH.write_text("{}")
        first = catch_up.cutoff_ms()
        self.assertLess(first, self.now_ms)
        self.assertEqual(catch_up.cutoff_ms(), first)


if __name__ == "__main__":
    unittest.main()

"""The shared history loader pages, removes repeats, and reports partial results."""

import unittest
from unittest.mock import Mock, patch

from bot_app.match_history import HistoryStatus, every_match, history_pages
from bot_app.riot import RiotAPIError


class HistoryPagesTests(unittest.TestCase):
    def pages(self, *answers, **window):
        client = Mock()
        client.match_ids.side_effect = answers
        status = HistoryStatus()
        with patch("bot_app.match_history.PAGE_SIZE", 2):
            pages = list(history_pages(client, "p", "NA1", status, **window))
        return pages, status, client

    def test_stops_at_a_short_page_and_passes_the_window(self):
        pages, status, client = self.pages(["a", "b"], ["c"], start_time=1, end_time=2)
        self.assertEqual(pages, [["a", "b"], ["c"]])
        self.assertFalse(status.incomplete)
        client.match_ids.assert_called_with("p", "NA1", start=2, count=2, start_time=1, end_time=2)

    def test_new_match_shifting_the_pages_is_listed_once(self):
        pages, status, client = self.pages(["a", "b"], ["b", "c"], [])
        self.assertEqual(pages, [["a", "b"], ["c"]])
        self.assertEqual([call.kwargs["start"] for call in client.match_ids.call_args_list], [0, 2, 4])
        self.assertFalse(status.incomplete)

    def test_repeated_page_and_error_keep_earlier_pages(self):
        pages, status, _client = self.pages(["a", "b"], ["b", "a"])
        self.assertEqual((pages, status.repeated, status.incomplete), ([["a", "b"]], True, True))
        error = RiotAPIError("down")
        pages, status, _client = self.pages(["a", "b"], error)
        self.assertEqual((pages, status.error, status.incomplete), ([["a", "b"]], error, True))


class EveryMatchTests(unittest.TestCase):
    """Reports over a whole year: no game cap, saved games first, honest failures."""

    def load(self, listed, *, saved=(), broken=(), error=None):
        def ids(_puuid, _server, *, start, count):
            if error and start >= error:
                raise RiotAPIError("down")
            return listed[start:start + count]

        def match(match_id, _server):
            if match_id in broken:
                raise RiotAPIError("missing")
            return {"id": match_id, "info": {"gameVersion": "15.24" if match_id.startswith("old") else "16.1"}}

        status, seen = HistoryStatus(), []
        client = Mock(match_ids=ids, match=Mock(side_effect=match))
        found = [m["id"] for m in every_match(
            client, "p", "NA1", status, saved=saved, progress=lambda *step: seen.append(step))]
        self.assertEqual(client.match.call_count, len({*saved, *listed[:error]}))
        return found, status, seen

    def test_more_than_a_hundred_games_each_once_with_progress(self):
        listed = [str(n) for n in range(250)]
        found, status, seen = self.load(listed, saved=["249", "unlisted"])
        self.assertCountEqual(found, [*listed, "unlisted"])
        self.assertEqual(found[:2], ["249", "unlisted"])
        self.assertEqual((seen[0], seen[-1], status.partial), ((1, 251), (251, 251), False))

    def test_dropped_patches_are_skipped_without_being_failures(self):
        found, status, _ = self.load(["1", "old2"])
        self.assertEqual((found, status.partial), (["1"], False))

    def test_a_missing_match_or_page_makes_it_partial(self):
        found, status, seen = self.load(["1", "2"], broken={"1"})
        self.assertEqual((found, status.unavailable, status.incomplete, status.partial, seen[-1]),
                         (["2"], 1, False, True, (2, 2)))
        found, status, _ = self.load([str(n) for n in range(150)], saved=["s"], error=100)
        self.assertEqual((len(found), status.partial), (101, True))


if __name__ == "__main__":
    unittest.main()

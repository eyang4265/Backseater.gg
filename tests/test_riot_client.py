"""Riot client cache policy."""

import logging
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Event, Lock
from unittest.mock import Mock, patch

import requests

from bot_app.history import MATCH_LIST_START
from bot_app.request_priority import RequestPriority, background_requests
from bot_app.riot import RiotAPIError, RiotClient, RiotUnavailableError, TTLCache, find_puuid


class TTLCacheTests(unittest.TestCase):
    def test_none_is_not_cached(self) -> None:
        """Verify that none is not cached."""
        calls = 0

        def produce():
            """Produce the value used by this test."""
            nonlocal calls
            calls += 1
            return None

        cache = TTLCache(60)
        cache.get_or_set("key", produce)
        cache.get_or_set("key", produce)
        self.assertEqual(calls, 2)

    def test_concurrent_misses_are_coalesced(self) -> None:
        """Only one producer runs while other callers wait for the same key."""
        calls = 0
        calls_lock = Lock()
        started = Event()
        release = Event()

        def produce():
            nonlocal calls
            with calls_lock:
                calls += 1
            started.set()
            release.wait(timeout=2)
            return "value"

        cache = TTLCache(60)
        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = [pool.submit(cache.get_or_set, "key", produce) for _ in range(4)]
            self.assertTrue(started.wait(timeout=2))
            release.set()
            self.assertEqual([future.result() for future in futures], ["value"] * 4)
        self.assertEqual(calls, 1)


class CachePriorityTests(unittest.TestCase):
    def test_an_interaction_does_not_wait_for_a_background_producer(self) -> None:
        cache = TTLCache(60)
        started, release = Event(), Event()

        def slow():
            started.set()
            release.wait(timeout=5)
            return "background"

        def scan():
            with background_requests():
                return cache.get_or_set("key", slow)

        with ThreadPoolExecutor(max_workers=2) as pool:
            background = pool.submit(scan)
            self.assertTrue(started.wait(timeout=2))
            try:
                command = pool.submit(cache.get_or_set, "key", lambda: "command")
                self.assertEqual(command.result(timeout=2), "command")
            finally:
                release.set()
            self.assertEqual(background.result(timeout=2), "background")
        self.assertEqual(cache._pending, {})


def _client(responses, *, retries=2) -> RiotClient:
    """A client with real limiters and a scripted transport."""
    client = object.__new__(RiotClient)
    client._api_key = "league-key"
    client._tft_api_key = "tft-key"
    client._max_retries = retries
    client._timeout = 1
    client._limiters = {}
    client._limiters_lock = Lock()
    client._limiter_options = {"limits": ((20, 1.0), (100, 120.0))}
    client._session = Mock()
    client._session.get.side_effect = responses
    return client


def _response(status, headers=None, url="https://example.test"):
    return Mock(
        status_code=status, headers=headers or {}, url=url, json=Mock(return_value={"ok": 1})
    )


class RequestTests(unittest.TestCase):
    def test_match_timeline_is_cached_after_the_first_fetch(self) -> None:
        """Repeated chart/rating views do not re-fetch an immutable timeline."""
        client = object.__new__(RiotClient)
        client._timeline_cache = TTLCache(60)
        client._match_cache = Mock()
        client._match_cache.get_timeline.return_value = None
        client._get = Mock(return_value={"info": {"frames": []}})

        first = client.match_timeline("NA1_1", "NA1")
        second = client.match_timeline("NA1_1", "NA1")

        self.assertEqual(first, second)
        client._get.assert_called_once()
        client._match_cache.put_timeline.assert_called_once_with("NA1_1", first)

    def test_retry_budget_exhaustion_raises(self) -> None:
        """Verify that retry budget exhaustion raises."""
        client = _client(requests.ConnectionError("offline"))
        with patch("bot_app.riot.time.sleep"), self.assertRaisesRegex(
            RiotAPIError,
            r"GET https://americas\.api\.riotgames\.com/test failed after 2 attempts",
        ):
            client._get("americas", "/test")
        self.assertEqual(client._session.get.call_count, 2)

    def test_exhausted_retries_report_the_last_http_status(self) -> None:
        """A rate-limited request says so instead of claiming no attempt was made."""
        for status in (429, 503):
            with self.subTest(status=status), patch("bot_app.riot.time.sleep"):
                client = _client([_response(status, {"Retry-After": "1"})] * 2)
                with self.assertRaisesRegex(
                    RiotAPIError, f"failed after 2 attempts: HTTP {status}"
                ) as raised:
                    client._get("americas", "/test")
                self.assertEqual(raised.exception.status_code, status)

    def test_http_error_includes_the_full_request_url(self) -> None:
        """Operator-facing failures identify the exact Riot host and endpoint."""
        url = "https://americas.api.riotgames.com/lol/match/v5/matches/NA1_5642521571"
        client = _client([_response(404, url=url)])
        with self.assertRaises(RiotAPIError) as raised:
            client._get("americas", "/lol/match/v5/matches/NA1_5642521571")
        self.assertIn(f"GET {url} returned HTTP 404", str(raised.exception))

    def test_429_types_pause_the_right_requests(self) -> None:
        """Only application and method limits are shared with other callers."""
        path = "/lol/match/v5/matches/by-puuid/p1/ids"
        for kind, expected in (
            ("application", [((3.0,), {})]),
            ("method", [((3.0,), {"method": "lol/match/v5/matches/by-puuid/ids"})]),
            ("service", []),
            (None, []),
        ):
            headers = {"Retry-After": "3"}
            if kind:
                headers["X-Rate-Limit-Type"] = kind
            client = _client([_response(429, headers), _response(200)])
            limiter = client._limiter_for("americas")
            with self.subTest(kind=kind), patch.object(limiter, "pause") as pause, patch(
                "bot_app.riot.time.sleep"
            ) as sleep:
                self.assertEqual(client._get("americas", path), {"ok": 1})
                self.assertEqual([(c.args, c.kwargs) for c in pause.call_args_list], expected)
                self.assertEqual(sleep.call_count, 0 if expected else 1)

    def test_lower_limits_in_response_headers_reach_that_host_only(self) -> None:
        client = _client([_response(200, {"X-App-Rate-Limit": "5:1,50:120"})])
        with self.assertLogs("bot_app.rate_limit", "WARNING"):
            client._get("NA1", "/test")
        self.assertEqual(client._limiter_for("na1")._limits, {1.0: 5, 120.0: 50})
        self.assertEqual(client._limiter_for("americas")._limits, {1.0: 20, 120.0: 100})

    def test_requests_carry_the_callers_priority(self) -> None:
        client = _client([_response(200), _response(200)])
        with patch.object(client._limiter_for("na1"), "acquire") as acquire:
            client._get("na1", "/test")
            with background_requests():
                client._get("na1", "/test")
        self.assertEqual(
            [call.args[0] for call in acquire.call_args_list],
            [RequestPriority.INTERACTIVE, RequestPriority.BACKGROUND],
        )

    def test_tft_endpoints_use_match_and_spectator_v5_routes(self) -> None:
        """TFT history is regional while live games use the platform host."""
        client = object.__new__(RiotClient)
        client._tft_api_key = "tft-key"
        client._match_cache = None
        client._get = Mock(side_effect=[["NA1_1"], {"info": {}}, {"gameId": 1}])

        self.assertEqual(client.tft_match_ids("p1", "NA1"), ["NA1_1"])
        self.assertEqual(client.tft_match("NA1_1", "NA1"), {"info": {}})
        self.assertEqual(client.tft_active_game("p1", "NA1"), {"gameId": 1})

        calls = client._get.call_args_list
        self.assertEqual(calls[0].args[:2], ("americas", "/tft/match/v1/matches/by-puuid/p1/ids"))
        self.assertEqual(calls[1].args[:2], ("americas", "/tft/match/v1/matches/NA1_1"))
        self.assertEqual(calls[2].args[:2], ("NA1", "/lol/spectator/tft/v5/active-games/by-puuid/p1"))
        self.assertTrue(all(call.kwargs["api_key"] == "tft-key" for call in calls))

    def test_every_key_and_host_has_its_own_budget(self) -> None:
        """Riot counts each key separately in each region."""
        client = _client([])
        league = client._limiter_for("NA1")
        self.assertIs(client._limiter_for("na1", "league-key"), league)
        others = [
            client._limiter_for("americas"),
            client._limiter_for("euw1"),
            client._limiter_for("na1", "tft-key"),
            client._limiter_for("americas", "tft-key"),
        ]
        self.assertEqual(len({id(limiter) for limiter in [league, *others]}), 5)

    def test_one_key_configured_for_both_shares_a_single_budget(self) -> None:
        """Two settings holding the same key are still one real quota per host."""
        client = _client([])
        client._api_key = client._tft_api_key = "same-key"
        self.assertIs(client._limiter_for("na1", "same-key"), client._limiter_for("na1"))

    def test_tft_endpoints_never_fall_back_to_the_league_key(self) -> None:
        client = object.__new__(RiotClient)
        client._tft_api_key = ""
        client._api_key = "league-key"
        client._get = Mock()
        with self.assertRaisesRegex(RiotAPIError, "TFT_API_KEY"):
            client.tft_match_ids("tft-puuid", "NA1")
        client._get.assert_not_called()


class NameLookupTests(unittest.TestCase):
    """Only Riot saying an ID does not exist may read as "not found"."""

    def lookup(self, tag, answers):
        """Look a name up, with one canned Riot status or body per attempt."""
        responses = []
        for answer in answers:
            response = _response(answer if isinstance(answer, int) else 200)
            response.json.return_value = {"puuid": answer}
            responses.append(answer if isinstance(answer, Exception) else response)
        client = _client(responses, retries=1)
        with patch("bot_app.riot.time.sleep"), self.assertLogs("bot_app.riot", "WARNING") as logs:
            logging.getLogger("bot_app.riot").warning("keeps assertLogs satisfied")
            try:
                result = find_puuid(client, "blytea", tag, None)
            except RiotUnavailableError as error:
                self.assertEqual(str(error), "Riot is having trouble right now. Try again in a minute.")
                self.assertGreater(len(logs.output), 1)
                result = "trouble"
        return result, client._session.get.call_count

    def test_every_404_means_not_found(self) -> None:
        """Riot was reached each time and knows none of the IDs."""
        self.assertEqual(self.lookup(None, [404, 404, 404]), (None, 3))
        self.assertEqual(self.lookup("abc", [404, 404, 404]), (None, 3))

    def test_an_id_riot_calls_malformed_is_not_found(self) -> None:
        """HTTP 400 is about the typed ID, not about Riot's health."""
        self.assertEqual(self.lookup("a!", [400, 400, 400]), (None, 3))

    def test_outages_limits_and_key_problems_are_trouble(self) -> None:
        """None of these say anything about the player."""
        for failure in (429, 500, 503, 401, 403, requests.Timeout("slow"), requests.ConnectionError("down")):
            for tag, answers in ((None, [failure]), ("abc", [failure] * 3)):
                with self.subTest(failure=failure, tag=tag):
                    self.assertEqual(self.lookup(tag, answers)[0], "trouble")

    def test_a_later_tag_never_replaces_one_that_could_not_be_checked(self) -> None:
        """Another tag is another player, so the lookup stops at the failure."""
        self.assertEqual(self.lookup(None, [503, "someone-else"]), ("trouble", 1))
        self.assertEqual(self.lookup(None, [404, 503, "someone-else"]), ("trouble", 2))
        self.assertEqual(self.lookup(None, ["found"]), ("found", 1))

    def test_a_typed_tag_may_be_found_through_another_region(self) -> None:
        """Every region answers for the same Riot ID, so one success is enough."""
        self.assertEqual(self.lookup("abc", [503, "found"]), ("found", 2))
        self.assertEqual(self.lookup("abc", [503, 404, 404]), ("trouble", 3))


class MatchHistoryPageTests(unittest.TestCase):
    """History pages can be limited to a time window."""

    def test_time_bounds_are_optional(self) -> None:
        """Only supplied bounds reach Riot."""
        client = object.__new__(RiotClient)
        client._get = Mock(return_value=[])
        client.match_ids("p", "NA1")
        self.assertEqual(client._get.call_args.kwargs["params"],
                         {"start": 0, "count": 20, "startTime": MATCH_LIST_START})
        later = MATCH_LIST_START + 10
        client.match_ids("p", "NA1", start_time=later, end_time=later + 10)
        self.assertEqual(
            client._get.call_args.kwargs["params"],
            {"start": 0, "count": 20, "startTime": later, "endTime": later + 10},
        )

    def test_games_before_2026_are_never_listed(self) -> None:
        """An earlier start is raised, and a window that ends before it asks nothing."""
        client = object.__new__(RiotClient)
        client._get = Mock(return_value=[])
        client.match_ids("p", "NA1", start_time=10)
        self.assertEqual(client._get.call_args.kwargs["params"]["startTime"], MATCH_LIST_START)
        client._get.reset_mock()
        self.assertEqual(client.match_ids("p", "NA1", end_time=MATCH_LIST_START), [])
        client._get.assert_not_called()

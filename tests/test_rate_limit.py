"""Riot limiter windows, 429 pauses, queue order, and request priority."""

import asyncio
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from bot_app.rate_limit import RateLimiter, method_key, parse_limit_header
from bot_app.request_priority import (
    RequestPriority,
    background_requests,
    carry_priority,
    current_priority,
    run_background,
)

INTERACTIVE = RequestPriority.INTERACTIVE
BACKGROUND = RequestPriority.BACKGROUND


class LimiterTestCase(unittest.TestCase):
    """Drive the limiter with a simulated clock instead of real waiting."""

    def setUp(self) -> None:
        self.now = 1000.0
        clock = patch("bot_app.rate_limit.time.monotonic", side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)

    def limiter(self, limits=((20, 1.0), (100, 120.0)), **options) -> RateLimiter:
        limiter = RateLimiter(limits, **options)

        def wait(seconds):
            self.now += seconds

        limiter._wait = wait
        return limiter

    def send(self, limiter, count=1, priority=INTERACTIVE, **options) -> float:
        """Send requests and return how long they were held."""
        before = self.now
        for _ in range(count):
            limiter.acquire(priority, **options)
        return self.now - before


class WindowTests(LimiterTestCase):
    def test_sliding_window_waits_until_budget_expires(self) -> None:
        limiter = self.limiter(((2, 10.0),))
        self.assertEqual(self.send(limiter, 2), 0)
        self.assertAlmostEqual(self.send(limiter), 10.0, delta=0.1)

    def test_margin_lengthens_the_one_second_window(self) -> None:
        limiter = self.limiter(margin=0.25)
        self.assertEqual(self.send(limiter, 20), 0)
        self.assertGreaterEqual(self.send(limiter), 1.25)

    def test_two_minute_window_still_applies(self) -> None:
        limiter = self.limiter()
        self.assertLess(self.send(limiter, 100), 6)
        self.assertGreater(self.send(limiter), 110)

    def test_long_waits_are_logged_without_identifiers(self) -> None:
        limiter = self.limiter(((1, 10.0),), label="league na1")
        self.send(limiter)
        with self.assertLogs("bot_app.rate_limit", "INFO") as logs:
            self.send(limiter, method=method_key("/lol/league/v4/entries/by-puuid/SECRET"))
        self.assertIn("league na1 | interactive | lol/league/v4/entries/by-puuid", logs.output[0])
        self.assertNotIn("SECRET", logs.output[0])


class HeaderTests(LimiterTestCase):
    def test_lower_limits_are_adopted_and_logged_once(self) -> None:
        limiter = self.limiter()
        with self.assertLogs("bot_app.rate_limit", "WARNING") as logs:
            limiter.observe("10:1,50:120", None)
            limiter.observe("10:1,50:120", None)
        self.assertEqual(len(logs.output), 1)
        self.assertEqual(self.send(limiter, 10), 0)
        self.assertGreater(self.send(limiter), 0.9)

    def test_an_extra_window_is_enforced(self) -> None:
        limiter = self.limiter()
        with self.assertLogs("bot_app.rate_limit", "WARNING"):
            limiter.observe("20:1,100:120,5:600", None)
        self.send(limiter, 5)
        self.assertGreater(self.send(limiter), 590)

    def test_higher_limits_are_never_adopted(self) -> None:
        limiter = self.limiter()
        with self.assertLogs("bot_app.rate_limit", "WARNING"):
            limiter.observe("500:1,30000:120", None)
        self.send(limiter, 20)
        self.assertGreater(self.send(limiter), 0.9)

    def test_matching_and_malformed_headers_change_nothing(self) -> None:
        limiter = self.limiter()
        with self.assertNoLogsCompat():
            for value in ("20:1,100:120", "", None, "nonsense", "5:0", object()):
                limiter.observe(value, value if value != "20:1,100:120" else None)
        self.assertEqual(self.send(limiter, 20), 0)

    def assertNoLogsCompat(self):
        """``assertNoLogs`` for Python 3.9."""
        return patch("bot_app.rate_limit.LOGGER.warning", side_effect=AssertionError)

    def test_counts_from_before_a_restart_are_respected_then_forgotten(self) -> None:
        limiter = self.limiter()
        self.send(limiter)
        limiter.observe("20:1,100:120", "1:1,99:120")
        self.send(limiter)
        self.assertGreater(limiter._own_delay(limiter._enqueue(INTERACTIVE, "", self.now), self.now), 60)
        limiter.observe("20:1,100:120", "1:1,2:120")
        self.assertLessEqual(limiter._own_delay(limiter._waiting[0], self.now), 0)

    def test_parsing(self) -> None:
        self.assertEqual(parse_limit_header("20:1,100:120"), {1.0: 20, 120.0: 100})
        self.assertEqual(parse_limit_header("20"), {})


class PauseTests(LimiterTestCase):
    def test_application_pause_holds_every_method(self) -> None:
        limiter = self.limiter()
        limiter.pause(7)
        self.assertAlmostEqual(self.send(limiter, method="a"), 7, delta=0.1)

    def test_method_pause_holds_only_that_method(self) -> None:
        limiter = self.limiter()
        limiter.pause(7, method="a")
        self.assertEqual(self.send(limiter, method="b"), 0)
        self.assertAlmostEqual(self.send(limiter, method="a"), 7, delta=0.1)

    def test_a_paused_method_does_not_block_the_queue(self) -> None:
        limiter = self.limiter()
        limiter.pause(7, method="a")
        limiter._enqueue(INTERACTIVE, "a", self.now)
        other = limiter._enqueue(INTERACTIVE, "b", self.now)
        self.assertEqual(limiter._delay(other, self.now), 0)

    def test_method_keys_drop_identifiers(self) -> None:
        for path, expected in (
            ("/riot/account/v1/accounts/by-riot-id/name/tag", "riot/account/v1/accounts/by-riot-id"),
            ("/lol/match/v5/matches/by-puuid/abc/ids", "lol/match/v5/matches/by-puuid/ids"),
            ("/lol/match/v5/matches/NA1_123/timeline", "lol/match/v5/matches/timeline"),
            ("/lol/match/v5/matches/NA1_123", "lol/match/v5/matches"),
        ):
            with self.subTest(path=path):
                self.assertEqual(method_key(path), expected)


class PriorityTests(LimiterTestCase):
    def test_interactions_pass_waiting_background_work(self) -> None:
        limiter = self.limiter(((1, 10.0),))
        self.send(limiter)
        background = limiter._enqueue(BACKGROUND, "", self.now)
        first = limiter._enqueue(INTERACTIVE, "", self.now)
        second = limiter._enqueue(INTERACTIVE, "", self.now)
        self.now += 11
        self.assertEqual(limiter._delay(first, self.now), 0)
        self.assertGreater(limiter._delay(second, self.now), 0)
        self.assertGreater(limiter._delay(background, self.now), 0)

    def test_background_leaves_a_quarter_of_the_budget(self) -> None:
        limiter = self.limiter(((100, 120.0),))
        self.assertEqual(self.send(limiter, 75, BACKGROUND), 0)
        waiting = limiter._enqueue(BACKGROUND, "", self.now)
        self.assertGreater(limiter._delay(waiting, self.now), 100)
        self.assertEqual(self.send(limiter, 25), 0)

    def test_overdue_background_goes_first_but_keeps_its_share(self) -> None:
        limiter = self.limiter(((4, 60.0),), background_max_wait=30)
        self.send(limiter, 4)
        background = limiter._enqueue(BACKGROUND, "", self.now)
        self.now += 31
        command = limiter._enqueue(INTERACTIVE, "", self.now)
        self.now += 30
        self.assertEqual(limiter._delay(background, self.now), 0)
        self.assertGreater(limiter._delay(command, self.now), 0)
        limiter._sent.extend([(self.now, BACKGROUND)] * 3)
        self.assertGreater(limiter._delay(background, self.now), 0)
        self.assertEqual(limiter._delay(command, self.now), 0)

    def test_background_is_not_starved_by_constant_commands(self) -> None:
        limiter = self.limiter(((1, 10.0),), background_max_wait=30)
        self.send(limiter)
        background = limiter._enqueue(BACKGROUND, "", self.now)
        for _ in range(10):
            command = limiter._enqueue(INTERACTIVE, "", self.now)
            self.now += 10.1
            if limiter._delay(background, self.now) == 0:
                break
            self.assertEqual(limiter._delay(command, self.now), 0)
            limiter._sent.append((self.now, INTERACTIVE))
            limiter._waiting.remove(command)
        else:
            self.fail("background request never ran")
        self.assertLessEqual(self.now - 1000, 41)

    def test_an_interrupted_waiter_leaves_the_queue(self) -> None:
        limiter = self.limiter(((1, 10.0),))
        self.send(limiter)

        def interrupted(_seconds):
            raise KeyboardInterrupt

        working, limiter._wait = limiter._wait, interrupted
        with self.assertRaises(KeyboardInterrupt):
            limiter.acquire()
        self.assertEqual(limiter._waiting, [])
        limiter._wait = working
        self.assertAlmostEqual(self.send(limiter), 10, delta=0.1)


class ThreadedLimiterTests(unittest.TestCase):
    def test_real_threads_all_finish_within_the_limit(self) -> None:
        """Many callers drain through real condition waits without a stall."""
        limiter = RateLimiter(((5, 0.05),))
        with ThreadPoolExecutor(max_workers=8) as pool:
            futures = [
                pool.submit(limiter.acquire, BACKGROUND if index % 2 else INTERACTIVE)
                for index in range(24)
            ]
            for future in futures:
                future.result(timeout=10)
        self.assertEqual(limiter._waiting, [])


class PriorityContextTests(unittest.TestCase):
    def test_default_is_interactive_and_scope_is_restored(self) -> None:
        self.assertIs(current_priority(), INTERACTIVE)
        with background_requests():
            self.assertIs(current_priority(), BACKGROUND)
        self.assertIs(current_priority(), INTERACTIVE)

    def test_worker_threads_keep_the_callers_priority(self) -> None:
        with ThreadPoolExecutor(max_workers=1) as pool:
            with background_requests():
                inside = pool.submit(carry_priority(current_priority)).result()
            outside = pool.submit(carry_priority(current_priority)).result()
        self.assertEqual((inside, outside), (BACKGROUND, INTERACTIVE))

    def test_run_background_marks_only_its_own_work(self) -> None:
        async def scenario():
            name = await run_background(lambda: threading.current_thread().name)
            inside = await run_background(current_priority)
            return name, inside, current_priority()

        name, inside, after = asyncio.run(scenario())
        self.assertTrue(name.startswith("riot-scan"))
        self.assertEqual((inside, after), (BACKGROUND, INTERACTIVE))


if __name__ == "__main__":
    unittest.main()

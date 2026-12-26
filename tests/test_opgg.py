"""OP.GG role-list and game-length parsing tests."""

import threading
import unittest
from unittest.mock import patch

from bot_app import opgg
from bot_app.opgg import (
    ChampionTrend,
    OPGGError,
    fetch_champion_trends,
    opgg_trends_url,
    parse_game_length_win_rates,
    parse_role_champions,
    preload_champion_trends,
    trends_ready,
)


class OPGGStatsTests(unittest.TestCase):
    def test_parse_role_champions_and_game_length_rates(self) -> None:
        """Extract the selected role list and every game-length curve point."""
        role_html = (
            r'\"key\":\"jinx\",\"name\":\"Jinx\",\"image_url\":\"x\",'
            r'\"positionName\":\"ADC\" '
            r'\"key\":\"garen\",\"name\":\"Garen\",\"image_url\":\"x\",'
            r'\"positionName\":\"TOP\"'
        )
        self.assertEqual(parse_role_champions(role_html, "adc"), (("Jinx", "jinx"),))
        curve_html = (
            r'\"game_length\":0,\"rate\":52.34,\"average\":50,\"rank\":14,'
            r'\"game_length\":25,\"rate\":52.37,\"average\":50,\"rank\":10'
        )
        self.assertEqual(parse_game_length_win_rates(curve_html), {0: 52.34, 25: 52.37})

    def test_trends_url_has_role_and_english(self) -> None:
        """Keep the aggregate scan pointed at the matching OP.GG role list."""
        self.assertEqual(
            opgg_trends_url("support"),
            "https://op.gg/lol/champions?position=support&region=global&hl=en_US",
        )


class TrendsCacheTests(unittest.TestCase):
    """Saved scans, shared scans, and background loading."""

    def setUp(self) -> None:
        """Start empty, with a scan and a clock the test controls."""
        self.now = 1000.0
        self.scans = []
        self.error = None
        for patcher in (
            patch.dict(opgg._trend_cache, clear=True),
            patch.object(opgg, "_scan_champion_trends", side_effect=self.scan),
            patch.object(opgg.time, "monotonic", side_effect=lambda: self.now),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def scan(self, role):
        """Count a scan; its win rate is its number."""
        self.scans.append(role)
        if self.error:
            raise self.error
        return {0: (ChampionTrend("Ahri", "ahri", float(len(self.scans))),)}

    def rate(self, role="mid"):
        """The win rate a caller sees."""
        return fetch_champion_trends(role)[0][0].win_rate

    def finish_background(self) -> None:
        """Wait for background loads."""
        for thread in threading.enumerate():
            if thread.name == "opgg-preload":
                thread.join(5)

    def test_fresh_then_old_then_expired(self) -> None:
        """An old scan is shown at once while it is replaced; an expired one is not."""
        self.assertFalse(trends_ready("mid"))
        self.assertEqual([self.rate(), self.rate()], [1.0, 1.0])
        self.now += opgg._FRESH_SECONDS
        self.assertTrue(trends_ready("mid"))
        self.assertEqual(self.rate(), 1.0)
        self.finish_background()
        self.assertEqual((self.rate(), len(self.scans)), (2.0, 2))
        self.now += opgg._MAX_AGE_SECONDS
        self.assertFalse(trends_ready("mid"))
        self.assertEqual(self.rate(), 3.0)

    def test_failures_are_never_saved(self) -> None:
        """A failed refresh keeps the old scan; a failed first scan is tried again."""
        self.error = OPGGError("down")
        preload_champion_trends(("top", "mid"))
        self.finish_background()
        self.assertEqual(self.scans, ["top", "mid"])
        self.assertFalse(trends_ready("mid"))
        with self.assertRaises(OPGGError):
            self.rate()
        self.error = None
        first = self.rate()
        self.now += opgg._FRESH_SECONDS
        self.error = OPGGError("down")
        self.assertEqual(self.rate(), first)
        self.finish_background()
        self.assertEqual(self.rate(), first)
        self.finish_background()
        self.assertEqual(opgg._preloading, set())

    def test_preload_skips_fresh_and_queued_roles(self) -> None:
        """Only missing roles are scanned, once each."""
        self.rate("top")
        release = threading.Event()
        with patch.object(opgg, "_load_trends", side_effect=lambda role: release.wait(5)):
            thread = preload_champion_trends(("top", "jungle", "mid"))
            self.assertIsNone(preload_champion_trends(("mid", "jungle", "top")))
            release.set()
            thread.join(5)
            self.assertEqual(
                [call.args[0] for call in opgg._load_trends.call_args_list], ["jungle", "mid"]
            )

    def test_a_pick_joins_a_running_load_and_passes_queued_ones(self) -> None:
        """The role being loaded is shared; a role behind it starts right away."""
        started, release = threading.Event(), threading.Event()

        def scan(role):
            self.scans.append(role)
            if role == "jungle":
                started.set()
                release.wait(5)
            return {0: (ChampionTrend("Ahri", "ahri", 1.0),)}

        opgg._scan_champion_trends.side_effect = scan
        thread = preload_champion_trends(("jungle", "mid", "adc"))
        started.wait(5)
        self.rate("adc")
        self.assertEqual(self.scans, ["jungle", "adc"])
        joined = [threading.Thread(target=self.rate, args=("jungle",)) for _ in range(2)]
        for item in joined:
            item.start()
        release.set()
        for item in (thread, *joined):
            item.join(5)
        self.assertEqual(self.scans, ["jungle", "adc", "mid"])


if __name__ == "__main__":
    unittest.main()

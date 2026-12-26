"""League games from before patch 26.1 (gameVersion 16.1) are neither saved nor counted."""

import asyncio
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from bot_app.commands import champ_builds, champ_roles, matchup_report, winrate
from bot_app.commands.player import match_history
from bot_app.history import is_from_dropped_patch
from bot_app.match_cache import MatchCache
from bot_app.players import Target
from bot_app.riot import RiotClient

VERSIONS = {"NA1_1": "15.24.732.64", "NA1_2": "16.1.737.4870", "NA1_3": "17.1.1.1", "NA1_4": None}
KEPT = ["NA1_2", "NA1_3", "NA1_4"]


def game(match_id):
    row = {"puuid": "p", "championName": "Ashe", "teamId": 100, "win": True, "teamPosition": "BOTTOM", "item0": 3006}
    foe = {**row, "puuid": "q", "championName": "Jinx", "teamId": 200, "win": False}
    return {"metadata": {"matchId": match_id}, "info": {
        "gameVersion": VERSIONS[match_id], "queueId": 420, "gameDuration": 1800, "mapId": 11,
        "gameEndTimestamp": 1767700000000, "participants": [row, foe]}}


class DroppedPatchTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.cache = MatchCache(Path(folder.name) / "m.sqlite")
        self.addCleanup(self.cache.close)
        self.client = object.__new__(RiotClient)
        self.client._match_cache = self.cache
        self.client._get = Mock(side_effect=self.answer)

    def answer(self, _route, path, params=None, **_):
        return list(VERSIONS) if path.endswith("/ids") else game(path.rsplit("/", 1)[1])

    def test_only_a_known_older_version_is_dropped(self):
        for version, dropped in (("14.24.1", True), ("15.24.732.64", True), ("16.1.1", False), ("16.24.846.9498", False),
                                 ("17.1", False), ("26.1", False), (None, False), ("", False), ("beta", False)):
            with self.subTest(version=version):
                self.assertIs(is_from_dropped_patch({"info": {"gameVersion": version}}), dropped)
        self.assertFalse(is_from_dropped_patch({}))

    def test_the_cache_refuses_only_older_games(self):
        self.assertEqual([i for i in VERSIONS if self.cache.put(i, "NA1", game(i))], KEPT)
        self.assertCountEqual(self.cache.recent_match_ids("p"), KEPT)

    def test_reports_leave_older_games_out_without_calling_them_failures(self):
        with patch.object(champ_builds, "get_match_cache", return_value=self.cache), \
                patch.object(champ_builds, "get_client", return_value=self.client), \
                patch.object(champ_builds.ddragon, "item_metadata", return_value={}):
            self.assertEqual(champ_builds._load_report("p", "NA1", "Ashe", "All Games").games, 3)
        with patch.object(matchup_report, "get_match_cache", return_value=Mock(player_match_payloads=lambda _: [])), \
                patch.object(matchup_report, "get_client", return_value=self.client):
            loaded = matchup_report._load_payloads("p", "NA1", scan_riot=True)
        self.assertEqual([m["metadata"]["matchId"] for m in loaded], KEPT)
        with patch.object(champ_roles, "get_match_cache", return_value=self.cache), \
                patch.object(champ_roles, "get_client", return_value=self.client):
            matches, _, failures, partial = champ_roles._load_matches("p", "NA1")
        self.assertEqual((len(matches), failures, partial), (3, 0, False))
        with patch.object(winrate, "get_match_cache", return_value=Mock(player_match_payloads=lambda _: [])), \
                patch.object(winrate, "get_client", return_value=self.client), \
                patch.object(winrate, "remake_lp_changes", return_value={}):
            found = winrate.load_record(Target("p", "NA1", "P#NA1"), None, "All Games", "All Roles", None, None, None)
        self.assertEqual((found[0], found[-1]), (3, False))

    def test_match_history_leaves_them_out(self):
        with patch.object(match_history, "get_client", return_value=self.client):
            shown, _, partial = asyncio.run(match_history._latest_games(
                Target("p", "NA1", "P#NA1"), None, game_mode=None, champion=None, role=None))
        self.assertEqual(([row[0] for row in shown], partial), (KEPT, False))


if __name__ == "__main__":
    unittest.main()

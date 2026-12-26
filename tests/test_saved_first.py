"""Finished matches are saved once and read from the database before asking Riot."""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from bot_app.commands import champ_roles, tft_match_history
from bot_app.commands.player import match_history
from bot_app.commands.shared import Target
from bot_app.match_cache import MatchCache
from bot_app.match_history import HistoryStatus, saved_first_pages
from bot_app.riot import RiotAPIError, RiotClient


def league(match_id, end=1_700_000_000_000):
    return {"metadata": {"matchId": match_id}, "info": {
        "queueId": 420, "gameEndTimestamp": end, "gameDuration": 1800,
        "participants": [{"puuid": "me", "championName": "Ahri", "win": True, "teamPosition": "MIDDLE"}]}}


def tft(match_id, when=1_700_000_000_000, placement=2):
    return {"metadata": {"match_id": match_id}, "info": {
        "queue_id": 1100, "game_length": 1800.0, "game_datetime": when,
        "participants": [{"puuid": "me", "placement": placement, "level": 8}]}}


async def direct(function, *args, **kwargs):
    return function(*args, **kwargs)


class SavedFirstTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.cache = MatchCache(Path(folder.name) / "matches.sqlite")
        self.addCleanup(self.cache.close)
        patcher = patch("bot_app.match_history.get_match_cache", return_value=self.cache)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = object.__new__(RiotClient)
        self.client._match_cache = self.cache
        self.client._tft_api_key = "key"
        self.listed, self.details, self.down = [], {}, False
        self.asked = []

        def get(_host, path, **_options):
            if self.down:
                raise RiotAPIError("down")
            if path.endswith("/ids"):
                return list(self.listed)
            self.asked.append(path.rsplit("/", 1)[1])
            return self.details[self.asked[-1]]

        self.client._get = get

    async def tft_history(self):
        ctx = SimpleNamespace(defer=AsyncMock(), respond=AsyncMock(), author=SimpleNamespace(id=1))
        cog = tft_match_history.TftMatchHistoryCommands(Mock())
        with patch.multiple(
            tft_match_history, tft_target_for=AsyncMock(return_value=Target("me", "NA1", "Me#1")),
            get_client=Mock(return_value=self.client), riot_to_thread=direct,
            set_tft_player_author=Mock(),
            tft_match_lp_changes=Mock(return_value={}),
        ):
            await cog.tft_match_history.callback(cog, ctx, None, None, None)
        return ctx.respond.call_args.kwargs["embed"]

    async def test_tft_asks_once_then_finds_new_games_and_survives_an_outage(self):
        self.details = {"NA1_1": tft("NA1_1"), "NA1_2": tft("NA1_2", 1_700_000_100_000, 7)}
        self.listed = ["NA1_1"]
        first = await self.tft_history()
        second = await self.tft_history()
        self.assertEqual(self.asked, ["NA1_1"])
        self.assertEqual(first.to_dict(), second.to_dict())
        self.listed = ["NA1_2", "NA1_1"]
        fresh = await self.tft_history()
        self.assertEqual(self.asked, ["NA1_1", "NA1_2"])
        self.down = True
        saved = await self.tft_history()
        self.assertEqual((saved.title, saved.description), (fresh.title, fresh.description))
        self.assertEqual(saved.footer.text, "Partial history")

    async def test_tft_outage_without_saved_games_still_says_so(self):
        self.down = True
        self.assertIn("Could not fetch TFT match history", (await self.tft_history()).description)

    def test_tft_stays_out_of_league_tables(self):
        self.details = {"NA1_1": tft("NA1_1")}
        self.client.tft_match("NA1_1", "NA1")
        with self.cache._database() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM matches").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM participants").fetchone()[0], 0)

    def test_tft_saved_from_an_old_post_needs_no_request_and_no_second_copy(self):
        post = {"game_type": "tft", "match": tft("NA1_1")}
        self.cache.remember_embed_button_state(5, 1, "match", post)
        self.assertEqual(self.client.tft_match("NA1_1", "NA1"), tft("NA1_1"))
        self.assertEqual(self.asked, [])
        self.cache.put_tft("NA1_2", tft("NA1_2"))
        self.cache.remember_embed_button_state(6, 1, "match", {"game_type": "tft", "match": tft("NA1_2")})
        with self.cache._database() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM post_matches").fetchone()[0], 2)

    def test_unfinished_or_malformed_responses_are_not_saved(self):
        self.assertFalse(self.cache.put_tft("NA1_1", tft("NA1_1", placement=0)))
        self.assertFalse(self.cache.put_tft("NA1_9", tft("NA1_1")))
        self.assertFalse(self.cache.put("NA1_1", "NA1", {"info": {"gameEndTimestamp": 1}}))
        self.assertFalse(self.cache.put("NA1_1", "NA1", {"info": {"participants": [{"puuid": "me"}]}}))
        self.assertFalse(self.cache.put_timeline("NA1_1", {"info": {}}))

    def test_champion_record_uses_saved_games_when_riot_is_down(self):
        self.listed = ["NA1_2", "NA1_1"]
        self.details = {"NA1_1": league("NA1_1"), "NA1_2": league("NA1_2", 1_700_000_100_000)}
        with patch.multiple(champ_roles, get_client=Mock(return_value=self.client),
                            get_match_cache=Mock(return_value=self.cache)):
            online = champ_roles._load_matches("me", "NA1")
            self.assertEqual(champ_roles._load_matches("me", "NA1"), online)
            self.assertEqual(self.asked, ["NA1_2", "NA1_1"])
            self.down = True
            offline = champ_roles._load_matches("me", "NA1")
            self.assertEqual((offline[:3], online[3], offline[3]), (online[:3], False, True))
            with self.assertRaises(RiotAPIError):
                champ_roles._load_matches("stranger", "NA1")
        self.assertIn("Partial history", champ_roles._pool_embed(
            [], "me", "All SR", 2, 0, partial=True).description)

    async def test_match_history_uses_saved_games_when_riot_is_down(self):
        for number in range(3):
            self.cache.put(f"NA1_{number}", "NA1", league(f"NA1_{number}", 1_700_000_000_000 + number))
        self.down = True

        async def ids(puuid, status, paginate):
            target = Target(puuid, "NA1", "Me#1")
            return [match_id async for batch in match_history._history_id_batches(
                self.client, target, status, filtered=False, paginate=paginate) for match_id in batch]

        with patch.object(match_history, "riot_to_thread", direct):
            for paginate in (False, True):
                status = HistoryStatus()
                self.assertEqual(await ids("me", status, paginate), ["NA1_2", "NA1_1", "NA1_0"])
                self.assertTrue(status.incomplete)
            with self.assertRaises(RiotAPIError):
                await ids("stranger", HistoryStatus(), False)

    def test_every_page_is_listed_once_and_a_repeated_page_is_an_error(self):
        pages = {0: ["a", "b"], 2: ["b", "c"], 4: ["d"]}
        client = Mock(match_ids=Mock(side_effect=lambda *_, start, **__: pages[start]))
        listed = list(saved_first_pages(client, "me", "NA1", HistoryStatus(), count=2, every_page=True))
        self.assertEqual(listed, [["a", "b"], ["c"], ["d"]])
        self.assertEqual(len({call.kwargs["end_time"] for call in client.match_ids.call_args_list}), 1)
        pages[4] = ["a", "c"]
        with self.assertRaisesRegex(RiotAPIError, "repeated"):
            list(saved_first_pages(client, "me", "NA1", HistoryStatus(), count=2, every_page=True))


if __name__ == "__main__":
    unittest.main()

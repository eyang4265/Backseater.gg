"""Posts lose their controls after 24 hours; their match data is saved first."""

import asyncio
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import discord
from discord.ui.view import ViewStore

from bot_app.commands.account_switch import VIEW_KIND as ACCOUNT_SWITCH_KIND
from bot_app import command_views, post_records
from bot_app.match_cache import POST_KINDS_WITHOUT_MATCH_DATA, MatchCache
from bot_app.paginator import Paginator

EPOCH, DAY = post_records._DISCORD_EPOCH_MS, post_records.LIFETIME_MS
NOW = 1_798_000_000_000


def snowflake(ms):
    return (ms - EPOCH) << 22


def post(kind="match", game_type="lol", match_id="NA1_1"):
    if kind == "live_game":
        return {"game_type": game_type, "game": {"platformId": "NA1", "gameId": int(match_id[4:])}}
    return {"game_type": game_type, "match": {"metadata": {"matchId": match_id}, "info": {}}}


class ExpiryBoundaryTests(unittest.TestCase):
    def test_controls_end_exactly_24_hours_after_the_post(self):
        self.assertFalse(post_records.post_expired(snowflake(NOW - DAY + 1), NOW))
        self.assertTrue(post_records.post_expired(snowflake(NOW - DAY), NOW))

    def test_ids_without_a_real_age_never_expire(self):
        for value in (1, None, "123456789012345678", Mock()):
            self.assertFalse(post_records.post_expired(value, NOW))

    def test_every_command_kind_is_known_to_hold_no_match(self):
        removed = {"champ", "coachless"}
        self.assertEqual(set(command_views._COMMAND_VIEW_KINDS) | removed | {ACCOUNT_SWITCH_KIND}, POST_KINDS_WITHOUT_MATCH_DATA)


class RecordTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "matches.sqlite"
        self.cache = MatchCache(self.path)
        self.addCleanup(self.cache.close)
        self.old, self.cutoff = snowflake(NOW - DAY), snowflake(NOW - DAY + 1)

    def rows(self, sql):
        with sqlite3.connect(self.path) as db:
            return db.execute(sql).fetchall()

    def add(self, message_id, kind, payload):
        self.assertTrue(self.cache.remember_embed_button_state(message_id, 1, kind, payload))

    def store_match(self, match_id="NA1_1"):
        self.cache.put(match_id, "NA1", {"metadata": {"matchId": match_id}, "info": {
            "queueId": 420, "gameEndTimestamp": 5, "gameDuration": 1800,
            "participants": [{"puuid": "a", "championName": "Ahri", "win": True}]}})

    def test_match_only_in_a_post_is_saved_then_removed(self):
        payload = post("live_game")
        self.add(self.old, "live_game", payload)
        batch = self.cache.expire_post_records(self.cutoff)
        self.assertEqual((batch.removed, batch.saved, batch.kept), (1, 1, 0))
        self.assertEqual(self.rows("SELECT count(*) FROM embed_button_states"), [(0,)])
        from bot_app.match_cache import _unpack
        self.assertEqual(_unpack(self.rows("SELECT payload FROM post_matches")[0][0]), payload)
        self.assertIsNone(self.cache.expire_post_records(self.cutoff))

    def test_newer_posts_stay(self):
        self.add(self.cutoff, "winrate", {})
        self.assertIsNone(self.cache.expire_post_records(self.cutoff))

    def test_stored_league_match_is_not_saved_twice_and_stays_untouched(self):
        self.store_match()
        before = self.rows("SELECT * FROM matches") + self.rows("SELECT * FROM participants")
        self.add(self.old, "match", post())
        batch = self.cache.expire_post_records(self.cutoff)
        self.assertEqual((batch.removed, batch.saved), (1, 0))
        self.assertEqual(self.rows("SELECT count(*) FROM post_matches"), [(0,)])
        self.assertEqual(self.rows("SELECT * FROM matches") + self.rows("SELECT * FROM participants"), before)

    def test_finished_tft_is_saved_as_it_is_posted_outside_league_tables(self):
        self.add(self.old, "match", post(game_type="tft"))
        self.assertEqual(self.rows("SELECT count(*) FROM post_matches"), [(1,)])
        self.assertEqual(self.rows("SELECT count(*) FROM matches"), [(0,)])
        self.assertEqual(self.cache.expire_post_records(self.cutoff).saved, 0)

    def test_unreadable_and_unknown_records_are_kept(self):
        self.add(self.old, "future_kind", {})
        self.add(self.old + 1, "live_game", {"game_type": "lol", "game": {}})
        with sqlite3.connect(self.path) as db:
            db.execute("INSERT INTO embed_button_states VALUES (?, 1, 'match', x'00', 1)", (self.old + 2,))
        batch = self.cache.expire_post_records(self.cutoff)
        self.assertEqual((batch.removed, batch.kept), (0, 3))
        self.assertEqual(self.rows("SELECT count(*) FROM embed_button_states"), [(3,)])

    def test_crash_between_saving_and_removing_undoes_both(self):
        self.add(self.old, "live_game", post("live_game"))
        with sqlite3.connect(self.path) as db:
            db.execute("CREATE TRIGGER crash BEFORE DELETE ON embed_button_states"
                       " BEGIN SELECT RAISE(ABORT, 'crash'); END")
        self.assertIsNone(self.cache.expire_post_records(self.cutoff))
        self.assertEqual(self.rows("SELECT count(*) FROM post_matches"), [(0,)])
        self.assertEqual(self.rows("SELECT count(*) FROM embed_button_states"), [(1,)])

    def test_database_without_the_new_table_gains_it(self):
        self.cache.close()
        with sqlite3.connect(self.path) as db:
            db.execute("DROP TABLE post_matches")
        self.cache = MatchCache(self.path)
        self.assertEqual(self.rows("SELECT count(*) FROM post_matches"), [(0,)])

    def test_expired_history_does_not_import_the_old_json_again(self):
        self.add(self.old, "live_game", post("live_game"))
        self.cache.expire_post_records(self.cutoff)
        self.assertTrue(self.cache.has_embed_button_states())


class ClickTests(unittest.IsolatedAsyncioTestCase):
    def click(self, age_ms, custom_id="winrate:x"):
        return SimpleNamespace(
            id=snowflake(NOW), message=SimpleNamespace(id=snowflake(NOW - age_ms)),
            type=discord.InteractionType.component, data={"custom_id": custom_id},
            response=SimpleNamespace(send_message=AsyncMock()))

    async def test_only_expired_posts_get_the_message(self):
        for age, custom_id, answered in ((DAY, "winrate:x", 1), (DAY - 1, "winrate:x", 0),
                                         (DAY, "worlds:schedule:next", 0)):
            interaction = self.click(age, custom_id)
            await post_records.answer_expired_click(interaction)
            self.assertEqual(interaction.response.send_message.await_count, answered)
            if answered:
                interaction.response.send_message.assert_awaited_once_with(
                    post_records.EXPIRED_TEXT, ephemeral=True)

    async def test_removed_command_buttons_say_so_at_any_age(self):
        for age in (DAY - 1, DAY):
            interaction = self.click(age, "embed:coachless:runes")
            await post_records.answer_expired_click(interaction)
            interaction.response.send_message.assert_awaited_once_with(post_records.REMOVED_TEXT, ephemeral=True)

    async def test_view_and_listener_never_both_answer(self):
        view = post_records.PostView(timeout=None)
        for age in (DAY - 1, DAY):
            interaction = self.click(age)
            await post_records.answer_expired_click(interaction)
            handled = await view.interaction_check(interaction)
            self.assertNotEqual(handled, bool(interaction.response.send_message.await_count))

    async def test_cleanup_continues_past_kept_rows_and_releases_old_views(self):
        store = ViewStore(Mock())
        now = int(time.time() * 1000)
        views = {}
        for name, age in (("old", DAY + 1000), ("new", 1000)):
            views[name] = Paginator(["a", "b"], author_id=1, page_size=1, timeout=None,
                                    render_page=lambda *_: discord.Embed())
            store.add_view(views[name], snowflake(now - age))
        batches = [SimpleNamespace(last_id=7, removed=0, saved=0, kept=1),
                   SimpleNamespace(last_id=9, removed=2, saved=1, kept=0), None]
        cache = Mock(expire_post_records=Mock(side_effect=batches))
        bot = SimpleNamespace(_connection=SimpleNamespace(_view_store=store))
        with patch.object(post_records, "get_match_cache", return_value=cache):
            await post_records.clear_expired_posts(bot)
        self.assertEqual([c.kwargs["after"] for c in cache.expire_post_records.call_args_list][1:], [7, 9])
        self.assertTrue(views["old"].is_finished())
        self.assertFalse(views["new"].is_finished())
        self.assertEqual(list(store._synced_message_views.values()), [views["new"]])
        views["new"].stop()

    async def test_startup_does_not_restore_expired_command_posts(self):
        states = [{"message_id": snowflake(int(time.time() * 1000) - age), "kind": "trends",
                   "payload": {"role": "top"}} for age in (DAY + 1000, 1000)]
        bot = Mock()
        with patch.object(command_views, "load_embed_button_states", return_value=states):
            self.assertEqual(command_views.register_persistent_command_views(bot), 1)


if __name__ == "__main__":
    unittest.main()

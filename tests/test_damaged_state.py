"""Damaged save files stop work instead of reading as empty and being overwritten."""

import asyncio
import json
import unittest
from unittest.mock import AsyncMock, Mock, patch

from bot_app import channel_preferences, store
from bot_app.account_types import switch_to_companion
from bot_app.render import _partymate_puuids
from bot_app.store import (
    Account, StateFileError, load_accounts, read_cache_json, read_json,
    remember_embed_button_state, remember_processed_match_ids, save_accounts,
    update_accounts, verify_state_files, write_json,
)
from bot_app.tracker import poll_and_announce, poll_live_games_and_announce

from tests.support import patch_all, temporary_state

DAMAGED = '{"1": {"puuid": "a", "serv'


def _account(number: int) -> Account:
    return Account(str(number), f"p{number}", "NA1", f"Player{number}#NA1")


class DamagedFileTests(unittest.TestCase):
    def test_only_a_missing_file_uses_the_default(self) -> None:
        with temporary_state() as root:
            path = root / "state.json"
            self.assertEqual(read_json(path, {"new": 1}), {"new": 1})
            for content in (b"", DAMAGED.encode(), b"\xff\xfe"):
                with self.subTest(content=content):
                    path.write_bytes(content)
                    with self.assertRaisesRegex(StateFileError, "state.json"):
                        read_json(path, {})
                    self.assertEqual(read_cache_json(path, {}), {})
                    self.assertEqual(path.read_bytes(), content)

    def test_adding_an_account_never_overwrites_a_damaged_registry(self) -> None:
        with temporary_state():
            save_accounts({str(n): _account(n) for n in range(20)})
            damaged = store.DATA_PATH.read_text()[:-40]
            store.DATA_PATH.write_text(damaged)
            with self.assertRaises(StateFileError):
                update_accounts(lambda accounts: accounts.update({"99": _account(99)}))
            self.assertEqual(store.DATA_PATH.read_text(), damaged)

    def test_other_writers_leave_their_damaged_file_alone(self) -> None:
        with temporary_state():
            for path, write in (
                (store.PROCESSED_MATCH_IDS_PATH, lambda: remember_processed_match_ids(["NA1_1"])),
                (channel_preferences.STATE_PATH, lambda: channel_preferences.disable_server(1)),
            ):
                with self.subTest(path=path.name):
                    path.write_text(DAMAGED)
                    with self.assertRaises(StateFileError):
                        write()
                    self.assertEqual(path.read_text(), DAMAGED)

    def test_write_flushes_the_new_file_before_replacing_the_old_one(self) -> None:
        with temporary_state() as root:
            path = root / "state.json"
            write_json(path, {"old": True})

            def fsync(_descriptor) -> None:
                self.assertEqual(json.loads(path.read_text()), {"old": True})
                self.assertEqual(
                    json.loads((root / "state.json.tmp").read_text()), {"new": True}
                )

            with patch("bot_app.state_files.os.fsync", side_effect=fsync) as sync:
                write_json(path, {"new": True})
            sync.assert_called_once()
            self.assertEqual(json.loads(path.read_text()), {"new": True})

    def test_damaged_partymates_do_not_block_accounts_or_rendering(self) -> None:
        with temporary_state():
            store.PARTYMATE_DATA_PATH.write_text(DAMAGED)
            save_accounts({"1": _account(1)})
            self.assertEqual(set(load_accounts()), {"1"})
            self.assertEqual(_partymate_puuids(), set())
            verify_state_files()
            self.assertEqual(store.PARTYMATE_DATA_PATH.read_text(), DAMAGED)

    def test_switching_type_keeps_the_account_when_a_registry_is_damaged(self) -> None:
        with temporary_state():
            save_accounts({"1": _account(1)})
            store.PARTYMATE_DATA_PATH.write_text(DAMAGED)
            with self.assertRaises(StateFileError):
                switch_to_companion("1", "partymate")
            self.assertEqual(set(load_accounts()), {"1"})

    def test_view_fallback_keeps_a_damaged_legacy_file(self) -> None:
        cache = Mock()
        cache.remember_embed_button_state.return_value = False
        cache.load_embed_button_states.return_value = []
        with temporary_state() as root, \
                patch_all("EMBED_BUTTON_STATE_PATH", ("state_files", "store"), root / "views.json"), \
                patch("bot_app.match_cache.get_match_cache", return_value=cache):
            store.EMBED_BUTTON_STATE_PATH.write_text(DAMAGED)
            remember_embed_button_state(1, 2, "match", {})
            self.assertEqual(store.load_embed_button_states(), [])
            self.assertEqual(store.EMBED_BUTTON_STATE_PATH.read_text(), DAMAGED)


class PollingTests(unittest.TestCase):
    def test_polls_stop_before_collecting_and_resume_after_repair(self) -> None:
        """Collecting first would mark the match handled and then fail to post it."""
        with temporary_state(), \
                patch("bot_app.tracker.resolve_announcement_channel", new=AsyncMock()), \
                patch("bot_app.tracker.publish", new=AsyncMock()), \
                patch("bot_app.tracker.publish_live_games", new=AsyncMock()), \
                patch("bot_app.tracker.collect_new_matches", return_value=[]) as league, \
                patch("bot_app.tracker.collect_new_tft_matches", return_value=[]) as tft, \
                patch("bot_app.tracker.collect_new_live_games", return_value=[]) as live:
            for path in (
                store.TFT_DATA_PATH, store.GUILD_STATE_PATH, channel_preferences.STATE_PATH,
            ):
                with self.subTest(path=path.name):
                    path.write_text(DAMAGED)
                    for poll in (poll_and_announce, poll_live_games_and_announce):
                        with self.assertRaisesRegex(StateFileError, path.name):
                            asyncio.run(poll(Mock()))
                    path.write_text("{}")
            for collector in (league, tft, live):
                collector.assert_not_called()
            asyncio.run(poll_and_announce(Mock()))
            league.assert_called_once()

    def test_unchanged_files_are_not_parsed_again(self) -> None:
        with temporary_state():
            save_accounts({"1": _account(1)})
            verify_state_files()
            with patch("bot_app.state_files.json.load") as load:
                verify_state_files()
            load.assert_not_called()


if __name__ == "__main__":
    unittest.main()

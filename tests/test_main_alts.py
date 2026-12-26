"""Mains and alts: the saved format, ownership, limits, and kept history."""

from __future__ import annotations

import asyncio
import json
import stat
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from bot_app.account_registry import (
    MAX_ACCOUNTS_PER_PERSON,
    DuplicateAccountError,
    RegistryError,
    link_account,
    set_main_account,
    track_account,
    untrack_account,
)
from bot_app.commands.account import AccountCommands
from bot_app.queues import FLEX_QUEUE_ID, SOLO_QUEUE_ID
from bot_app.ranks import RankSnapshot
from bot_app.store_accounts import puuid_for_discord_id
from bot_app.store import (
    Account,
    PlayerState,
    StateFileError,
    TftPlayerState,
    accounts_of,
    load_accounts,
    load_live_game_state,
    load_processed_match_ids,
    load_teammates,
    load_tft_accounts,
    load_tft_tracker_state,
    load_tracker_state,
    main_account,
    migrate_accounts,
    save_accounts,
    save_live_game_state,
    save_teammates,
    save_tft_accounts,
    save_tft_tracker_state,
    save_tracker_state,
)
from tests.support import temporary_state

ANN = "111111111111111111"
BOB = "222222222222222222"
FIRST = "000000000000000001"
SECOND = "000000000000000002"
OLD_FILE = {
    ANN: {"puuid": "ann", "server": "NA1", "riotId": "Ann#NA1"},
    FIRST: {"puuid": "alt", "server": "EUW1", "riotId": "Alt#EUW"},
}


def history(value: int) -> PlayerState:
    """Saved state whose one LP record and rank identify the account."""
    return PlayerState(
        ranks={SOLO_QUEUE_ID: RankSnapshot("GOLD", "IV", value), FLEX_QUEUE_ID: None},
        history={SOLO_QUEUE_ID: [{"t": value, "v": value, "m": f"NA1_{value}"}]},
    )


def saved_lp(puuid: str) -> list:
    """The LP records found through one Riot account."""
    key = next(a.discord_id for a in load_accounts().values() if a.puuid == puuid)
    return load_tracker_state()[key].history.get(SOLO_QUEUE_ID, [])


class MainAltCase(unittest.TestCase):
    """Private state files and a Riot client that knows any name."""

    def setUp(self) -> None:
        """Start from Ann's main and an unowned account, both with history."""
        state = temporary_state()
        self.root = state.__enter__()
        self.addCleanup(state.__exit__, None, None, None)
        self.client = Mock()
        self.client.puuid.side_effect = lambda name, _tag, _server: name.casefold()
        self.client.home_platform.side_effect = lambda _puuid, candidates: candidates[0]
        self.client.riot_id.side_effect = lambda puuid, _server: f"{puuid.title()}#NA1"
        self.client.match_ids.return_value = ["NA1_9"]
        for target, value in (
            ("get_client", lambda: self.client),
            ("fetch_ranks", lambda *_args: {SOLO_QUEUE_ID: RankSnapshot("IRON", "IV", 1)}),
        ):
            patcher = patch(f"bot_app.account_registry.{target}", value)
            patcher.start()
            self.addCleanup(patcher.stop)
        (self.root / "data.json").write_text(json.dumps(OLD_FILE))
        save_tracker_state({ANN: history(10), FIRST: history(20)})

    def backups(self) -> list:
        """Copies made of the account file."""
        return sorted(self.root.glob("data.before-main-alts-*.json"))


class MigrationTests(MainAltCase):
    def test_saves_owners_and_mains_once_with_an_exact_backup(self) -> None:
        """Current accounts become mains, unowned ones stay unowned, and a rerun is a no-op."""
        before = (self.root / "data.json").read_bytes()
        self.assertTrue(migrate_accounts())
        saved = json.loads((self.root / "data.json").read_text())
        self.assertEqual(saved, {
            ANN: {**OLD_FILE[ANN], "owner": ANN, "main": True},
            FIRST: {**OLD_FILE[FIRST], "owner": "", "main": False},
        })
        [backup] = self.backups()
        self.assertEqual(backup.read_bytes(), before)
        self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o600)

        after = (self.root / "data.json").read_bytes()
        self.assertFalse(migrate_accounts())
        self.assertEqual((self.root / "data.json").read_bytes(), after)
        self.assertEqual(self.backups(), [backup])

    def test_an_interrupted_write_leaves_the_old_file(self) -> None:
        """Failing at the backup or at the save changes nothing, and a retry works."""
        before = (self.root / "data.json").read_bytes()
        for broken in ("bot_app.store_accounts.os.fsync", "bot_app.store_accounts.write_json"):
            with patch(broken, side_effect=OSError("disk full")), self.assertRaises(OSError):
                migrate_accounts()
            self.assertEqual((self.root / "data.json").read_bytes(), before)
        self.assertTrue(migrate_accounts())
        self.assertEqual(set(load_accounts()), {ANN, FIRST})

    def test_a_damaged_entry_stops_the_migration(self) -> None:
        """Nothing is dropped from a file that cannot be read whole."""
        damaged = json.dumps({**OLD_FILE, BOB: {"server": "NA1"}})
        (self.root / "data.json").write_text(damaged)
        with self.assertRaises(StateFileError):
            migrate_accounts()
        self.assertEqual((self.root / "data.json").read_text(), damaged)
        self.assertEqual(self.backups(), [])

    def test_an_ordinary_save_also_backs_up_the_old_format(self) -> None:
        """A change made before the migration ran is just as recoverable."""
        link_account("alt", ANN)
        self.assertEqual(json.loads(self.backups()[0].read_text()), OLD_FILE)

    def test_every_owner_keeps_exactly_one_main(self) -> None:
        """A file with no main, or two, settles on one."""
        for marks in ((False, False), (True, True)):
            save_accounts({
                FIRST: Account(FIRST, "alt", "NA1", "Alt#NA1", ANN, marks[0]),
                ANN: Account(ANN, "ann", "NA1", "Ann#NA1", ANN, marks[1]),
            })
            self.assertEqual(
                [a.puuid for a in load_accounts().values() if a.main], ["ann"]
            )


class LinkTests(MainAltCase):
    def test_linking_a_tracked_account_keeps_its_history_and_tracking(self) -> None:
        """Adding an unowned account attaches the record that is already there."""
        save_live_game_state({FIRST: "EUW1:5"})
        with patch("bot_app.account_registry.fetch_ranks") as ranks:
            account = track_account(ANN, "alt", "NA1", "NA1")
        ranks.assert_not_called()
        self.client.match_ids.assert_not_called()
        self.assertEqual((account.discord_id, account.owner, account.main), (FIRST, ANN, False))
        self.assertEqual(len(load_accounts()), 2)
        self.assertEqual(load_tracker_state(), {ANN: history(10), FIRST: history(20)})
        self.assertEqual(load_live_game_state(), {FIRST: "EUW1:5"})
        self.assertEqual(load_processed_match_ids(), set())

    def test_linking_twice_changes_nothing(self) -> None:
        """The one-time link step can be repeated."""
        link_account("alt", ANN, main=True)
        first = (self.root / "data.json").read_bytes()
        link_account("alt", ANN, main=True)
        self.assertEqual((self.root / "data.json").read_bytes(), first)

    def test_an_account_belongs_to_one_person(self) -> None:
        """Someone else's account is refused unless the owner is reassigned on purpose."""
        for link in (
            lambda: track_account(BOB, "ann", "NA1", "NA1"), lambda: link_account("ann", BOB)
        ):
            with self.assertRaises(DuplicateAccountError):
                link()
        self.assertEqual(load_accounts()[ANN].owner, ANN)

    def test_adding_without_a_user_keeps_the_owner(self) -> None:
        """Re-adding an owned account never makes it unowned."""
        self.assertEqual(track_account(None, "ann", "NA1", "NA1").owner, ANN)

    def test_reassigning_moves_the_history_with_the_account(self) -> None:
        """The previous owner's Discord ID is freed and their alt becomes the main."""
        link_account("alt", ANN)
        track_account(BOB, "ann", "NA1", "NA1", allow_reassign=True)
        self.assertEqual(load_accounts()[BOB].puuid, "ann")
        self.assertNotIn(ANN, load_accounts())
        self.assertEqual(puuid_for_discord_id(ANN), "alt")
        self.assertEqual(saved_lp("ann")[0]["v"], 10)
        self.assertEqual(saved_lp("alt")[0]["v"], 20)
        self.assertNotIn(ANN, load_tracker_state())

    def test_a_person_may_have_three_accounts(self) -> None:
        """New and already tracked accounts count toward the same limit."""
        track_account(ANN, "two", "NA1", "NA1")
        track_account(ANN, "three", "NA1", "NA1")
        self.assertEqual(len(accounts_of(load_accounts(), ANN)), MAX_ACCOUNTS_PER_PERSON)
        before = (self.root / "data.json").read_bytes()
        for link in (
            lambda: track_account(ANN, "four", "NA1", "NA1"), lambda: link_account("alt", ANN)
        ):
            with self.assertRaisesRegex(RegistryError, "already has 3"):
                link()
        self.assertEqual((self.root / "data.json").read_bytes(), before)

    def test_a_new_alt_never_takes_over_other_records(self) -> None:
        """Placeholder keys used by TFT accounts or old histories are skipped."""
        save_tft_accounts({SECOND: Account(SECOND, "tft", "NA1", "Tft#NA1")})
        state = load_tracker_state()
        state["000000000000000003"] = history(30)
        save_tracker_state(state)
        self.assertEqual(
            track_account(ANN, "new", "NA1", "NA1").discord_id, "000000000000000004"
        )
        self.assertEqual(load_tracker_state()["000000000000000003"], history(30))

    def test_tracking_a_teammate_stops_listing_them_as_one(self) -> None:
        """One Riot account is not both tracked and a teammate."""
        save_teammates({"mate": Account("", "mate", "NA1", "Mate#NA1")})
        track_account(ANN, "mate", "NA1", "NA1")
        self.assertEqual(load_teammates(), {})


class MainTests(MainAltCase):
    def test_changing_the_main_and_back_keeps_each_history(self) -> None:
        """History follows the Riot account, whichever one is the main."""
        link_account("alt", ANN)
        state = load_tracker_state()
        for puuid in ("alt", "ann", "alt"):
            set_main_account(ANN, puuid)
            self.assertEqual(puuid_for_discord_id(ANN), puuid)
            self.assertEqual(
                [a.puuid for a in accounts_of(load_accounts(), ANN) if a.main], [puuid]
            )
            self.assertEqual(load_tracker_state(), state)
            self.assertEqual(saved_lp("ann")[0]["v"], 10)
            self.assertEqual(saved_lp("alt")[0]["v"], 20)

    def test_only_a_linked_account_can_become_the_main(self) -> None:
        """Another person's or an unowned account is refused."""
        with self.assertRaises(RegistryError):
            set_main_account(ANN, "alt")
        self.assertEqual(puuid_for_discord_id(ANN), "ann")

    def test_removing_the_main_promotes_the_oldest_alt(self) -> None:
        """Lookups keep working, and the other accounts keep their history."""
        link_account("alt", ANN)
        track_account(ANN, "newer", "NA1", "NA1")
        untrack_account(ANN)
        self.assertEqual(main_account(load_accounts(), ANN).puuid, "alt")
        self.assertEqual(saved_lp("alt")[0]["v"], 20)

    def test_removing_an_account_keeps_its_history_for_later(self) -> None:
        """Adding it again restores the LP records with a fresh rank."""
        untrack_account(ANN)
        self.assertNotIn(ANN, load_tracker_state())
        track_account(BOB, "ann", "NA1", "NA1")
        self.assertEqual(saved_lp("ann"), history(10).history[SOLO_QUEUE_ID])
        self.assertEqual(load_tracker_state()[BOB].ranks[SOLO_QUEUE_ID].tier, "IRON")
        self.assertNotIn("removed:ann", load_tracker_state())


class AddCommandTests(MainAltCase):
    """/account add as the owner runs it: no League or TFT record is lost, whoever has the account."""

    def setUp(self) -> None:
        """Give both accounts a TFT identity with history, and a TFT client."""
        super().setUp()
        tft = Mock()
        tft.tft_puuid.side_effect = lambda name, _tag, _server: f"tft-{name.casefold()}"
        tft.tft_home_platform.side_effect = lambda _puuid, candidates: candidates[0]
        tft.tft_riot_id.side_effect = lambda puuid, _server: f"{puuid[4:].title()}#NA1"
        tft.tft_match_ids.return_value = ["NA1_90"]
        patcher = patch("bot_app.tft_account_registry.get_client", return_value=tft)
        patcher.start()
        self.addCleanup(patcher.stop)
        save_tft_accounts({
            key: Account(key, f"tft-{name}", "NA1", f"{name.title()}#NA1")
            for key, name in ((ANN, "ann"), (FIRST, "alt"))
        })
        save_tft_tracker_state({
            ANN: TftPlayerState(["NA1_1"], True, history=[{"t": 1, "v": 1}]),
            FIRST: TftPlayerState(["NA1_2"], True, history=[{"t": 2, "v": 2}, {"t": 3, "v": 3}]),
        })
        self.before = self.records()

    def records(self) -> dict:
        """Every League and TFT LP record, by Riot account."""
        league, tft = load_tracker_state(), load_tft_tracker_state()
        return {
            **{a.puuid: league[a.discord_id].history for a in load_accounts().values()},
            **{a.puuid: tft[a.discord_id].history for a in load_tft_accounts().values()},
        }

    def files(self) -> dict:
        """The exact contents of every saved file."""
        return {path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()}

    def add(self, riot_id: str | None, user: str, kind: str = "tracked") -> str:
        """Run the command and return its reply."""
        ctx = Mock(defer=AsyncMock(), respond=AsyncMock())
        member = SimpleNamespace(id=int(user), mention=f"<@{user}>")
        with patch("bot_app.commands.account.get_settings",
                   return_value=SimpleNamespace(max_tracked_accounts=50)):
            asyncio.run(AccountCommands.add_account.callback(
                AccountCommands(), ctx, riot_id, member, kind))
        return ctx.respond.await_args.kwargs["embed"].description

    def assert_all_kept(self) -> None:
        """Every record from before is still found through the same Riot account."""
        now = self.records()
        self.assertEqual({puuid: now.get(puuid) for puuid in self.before}, self.before)

    def test_giving_an_unowned_account_an_owner_keeps_its_records(self) -> None:
        """Whether it becomes that person's main or an alt."""
        for user, is_main in ((BOB, True), (ANN, False)):
            with self.subTest(main=is_main):
                self.setUp()
                self.assertIn("Tracking for", self.add("alt#NA1", user))
                account = load_accounts()[FIRST]
                self.assertEqual((account.owner, account.main), (user, is_main))
                self.assertEqual(self.records(), self.before)

    def test_adding_the_same_account_again_keeps_its_records(self) -> None:
        """A repeated command changes no record."""
        self.assertIn("Tracking for", self.add("ann#NA1", ANN))
        self.assertEqual(len(load_accounts()), 2)
        self.assertEqual(self.records(), self.before)

    def test_adding_a_different_account_keeps_the_first_ones_records(self) -> None:
        """The new account is an alt with a record of its own."""
        self.assertIn("Tracking for", self.add("new#NA1", ANN))
        self.assertEqual(
            [(a.puuid, a.main) for a in accounts_of(load_accounts(), ANN)],
            [("ann", True), ("new", False)],
        )
        self.assert_all_kept()
        self.assertEqual(saved_lp("new"), [])

    def test_someone_elses_account_is_refused(self) -> None:
        """No file changes, for a main or an alt."""
        link_account("alt", ANN)
        for name in ("ann", "alt"):
            files = self.files()
            reply = self.add(f"{name}#NA1", BOB)
            self.assertIn(f"already tracked by <@{ANN}>", reply)
            self.assertIn("/account remove", reply)
            self.assertEqual(self.files(), files)

    def test_league_only_never_touches_tft(self) -> None:
        """A new account and a switched teammate are tracked for League alone."""
        save_teammates({"mate": Account(BOB, "mate", "NA1", "Mate#NA1")})
        tft = {path: data for path, data in self.files().items() if "tft" in path.name}
        self.assertNotIn("**TFT:**", self.add("new#NA1", ANN, "league only"))
        self.assertIn("back to a tracked account", self.add(None, BOB, "league only"))
        self.assertEqual(
            {a.puuid for a in load_accounts().values()}, {"ann", "alt", "new", "mate"})
        self.assertEqual(load_teammates(), {})
        self.assertTrue(tft)
        self.assertEqual({path: path.read_bytes() for path in tft}, tft)
        self.assert_all_kept()

    def test_a_different_saved_tft_account_is_kept(self) -> None:
        """After the main is removed, or once /tft-add chose another TFT account."""
        def tft_files() -> dict:
            """The exact contents of the TFT files."""
            return {path: data for path, data in self.files().items() if "tft" in path.name}

        def other_tft() -> None:
            """Save another TFT account for Ann, keeping the record under her ID."""
            accounts = load_tft_accounts()
            accounts[ANN] = Account(ANN, "tft-other", "NA1", "Other#NA1")
            save_tft_accounts(accounts)

        for name, prepare, kept in (
            ("new", lambda: untrack_account(ANN), "Ann#NA1"), ("ann", other_tft, "Other#NA1"),
        ):
            with self.subTest(added=name):
                self.setUp()
                prepare()
                before = tft_files()
                reply = self.add(f"{name}#NA1", ANN)
                self.assertIn(f"**League:** {name.title()}#NA1", reply)
                self.assertIn(f"**TFT:** {kept} on NA1 — kept with its LP history", reply)
                self.assertIn("/tft-add", reply)
                self.assertEqual(main_account(load_accounts(), ANN).puuid, name)
                self.assertGreaterEqual(len(before), 2)
                self.assertEqual(tft_files(), before)

    def test_tft_is_saved_when_there_is_none_or_the_same_one(self) -> None:
        """The usual cases still register TFT, without a note about a kept account."""
        for name, records in (("ann", 1), ("new", 0)):
            reply = self.add(f"{name}#NA1", ANN)
            self.assertIn(f"**TFT:** {name.title()}#NA1 on NA1", reply)
            self.assertNotIn("kept", reply)
            self.assertEqual(len(self.records()[f"tft-{name}"]), records)

    def test_a_fourth_account_is_refused(self) -> None:
        """No file changes, for a new account or one that is already tracked."""
        self.add("two#NA1", ANN)
        self.add("three#NA1", ANN)
        self.assert_all_kept()
        files = self.files()
        for name in ("four", "alt"):
            self.assertIn("already has 3", self.add(f"{name}#NA1", ANN))
            self.assertEqual(self.files(), files)


if __name__ == "__main__":
    unittest.main()

"""Regression tests for finished-match and live-game polling."""

import asyncio
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock, patch

# Python 3.9 can only create this module's asyncio.Lock on the main thread before
# another test closes its event loop, so it must not be first imported by a poll.
import bot_app.daily_summary  # noqa: F401
from bot_app.announce import MatchAnnouncement
from bot_app.queues import FLEX_QUEUE_ID, SOLO_QUEUE_ID
from bot_app.ranks import RankSnapshot
from bot_app.request_priority import RequestPriority, background_requests, current_priority
from bot_app.riot import RiotAPIError
from bot_app.store import Account, PlayerState, TftPlayerState
from bot_app.tracker import (
    _LOBBIES,
    _AccountPoll,
    _fetch_matches,
    _poll_accounts,
    collect_new_live_games,
    collect_new_matches,
    collect_new_tft_live_games,
    collect_new_tft_matches,
    update_all_rank_snapshots,
    update_all_tft_rank_snapshots,
)

from tests.support import patch_all


def _match(match_id: str, *, finished: bool = True, queue_id: int = SOLO_QUEUE_ID):
    """Handle match."""
    return {
        "metadata": {"matchId": match_id},
        "info": {
            "queueId": queue_id,
            "gameEndTimestamp": 1_000 if finished else None,
            "participants": [{"puuid": "p1", "win": True}],
        },
    }


class MatchPollTests(unittest.TestCase):
    def setUp(self) -> None:
        _LOBBIES.clear()
        self.addCleanup(_LOBBIES.clear)
        self._state_directory = TemporaryDirectory()
        self._processed_path = patch_all(
            "PROCESSED_MATCH_IDS_PATH", ("state_files", "store_tracker"),
            Path(self._state_directory.name) / "processed_matches.json",
        )
        self._processed_path.start()

    def tearDown(self) -> None:
        self._processed_path.stop()
        self._state_directory.cleanup()

    def test_match_fetch_failure_names_every_source_account(self) -> None:
        """A failed shared match lookup says whose histories surfaced its id."""
        first = Account("1", "p1", "NA1", "Player#NA1")
        second = Account("2", "p2", "NA1", "Friend#NA1")
        polls = [
            _AccountPoll(first, PlayerState(), ["NA1_5642521571"]),
            _AccountPoll(second, PlayerState(), ["NA1_5642521571"]),
        ]
        client = Mock()
        client.match.side_effect = RiotAPIError(
            "GET https://americas.api.riotgames.com/lol/match/v5/matches/NA1_5642521571 returned HTTP 404",
            status_code=404,
        )

        with patch_all("get_client", ("tracker_league", "tracker_tft"), return_value=client), self.assertLogs(
            "bot_app.tracker_league", level="WARNING"
        ) as logs:
            self.assertEqual(_fetch_matches(polls), {})

        self.assertIn(
            "Could not fetch match NA1_5642521571 for Player#NA1, Friend#NA1: GET https://americas.api.riotgames.com/",
            logs.output[0],
        )
        client.match.assert_called_once_with("NA1_5642521571", "NA1")

    def test_global_ledger_suppresses_a_match_for_every_account(self) -> None:
        """A processed match is skipped globally rather than once per player."""
        accounts = {
            "1": Account("1", "p1", "NA1", "One#NA1"),
            "2": Account("2", "p2", "NA1", "Two#NA1"),
        }
        client = Mock()
        client.match_ids.return_value = ["NA1_SHARED"]
        with (
            patch_all("get_client", ("tracker_league", "tracker_tft"), return_value=client),
            patch_all("load_live_game_state", ("tracker_league", "tracker"), return_value={}),
            patch_all("load_live_game_messages", ("tracker_league", "tracker"), return_value={}),
        ):
            polls = _poll_accounts(
                accounts,
                {key: PlayerState() for key in accounts},
                {"NA1_SHARED"},
            )

        self.assertEqual([poll.new_match_ids for poll in polls], [[], []])

    def test_collect_migrates_and_clears_legacy_player_histories(self) -> None:
        """The global ledger is durable before duplicated legacy ids are cleared."""
        from bot_app.store import load_processed_match_ids

        state = {
            "1": PlayerState(matches=["NA1_1", "NA1_SHARED"]),
            "2": PlayerState(matches=["NA1_2", "NA1_SHARED"]),
        }
        with (
            patch_all("load_accounts", ("tracker_ranks", "tracker_league"), return_value={}),
            patch_all("load_tracker_state", ("tracker_ranks", "tracker_league"), return_value=state),
            patch("bot_app.tracker_league._poll_accounts", return_value=[]),
            patch("bot_app.tracker_league._fetch_matches", return_value={}),
            patch_all("save_tracker_state", ("tracker_ranks", "tracker_league")) as save_state,
        ):
            self.assertEqual(collect_new_matches(), [])

        self.assertEqual(
            load_processed_match_ids(), {"NA1_1", "NA1_2", "NA1_SHARED"}
        )
        self.assertTrue(all(not player.matches for player in state.values()))
        save_state.assert_called_once_with(state)

    def test_live_lobby_id_supplements_match_history_for_mayhem(self) -> None:
        """A Spectator game id surfaces modes omitted by the by-PUUID history."""
        account = Account("1", "p1", "NA1", "Player#NA1")
        state = PlayerState()
        client = Mock()
        client.match_ids.return_value = []

        with (
            patch_all("get_client", ("tracker_league", "tracker_tft"), return_value=client),
            patch_all("load_live_game_state", ("tracker_league", "tracker"), return_value={"1": "NA1:123"}),
            patch_all("load_live_game_messages", ("tracker_league", "tracker"), return_value={}),
        ):
            polls = _poll_accounts({"1": account}, {"1": state}, set())

        self.assertEqual(polls[0].new_match_ids, ["NA1_123"])

    def test_live_lobby_candidate_is_only_attributed_to_mapped_accounts(self) -> None:
        """An active fallback id must not appear to originate from the whole roster."""
        playing = Account("1", "p1", "NA1", "Player#NA1")
        unrelated = Account("2", "p2", "NA1", "Other#NA1")
        client = Mock()
        client.match_ids.return_value = []

        with (
            patch_all("get_client", ("tracker_league", "tracker_tft"), return_value=client),
            patch_all(
                "load_live_game_state", ("tracker_league", "tracker"),
                return_value={"1": "NA1:123"},
            ),
            patch_all("load_live_game_messages", ("tracker_league", "tracker"), return_value={"NA1:123": []}),
        ):
            polls = _poll_accounts(
                {"1": playing, "2": unrelated},
                {"1": PlayerState(), "2": PlayerState()},
                set(),
            )

        self.assertEqual(polls[0].new_match_ids, ["NA1_123"])
        self.assertEqual(polls[0].match_sources, {"NA1_123": "Player#NA1"})
        self.assertEqual(polls[0].expected_pending_match_ids, {"NA1_123"})
        self.assertEqual(polls[1].new_match_ids, [])

    def test_stale_live_announcement_is_labeled_without_inventing_players(self) -> None:
        """Message-only recovery has an honest source when its players are unknown."""
        account = Account("1", "p1", "NA1", "Player#NA1")
        client = Mock()
        client.match_ids.return_value = []

        with (
            patch_all("get_client", ("tracker_league", "tracker_tft"), return_value=client),
            patch_all("load_live_game_state", ("tracker_league", "tracker"), return_value={}),
            patch_all("load_live_game_messages", ("tracker_league", "tracker"), return_value={"NA1:123": []}),
            patch(
                "bot_app.tracker_league.load_live_game_snapshots",
                return_value={
                    "NA1:123": {
                        "game": {
                            "platformId": "NA1",
                            "gameId": 123,
                            "gameQueueConfigId": 2400,
                            "participants": [{"puuid": "p1", "championId": 22}],
                        },
                        "highlight_puuids": ["p1"],
                    }
                },
            ),
            patch("bot_app.tracker_league.load_embed_button_states", return_value=[]) as saved_views,
        ):
            polls = _poll_accounts(
                {"1": account}, {"1": PlayerState()}, set()
            )
        saved_views.assert_not_called()

        client.match.side_effect = RiotAPIError("HTTP 404", status_code=404)
        with patch_all("get_client", ("tracker_league", "tracker_tft"), return_value=client), self.assertLogs(
            "bot_app.tracker_league", level="DEBUG"
        ) as logs:
            _fetch_matches(polls)
        self.assertIn(
            "Match NA1_123 for saved live-game announcement is not published yet: HTTP 404",
            logs.output[0],
        )

    def test_saved_live_view_is_the_fallback_for_a_missing_snapshot(self) -> None:
        """Only a finished lobby without a snapshot queries saved live views."""
        account = Account("1", "p1", "NA1", "Player#NA1")
        client = Mock()
        client.match_ids.return_value = []
        payload = {
            "game": {"platformId": "NA1", "gameId": 123},
            "highlight_puuids": ["p1"],
        }
        with (
            patch_all("get_client", ("tracker_league", "tracker_tft"), return_value=client),
            patch_all("load_live_game_state", ("tracker_league", "tracker"), return_value={}),
            patch_all("load_live_game_messages", ("tracker_league", "tracker"), return_value={"NA1:123": []}),
            patch("bot_app.tracker_league.load_live_game_snapshots", return_value={}),
            patch(
                "bot_app.tracker_league.load_embed_button_states",
                return_value=[{"kind": "live_game", "payload": payload}],
            ) as saved_views,
        ):
            polls = _poll_accounts({"1": account}, {"1": PlayerState()}, set())
        saved_views.assert_called_once_with(kinds=("live_game",))
        self.assertEqual(polls[0].finished_live_match_payloads, {"NA1_123": payload})

    def test_finished_mayhem_and_clash_403_become_completion_notices(self) -> None:
        """A denied result is final only after Spectator retired the live lobby."""
        account = Account("1", "p1", "NA1", "Player#NA1")
        poll = _AccountPoll(
            account=account,
            state=PlayerState(),
            new_match_ids=["NA1_123"],
            match_sources={"NA1_123": "saved live-game announcement"},
            expected_pending_match_ids={"NA1_123"},
            finished_live_match_payloads={
                "NA1_123": {
                    "game": {
                        "gameQueueConfigId": 2400,
                        "gameStartTime": 1_699_999_000_000,
                        "participants": [{"puuid": "p1", "championId": 22}],
                    },
                    "highlight_puuids": ["p1"],
                }
            },
        )
        client = Mock()
        client.match.side_effect = RiotAPIError("HTTP 403", status_code=403)

        for queue_id in (2400, 700, 720):
            with self.subTest(queue_id=queue_id):
                poll.finished_live_match_payloads["NA1_123"]["game"]["gameQueueConfigId"] = queue_id
                with (
                    patch_all("get_client", ("tracker_league", "tracker_tft"), return_value=client),
                    patch("bot_app.tracker_league.time.time", return_value=1_700_000_000),
                ):
                    match = _fetch_matches([poll])["NA1_123"]

                # Short games must not become negative after the correction.
                with (
                    patch_all("get_client", ("tracker_league", "tracker_tft"), return_value=client),
                    patch("bot_app.tracker_league.time.time", return_value=1_699_999_060),
                ):
                    short_match = _fetch_matches([poll])["NA1_123"]
                self.assertEqual(short_match["info"]["estimatedGameDuration"], 0)
                self.assertEqual(match["info"]["queueId"], queue_id)
                self.assertTrue(match["info"]["resultUnavailable"])
                self.assertEqual(match["info"]["estimatedGameDuration"], 880)
                self.assertEqual(
                    match["info"]["participants"], [{"puuid": "p1", "championId": 22}]
                )
                self.assertEqual(
                    match["liveGameSnapshot"]["game"]["gameQueueConfigId"], queue_id
                )

    def test_finished_clash_other_errors_retry_and_available_results_survive(self) -> None:
        """Retired Clash 403/404 get notices; transient errors retry and real results survive."""
        account = Account("1", "p1", "NA1", "Player#NA1")
        client = Mock()
        for queue_id in (700, 720):
            payload = {"game": {"gameQueueConfigId": queue_id}}
            poll = _AccountPoll(
                account, PlayerState(), ["NA1_123"],
                expected_pending_match_ids={"NA1_123"},
                finished_live_match_payloads={"NA1_123": payload},
            )
            with self.subTest(queue_id=queue_id, status=404), patch_all(
                "get_client", ("tracker_league", "tracker_tft"), return_value=client
            ):
                client.match.side_effect = RiotAPIError("HTTP 404", status_code=404)
                result = _fetch_matches([poll])["NA1_123"]
                self.assertTrue(result["info"]["resultUnavailable"])
                self.assertEqual(result["info"]["queueId"], queue_id)
            for status in (429, 500):
                with self.subTest(queue_id=queue_id, status=status), patch_all(
                    "get_client", ("tracker_league", "tracker_tft"), return_value=client
                ):
                    client.match.side_effect = RiotAPIError("HTTP error", status_code=status)
                    self.assertEqual(_fetch_matches([poll]), {})
            with self.subTest(queue_id=queue_id, status=200), patch_all(
                "get_client", ("tracker_league", "tracker_tft"), return_value=client
            ):
                client.match.side_effect = None
                client.match.return_value = _match("NA1_123", queue_id=queue_id)
                self.assertIs(_fetch_matches([poll])["NA1_123"], client.match.return_value)

    def test_active_lobby_403_does_not_claim_the_game_finished(self) -> None:
        """The same denied endpoint is inconclusive while Spectator says live."""
        account = Account("1", "p1", "NA1", "Player#NA1")
        poll = _AccountPoll(
            account,
            PlayerState(),
            ["NA1_123"],
            {"NA1_123": "Player#NA1"},
            {"NA1_123"},
        )
        client = Mock()
        client.match.side_effect = RiotAPIError("HTTP 403", status_code=403)

        with patch_all("get_client", ("tracker_league", "tracker_tft"), return_value=client):
            self.assertEqual(_fetch_matches([poll]), {})

    def test_normal_history_404_remains_a_warning(self) -> None:
        """A listed completed match disappearing from Match-V5 is unexpected."""
        account = Account("1", "p1", "NA1", "Player#NA1")
        polls = [_AccountPoll(account, PlayerState(), ["NA1_123"])]
        client = Mock()
        client.match.side_effect = RiotAPIError("HTTP 404", status_code=404)

        with patch_all("get_client", ("tracker_league", "tracker_tft"), return_value=client), self.assertLogs(
            "bot_app.tracker_league", level="WARNING"
        ) as logs:
            _fetch_matches(polls)

        self.assertIn("Could not fetch match NA1_123 for Player#NA1", logs.output[0])

    def test_live_lobby_candidate_only_attributes_actual_participants(self) -> None:
        """A shared fallback candidate is not routed through unrelated accounts."""
        playing = Account("1", "p1", "NA1", "Player#NA1")
        unrelated = Account("2", "p2", "NA1", "Other#NA1")
        states = {"1": PlayerState(), "2": PlayerState()}
        match = _match("NA1_123", queue_id=2400)
        polls = [
            _AccountPoll(playing, states["1"], ["NA1_123"]),
            _AccountPoll(unrelated, states["2"], ["NA1_123"]),
        ]

        with (
            patch_all("load_accounts", ("tracker_ranks", "tracker_league"), return_value={"1": playing, "2": unrelated}),
            patch("bot_app.tracker_league.load_teammates", return_value={}),
            patch_all("load_tracker_state", ("tracker_ranks", "tracker_league"), return_value=states),
            patch("bot_app.tracker_league._poll_accounts", return_value=polls),
            patch("bot_app.tracker_league._fetch_matches", return_value={"NA1_123": match}),
            patch_all("save_tracker_state", ("tracker_ranks", "tracker_league")),
            patch("bot_app.announce_formatting.ddragon.catalog", return_value=None),
        ):
            announcements = collect_new_matches()

        self.assertEqual(len(announcements), 1)
        self.assertEqual(announcements[0].highlight_puuids, {"p1"})
        from bot_app.store import load_processed_match_ids

        self.assertEqual(load_processed_match_ids(), {"NA1_123"})
        self.assertEqual(states["1"].matches, [])
        self.assertEqual(states["2"].matches, [])

    def test_nonranked_match_includes_linked_teammate_without_rank_lookup(self) -> None:
        """Mayhem participants remain in the completed summary without LP data."""
        account = Account("1", "p1", "NA1", "Player#NA1")
        teammate = Account("2", "mate", "NA1", "Mate#NA1")
        state = PlayerState()
        match = _match("NA1_1", queue_id=2400)
        match["info"]["participants"].append({"puuid": "mate", "win": True})
        poll = _AccountPoll(account, state, ["NA1_1"])
        with (
            patch_all("load_accounts", ("tracker_ranks", "tracker_league"), return_value={"1": account}),
            patch("bot_app.tracker_league.load_teammates", return_value={"mate": teammate}),
            patch_all("load_tracker_state", ("tracker_ranks", "tracker_league"), return_value={"1": state}),
            patch("bot_app.tracker_league._poll_accounts", return_value=[poll]),
            patch("bot_app.tracker_league._fetch_matches", return_value={"NA1_1": match}),
            patch_all("fetch_ranks", ("tracker_ranks", "tracker_league")) as ranks,
            patch_all("save_tracker_state", ("tracker_ranks", "tracker_league")),
            patch("bot_app.announce_formatting.ddragon.catalog", return_value=None),
            patch("bot_app.announce_formatting.emoji_lookup.champion_emoji", return_value=None),
        ):
            announcement, = collect_new_matches()
        self.assertIn("[Mate](", announcement.text)
        self.assertEqual(announcement.highlight_puuids, {"p1", "mate"})
        ranks.assert_not_called()

    def test_ranked_match_attributes_live_baseline_lp_change_to_teammate(self) -> None:
        """A teammate in a tracked lobby gets the LP delta captured at game start."""
        account = Account("1", "p1", "NA1", "Player#NA1")
        teammate = Account("2", "mate", "NA1", "Mate#NA1")
        teammate_state = PlayerState(
            ranks={SOLO_QUEUE_ID: RankSnapshot("GOLD", "II", 20, 5, 4)}
        )
        state = {"1": PlayerState(), "teammate:mate": teammate_state}
        match = _match("NA1_1")
        match["info"]["participants"].append({"puuid": "mate", "win": True})
        poll = _AccountPoll(account, state["1"], ["NA1_1"])
        captured = []

        def formatted(match, players, **kwargs):
            captured.extend(players)
            return MatchAnnouncement("ok", "Victory", match, {p.puuid for p in players})

        with (
            patch_all("load_accounts", ("tracker_ranks", "tracker_league"), return_value={"1": account}),
            patch("bot_app.tracker_league.load_teammates", return_value={"mate": teammate}),
            patch_all("load_tracker_state", ("tracker_ranks", "tracker_league"), return_value=state),
            patch("bot_app.tracker_league._poll_accounts", return_value=[poll]),
            patch("bot_app.tracker_league._fetch_matches", return_value={"NA1_1": match}),
            patch_all(
                "fetch_ranks", ("tracker_ranks", "tracker_league"),
                side_effect=[
                    {SOLO_QUEUE_ID: RankSnapshot("GOLD", "II", 35, 6, 4)},
                    {SOLO_QUEUE_ID: RankSnapshot("GOLD", "II", 38, 6, 4)},
                ],
            ),
            patch_all("format_match", ("tracker_league", "tracker_tft"), side_effect=formatted),
            patch_all("save_tracker_state", ("tracker_ranks", "tracker_league")),
        ):
            collect_new_matches()

        mate = next(player for player in captured if player.puuid == "mate")
        self.assertEqual(mate.lp_change, "+18 LP")
        self.assertEqual(teammate_state.ranks[SOLO_QUEUE_ID].lp, 38)

    def test_non_ranked_queues_announced_without_rank_changes(self) -> None:
        """Every non-ranked queue uses the real formatter without LP writes."""
        account = Account("1", "p1", "NA1", "Player#NA1")
        for queue_id, expected_count, label in (
            (480, 1, "Swiftplay"),
            (710, 1, "Ranked 5s"),
            (400, 1, "Normal (Draft)"),
            (430, 1, "Normal (Blind)"),
            (450, 1, "ARAM"),
            (2400, 1, "ARAM: Mayhem"),
            (9999, 1, "Queue 9999"),
        ):
            with self.subTest(queue_id=queue_id):
                state = PlayerState()
                match = _match("NA1_1", queue_id=queue_id)
                poll = _AccountPoll(account, state, ["NA1_1"])
                with (
                    patch_all("load_accounts", ("tracker_ranks", "tracker_league"), return_value={"1": account}),
                    patch_all("load_tracker_state", ("tracker_ranks", "tracker_league"), return_value={"1": state}),
                    patch("bot_app.tracker_league._poll_accounts", return_value=[poll]),
                    patch("bot_app.tracker_league._fetch_matches", return_value={"NA1_1": match}),
                    patch_all("fetch_ranks", ("tracker_ranks", "tracker_league")) as ranks,
                    patch_all("save_tracker_state", ("tracker_ranks", "tracker_league")),
                    patch("bot_app.announce_formatting.ddragon.catalog", return_value=None),
                ):
                    announcements = collect_new_matches()
                self.assertEqual(len(announcements), expected_count)
                if announcements:
                    self.assertIn(label, announcements[0].text)
                ranks.assert_not_called()
                self.assertEqual(state.ranks, {})
                from bot_app.store import load_processed_match_ids

                self.assertEqual(load_processed_match_ids(), {"NA1_1"})

    def test_ranked_flex_match_is_announced(self) -> None:
        """Verify that Ranked Flex matches use the ranked announcement path."""
        account = Account("1", "p1", "NA1", "Player#NA1")
        state = PlayerState(ranks={FLEX_QUEUE_ID: RankSnapshot("GOLD", "II", 20)})
        poll = _AccountPoll(account, state, ["NA1_FLEX_1"])
        announcement = MatchAnnouncement("flex", "Victory", _match("NA1_FLEX_1", queue_id=FLEX_QUEUE_ID), {"p1"})

        with (
            patch_all("load_accounts", ("tracker_ranks", "tracker_league"), return_value={"1": account}),
            patch_all("load_tracker_state", ("tracker_ranks", "tracker_league"), return_value={"1": state}),
            patch("bot_app.tracker_league._poll_accounts", return_value=[poll]),
            patch(
                "bot_app.tracker_league._fetch_matches",
                return_value={"NA1_FLEX_1": _match("NA1_FLEX_1", queue_id=FLEX_QUEUE_ID)},
            ),
            patch_all("fetch_ranks", ("tracker_ranks", "tracker_league"), return_value={FLEX_QUEUE_ID: RankSnapshot("GOLD", "I", 10)}),
            patch_all("format_match", ("tracker_league", "tracker_tft"), return_value=announcement),
            patch_all("save_tracker_state", ("tracker_ranks", "tracker_league")),
        ):
            announcements = collect_new_matches()

        self.assertEqual(announcements, [announcement])
        from bot_app.store import load_processed_match_ids

        self.assertEqual(load_processed_match_ids(), {"NA1_FLEX_1"})

    def test_startup_requests_every_league_account(self) -> None:
        """Every tracked account is requested; saved baselines are not overwritten."""
        before = RankSnapshot("GOLD", "II", 20, 5, 4)
        after = RankSnapshot("GOLD", "II", 40, 6, 4)
        accounts = {key: Account(key, f"p{key}", "NA1", f"P{key}#NA1") for key in "123"}
        state = {
            "1": PlayerState(ranks={SOLO_QUEUE_ID: before, FLEX_QUEUE_ID: RankSnapshot()}),
            "2": PlayerState(ranks={SOLO_QUEUE_ID: before}),
        }
        with (
            patch_all("load_accounts", ("tracker_ranks", "tracker_league"), return_value=accounts),
            patch_all("load_tracker_state", ("tracker_ranks", "tracker_league"), return_value=state),
            patch_all(
                "fetch_ranks", ("tracker_ranks", "tracker_league"),
                return_value={SOLO_QUEUE_ID: after, FLEX_QUEUE_ID: after},
            ) as fetch,
            patch_all("save_tracker_state", ("tracker_ranks", "tracker_league")) as save,
        ):
            self.assertEqual(update_all_rank_snapshots(), (3, 0))
            self.assertEqual(sorted(c.args[0] for c in fetch.call_args_list), ["p1", "p2", "p3"])
            save.assert_called_once_with(state)
            fetch.reset_mock()
            self.assertEqual(update_all_rank_snapshots(), (3, 0))
            self.assertEqual(fetch.call_count, 3)
            save.assert_called_once()
        self.assertEqual(state["1"].ranks[SOLO_QUEUE_ID], before)
        self.assertEqual(state["2"].ranks, {SOLO_QUEUE_ID: before, FLEX_QUEUE_ID: after})

    def test_startup_ranks_keep_their_background_priority(self) -> None:
        """Startup requests stay behind commands inside the worker threads."""
        accounts = {key: Account(key, f"p{key}", "NA1", f"P{key}#NA1") for key in "12"}
        seen = []

        def fetch(*_args):
            """Record the priority this worker runs at."""
            seen.append(current_priority())
            return {}

        with (
            patch("bot_app.tracker_ranks.load_accounts", return_value=accounts),
            patch("bot_app.tracker_ranks.load_tracker_state", return_value={}),
            patch("bot_app.tracker_ranks.fetch_ranks", side_effect=fetch),
            background_requests(),
        ):
            update_all_rank_snapshots()
        self.assertEqual(seen, [RequestPriority.BACKGROUND] * 2)

    def test_back_to_back_games_are_announced_and_resync_rank(self) -> None:
        """Verify that back to back games are announced and resync rank."""
        account = Account("1", "p1", "NA1", "Player#NA1")
        state = PlayerState(ranks={SOLO_QUEUE_ID: RankSnapshot("GOLD", "II", 20, 5, 4)})
        poll = _AccountPoll(account, state, ["NA1_1", "NA1_2"])
        saved = {}

        def formatted(match, players, **kwargs):
            """Handle formatted."""
            self.assertEqual(len(players), 1)
            return MatchAnnouncement("ok", "Victory", match, {"p1"})

        with (
            patch_all("load_accounts", ("tracker_ranks", "tracker_league"), return_value={"1": account}),
            patch_all("load_tracker_state", ("tracker_ranks", "tracker_league"), return_value={"1": state}),
            patch("bot_app.tracker_league._poll_accounts", return_value=[poll]),
            patch(
                "bot_app.tracker_league._fetch_matches",
                return_value={"NA1_1": _match("NA1_1"), "NA1_2": _match("NA1_2")},
            ),
            patch_all(
                "fetch_ranks", ("tracker_ranks", "tracker_league"),
                return_value={SOLO_QUEUE_ID: RankSnapshot("GOLD", "I", 10, 7, 4)},
            ),
            patch_all("format_match", ("tracker_league", "tracker_tft"), side_effect=formatted),
            patch_all(
                "save_tracker_state", ("tracker_ranks", "tracker_league"),
                side_effect=lambda value: saved.update(value),
            ),
        ):
            announcements = collect_new_matches()

        self.assertEqual(len(announcements), 2)
        self.assertEqual(state.ranks[SOLO_QUEUE_ID].division, "I")
        self.assertIsNone(state.history[SOLO_QUEUE_ID][-1]["d"])
        from bot_app.store import load_processed_match_ids

        self.assertEqual(load_processed_match_ids(), {"NA1_1", "NA1_2"})
        self.assertIn("1", saved)

    def test_unfinished_match_is_retried_without_moving_baseline(self) -> None:
        """Verify that unfinished match is retried without moving baseline."""
        account = Account("1", "p1", "NA1", "Player#NA1")
        before = RankSnapshot("GOLD", "II", 20, 5, 4)
        state = PlayerState(ranks={SOLO_QUEUE_ID: before})
        poll = _AccountPoll(account, state, ["NA1_1"])
        with (
            patch_all("load_accounts", ("tracker_ranks", "tracker_league"), return_value={"1": account}),
            patch_all("load_tracker_state", ("tracker_ranks", "tracker_league"), return_value={"1": state}),
            patch("bot_app.tracker_league._poll_accounts", return_value=[poll]),
            patch(
                "bot_app.tracker_league._fetch_matches",
                return_value={"NA1_1": _match("NA1_1", finished=False)},
            ),
            patch_all(
                "fetch_ranks", ("tracker_ranks", "tracker_league"),
                return_value={SOLO_QUEUE_ID: RankSnapshot("GOLD", "II", 40)},
            ),
            patch_all("format_match", ("tracker_league", "tracker_tft"), return_value=None),
            patch_all("save_tracker_state", ("tracker_ranks", "tracker_league")),
        ):
            self.assertEqual(collect_new_matches(), [])
        self.assertEqual(state.matches, [])
        self.assertEqual(state.ranks[SOLO_QUEUE_ID], before)

    def test_finished_malformed_match_does_not_duplicate_history(self) -> None:
        """Verify that finished malformed match does not duplicate history."""
        account = Account("1", "p1", "NA1", "Player#NA1")
        before = RankSnapshot("GOLD", "II", 20, 5, 4)
        state = PlayerState(ranks={SOLO_QUEUE_ID: before})
        malformed = _match("NA1_1")
        malformed["info"]["participants"] = [{"puuid": "someone-else", "win": True}]

        def run_once():
            """Handle once."""
            poll = _AccountPoll(account, state, ["NA1_1"])
            with (
                patch_all("load_accounts", ("tracker_ranks", "tracker_league"), return_value={"1": account}),
                patch_all("load_tracker_state", ("tracker_ranks", "tracker_league"), return_value={"1": state}),
                patch("bot_app.tracker_league._poll_accounts", return_value=[poll]),
                patch(
                    "bot_app.tracker_league._fetch_matches", return_value={"NA1_1": malformed}
                ),
                patch_all("fetch_ranks", ("tracker_ranks", "tracker_league")) as fetch,
                patch_all("save_tracker_state", ("tracker_ranks", "tracker_league")),
                patch("bot_app.announce_formatting.ddragon.catalog", return_value=None),
            ):
                self.assertEqual(collect_new_matches(), [])
                fetch.assert_not_called()

        run_once()
        run_once()
        self.assertEqual(state.history.get(SOLO_QUEUE_ID, []), [])
        self.assertEqual(state.ranks[SOLO_QUEUE_ID], before)


class LivePollTests(unittest.TestCase):
    def setUp(self) -> None:
        _LOBBIES.clear()
        self.addCleanup(_LOBBIES.clear)

    def test_mayhem_summary_includes_linked_teammates_without_polling_them(self) -> None:
        """Non-ranked teammates survive formatting and saved live payloads."""
        from bot_app.announcement_models import live_game_announcement_payload

        account = Account("1", "p1", "NA1", "Player#NA1")
        teammate = Account("2", "mate", "NA1", "Mate#NA1")
        absent = Account("3", "absent", "NA1", "Absent#NA1")
        for queue_id in (2400, SOLO_QUEUE_ID):
            with self.subTest(queue_id=queue_id):
                game = {
                    "gameId": 123,
                    "gameQueueConfigId": queue_id,
                    "participants": [
                        {"puuid": "p1", "championId": 1},
                        {"puuid": "mate", "championId": 2},
                    ],
                }
                client = Mock()
                client.active_game.return_value = game
                client.match.return_value = None
                with (
                    patch_all("load_accounts", ("tracker_ranks", "tracker_league"), return_value={"1": account}),
                    patch("bot_app.tracker_league.load_teammates", return_value={"mate": teammate, "absent": absent}),
                    patch_all("load_live_game_state", ("tracker_league", "tracker"), return_value={}),
                    patch_all("load_tracker_state", ("tracker_ranks", "tracker_league"), return_value={}),
                    patch_all("get_client", ("tracker_league", "tracker_tft"), return_value=client),
                    patch_all("fetch_ranks", ("tracker_ranks", "tracker_league"), return_value=None) as ranks,
                    patch("bot_app.announce_formatting.fetch_rank", return_value=None),
                    patch("bot_app.tracker_league.save_live_game_state"),
                    patch_all("save_tracker_state", ("tracker_ranks", "tracker_league")) as save_ranks,
                    patch("bot_app.announce_formatting.ddragon.catalog", return_value=None),
                    patch("bot_app.announce_formatting.emoji_lookup.champion_emoji", return_value=None),
                ):
                    announcement, = collect_new_live_games()
                self.assertIn("Mate#NA1", announcement.text)
                self.assertNotIn("Absent#NA1", announcement.text)
                self.assertEqual(announcement.highlight_puuids, {"p1", "mate"})
                payload = live_game_announcement_payload(announcement)
                self.assertEqual(set(payload["highlight_puuids"]), {"p1", "mate"})
                client.active_game.assert_called_once_with("p1", "NA1")
                save_ranks.assert_not_called()
                if queue_id == 2400:
                    ranks.assert_not_called()

    def test_ranked_live_lobby_saves_teammate_lp_baseline(self) -> None:
        """A teammate's starting LP is persisted when the shared lobby is announced."""
        account = Account("1", "p1", "NA1", "Player#NA1")
        teammate = Account("2", "mate", "NA1", "Mate#NA1")
        game = {
            "gameId": 123,
            "gameQueueConfigId": SOLO_QUEUE_ID,
            "participants": [{"puuid": "p1"}, {"puuid": "mate"}],
        }
        client = Mock()
        client.active_game.return_value = game
        client.match.return_value = None
        saved = {}

        def formatted(game, players):
            self.assertEqual({player.puuid for player in players}, {"p1", "mate"})
            return Mock()

        with (
            patch_all("load_accounts", ("tracker_ranks", "tracker_league"), return_value={"1": account}),
            patch("bot_app.tracker_league.load_teammates", return_value={"mate": teammate}),
            patch_all("load_live_game_state", ("tracker_league", "tracker"), return_value={}),
            patch_all("load_tracker_state", ("tracker_ranks", "tracker_league"), return_value={}),
            patch_all("get_client", ("tracker_league", "tracker_tft"), return_value=client),
            patch_all(
                "fetch_ranks", ("tracker_ranks", "tracker_league"),
                return_value={
                    SOLO_QUEUE_ID: RankSnapshot("GOLD", "II", 20, 5, 4)
                },
            ),
            patch("bot_app.tracker_league.save_live_game_state"),
            patch_all(
                "save_tracker_state", ("tracker_ranks", "tracker_league"),
                side_effect=lambda value: saved.update(value),
            ),
            patch_all("format_live_game", ("tracker_league", "tracker_tft"), side_effect=formatted),
        ):
            self.assertEqual(len(collect_new_live_games()), 1)

        self.assertEqual(
            saved["teammate:mate"].ranks[SOLO_QUEUE_ID].lp,
            20,
        )

    def test_shared_new_lobby_is_verified_only_once(self) -> None:
        """Several tracked players in one lobby share one completion check."""
        accounts = {
            "1": Account("1", "p1", "NA1", "One#NA1"),
            "2": Account("2", "p2", "NA1", "Two#NA1"),
        }
        game = {
            "gameId": 123,
            "participants": [{"puuid": "p1"}, {"puuid": "p2"}],
        }
        client = Mock()
        client.active_game.return_value = game
        client.match.return_value = None
        announcement = Mock()
        with (
            patch_all("load_accounts", ("tracker_ranks", "tracker_league"), return_value=accounts),
            patch_all("load_live_game_state", ("tracker_league", "tracker"), return_value={}),
            patch_all("get_client", ("tracker_league", "tracker_tft"), return_value=client),
            patch("bot_app.tracker_league.save_live_game_state"),
            patch_all("format_live_game", ("tracker_league", "tracker_tft"), return_value=announcement),
        ):
            self.assertEqual(collect_new_live_games(), [announcement])
        client.match.assert_called_once_with("NA1_123", "NA1")

    def test_finished_game_seen_on_startup_is_not_announced_as_live(self) -> None:
        """Verify that a completed game discovered after downtime skips live post."""
        account = Account("1", "p1", "NA1", "Player#NA1")
        client = Mock()
        client.active_game.return_value = {
            "gameId": 123,
            "participants": [{"puuid": "p1"}],
        }
        client.match.return_value = _match("NA1_123")
        with (
            patch_all("load_accounts", ("tracker_ranks", "tracker_league"), return_value={"1": account}),
            patch_all("load_live_game_state", ("tracker_league", "tracker"), return_value={}),
            patch_all("get_client", ("tracker_league", "tracker_tft"), return_value=client),
            patch("bot_app.tracker_league.save_live_game_state"),
            patch_all("format_live_game", ("tracker_league", "tracker_tft")) as format_live,
        ):
            self.assertEqual(collect_new_live_games(), [])
        format_live.assert_not_called()

    def test_removed_accounts_are_pruned_from_live_state(self) -> None:
        """Removed accounts and finished lobbies both leave the live state."""
        account = Account("1", "p1", "NA1", "Player#NA1")
        client = Mock()
        client.active_game.return_value = None
        with (
            patch_all("load_accounts", ("tracker_ranks", "tracker_league"), return_value={"1": account}),
            patch_all(
                "load_live_game_state", ("tracker_league", "tracker"),
                return_value={"1": "NA1:1", "gone": "NA1:2"},
            ),
            patch_all("get_client", ("tracker_league", "tracker_tft"), return_value=client),
            patch("bot_app.tracker_league.save_live_game_state") as save,
        ):
            self.assertEqual(collect_new_live_games(), [])
        # "gone" is no longer tracked and "1" is confirmed out of any game.
        save.assert_called_once_with({})

    def test_poll_and_announce_deletes_the_live_post_then_announces(self) -> None:
        """A finished match's live post is deleted first, then the result posted."""
        from bot_app.tracker import poll_and_announce

        announced = MatchAnnouncement("t", "Victory", _match("EUW1_9"), {"p1"})
        calls: list[str] = []
        delete = AsyncMock(side_effect=lambda *a, **k: calls.append("delete"))
        publish = AsyncMock(side_effect=lambda *a, **k: calls.append("publish"))
        with (
            patch(
                "bot_app.tracker.resolve_announcement_channel",
                new=AsyncMock(return_value=Mock()),
            ),
            patch(
                "bot_app.tracker.collect_new_matches", return_value=[announced]
            ),
            patch("bot_app.tracker.collect_new_tft_matches", return_value=[]),
            patch("bot_app.tracker.publish", new=publish),
            patch("bot_app.tracker.delete_live_game_messages", new=delete),
        ):
            asyncio.run(poll_and_announce(Mock()))
        delete.assert_awaited_once()
        self.assertEqual(delete.await_args.args[1], ["EUW1:9"])
        self.assertEqual(calls, ["delete", "publish"])

    def test_stale_live_game_message_keys_are_those_missing_from_live_state(self) -> None:
        from bot_app.tracker import _stale_live_game_message_keys

        with (
            patch_all(
                "load_live_game_state", ("tracker_league", "tracker"),
                return_value={"1": "NA1:1"},
            ),
            patch_all(
                "load_live_game_messages", ("tracker_league", "tracker"),
                return_value={"NA1:1": [[1, 2]], "NA1:2": [[3, 4]]},
            ),
        ):
            self.assertEqual(_stale_live_game_message_keys(), ["NA1:2"])

    def test_transient_active_game_failure_keeps_the_live_key(self) -> None:
        """A failed active-game lookup must not retire a still-running lobby."""
        account = Account("1", "p1", "NA1", "Player#NA1")
        client = Mock()
        client.active_game.side_effect = RiotAPIError("boom")
        with (
            patch_all("load_accounts", ("tracker_ranks", "tracker_league"), return_value={"1": account}),
            patch_all(
                "load_live_game_state", ("tracker_league", "tracker"),
                return_value={"1": "NA1:1"},
            ),
            patch_all("get_client", ("tracker_league", "tracker_tft"), return_value=client),
            patch("bot_app.tracker_league.save_live_game_state") as save,
        ):
            self.assertEqual(collect_new_live_games(), [])
        save.assert_not_called()


class RunningLobbyTests(unittest.TestCase):
    """Results are requested when a game ends, not while it is running."""

    def setUp(self) -> None:
        _LOBBIES.clear()
        self.addCleanup(_LOBBIES.clear)
        self.now = 1000.0
        self.account = Account("1", "p1", "NA1", "Player#NA1")
        self.live_state = {}
        self.messages = {}
        self.snapshots = {}
        self.client = Mock()
        self.client.match_ids.return_value = []
        self.client.match.return_value = None

        def save(state):
            self.live_state = dict(state)

        for target, replacement in {
            "get_client": Mock(return_value=self.client),
            "get_settings": Mock(return_value=Mock(poll_interval_seconds=120)),
            "load_accounts": Mock(return_value={"1": self.account}),
            "load_teammates": Mock(return_value={}),
            "load_tracker_state": Mock(return_value={}),
            "load_live_game_state": Mock(side_effect=lambda: dict(self.live_state)),
            "save_live_game_state": Mock(side_effect=save),
            "load_live_game_messages": Mock(side_effect=lambda: self.messages),
            "load_live_game_snapshots": Mock(side_effect=lambda: self.snapshots),
            "load_embed_button_states": Mock(return_value=[]),
            "format_live_game": Mock(return_value=None),
            "time.monotonic": Mock(side_effect=lambda: self.now),
        }.items():
            patcher = patch(f"bot_app.tracker_league.{target}", new=replacement)
            patcher.start()
            self.addCleanup(patcher.stop)

    def live_poll(self, queue_id=SOLO_QUEUE_ID, *, playing=True) -> None:
        self.client.active_game.return_value = (
            {"gameId": 123, "gameQueueConfigId": queue_id, "participants": [{"puuid": "p1"}]}
            if playing
            else None
        )
        collect_new_live_games()

    def candidates(self) -> list:
        return _poll_accounts({"1": self.account}, {"1": PlayerState()}, set())[0].new_match_ids

    def test_no_result_request_until_the_game_ends(self) -> None:
        for queue_id in (SOLO_QUEUE_ID, 2400):
            with self.subTest(queue_id=queue_id):
                _LOBBIES.clear()
                self.live_poll(queue_id)
                self.now += 80
                self.assertEqual(self.candidates(), [])
                self.live_poll(playing=False)
                self.assertEqual(self.candidates(), ["NA1_123"])

    def test_ended_lobby_requests_stop_after_a_few_polls(self) -> None:
        self.live_poll()
        self.live_poll(playing=False)
        self.assertEqual([self.candidates() for _ in range(4)], [["NA1_123"]] * 3 + [[]])

    def test_clash_results_are_still_requested_while_live(self) -> None:
        for queue_id in (700, 720):
            with self.subTest(queue_id=queue_id):
                _LOBBIES.clear()
                self.live_poll(queue_id)
                self.assertEqual(self.candidates(), ["NA1_123"])

    def test_history_always_surfaces_a_finished_game(self) -> None:
        """A live record that is simply wrong cannot hide a listed match."""
        self.live_poll()
        self.client.match_ids.return_value = ["NA1_123"]
        self.assertEqual(self.candidates(), ["NA1_123"])

    def test_unconfirmed_live_records_are_not_trusted(self) -> None:
        """After a restart or failed live polls the result is requested."""
        self.live_state = {"1": "NA1:123"}
        self.assertEqual(self.candidates(), ["NA1_123"])
        self.live_poll()
        self.assertEqual(self.candidates(), [])
        self.now += 241
        self.assertEqual(self.candidates(), ["NA1_123"])

    def test_a_lobby_live_for_over_an_hour_is_requested_again(self) -> None:
        for _ in range(31):
            self.live_poll()
            self.now += 120
        self.assertEqual(self.candidates(), ["NA1_123"])

    def test_ended_mayhem_keeps_its_saved_completion_payload(self) -> None:
        """The completion notice needs the saved lobby, not a bare match id."""
        self.live_poll(2400)
        payload = {"game": {"gameQueueConfigId": 2400}, "highlight_puuids": ["p1"]}
        self.messages, self.snapshots = {"NA1:123": [[1, 2]]}, {"NA1:123": payload}
        self.live_poll(playing=False)
        polls = _poll_accounts({"1": self.account}, {"1": PlayerState()}, set())
        self.assertEqual(polls[0].new_match_ids, ["NA1_123"])
        self.assertEqual(polls[0].finished_live_match_payloads, {"NA1_123": payload})
        self.client.match.side_effect = RiotAPIError("HTTP 403", status_code=403)
        self.assertTrue(_fetch_matches(polls)["NA1_123"]["info"]["resultUnavailable"])


class TftPollTests(unittest.TestCase):
    def test_first_tft_poll_seeds_history_without_backfill(self) -> None:
        account = Account("1", "p1", "NA1", "Player#NA1")
        state = TftPlayerState()
        client = Mock()
        client.tft_match_ids.return_value = ["NA1_2", "NA1_1"]
        with (
            patch_all("load_tft_accounts", ("tracker_ranks", "tracker_tft"), return_value={"1": account}),
            patch_all("load_tft_tracker_state", ("tracker_ranks", "tracker_tft"), return_value={"1": state}),
            patch_all("get_client", ("tracker_league", "tracker_tft"), return_value=client),
            patch_all("save_tft_tracker_state", ("tracker_ranks", "tracker_tft")) as save,
        ):
            self.assertEqual(collect_new_tft_matches(), [])
        self.assertEqual(state.matches, ["NA1_2", "NA1_1"])
        save.assert_called_once()
        client.tft_match.assert_not_called()

    def test_startup_seeds_missing_tft_rank_baseline(self) -> None:
        """A tracked TFT account with no baseline gets one seeded at startup."""
        account = Account("1", "p1", "NA1", "Player#NA1")
        state = {"1": TftPlayerState(matches=["NA1_1"], initialized=True)}
        current = RankSnapshot("EMERALD", "III", 28, wins=30, losses=19)
        with (
            patch_all("load_tft_accounts", ("tracker_ranks", "tracker_tft"), return_value={"1": account}),
            patch_all("load_tft_tracker_state", ("tracker_ranks", "tracker_tft"), return_value=state),
            patch_all("fetch_tft_rank", ("tracker_ranks", "tracker_tft"), return_value=current) as fetch_rank,
            patch_all("save_tft_tracker_state", ("tracker_ranks", "tracker_tft")) as save,
        ):
            self.assertEqual(update_all_tft_rank_snapshots(), (1, 0))
        fetch_rank.assert_called_once_with("p1", "NA1")
        self.assertEqual(state["1"].rank, current)
        save.assert_called_once()

    def test_startup_never_overwrites_an_existing_tft_baseline(self) -> None:
        """An account whose rank a real game already moved is left untouched."""
        account = Account("1", "p1", "NA1", "Player#NA1")
        before = RankSnapshot("EMERALD", "III", 28)
        state = {"1": TftPlayerState(matches=["NA1_1"], initialized=True, rank=before)}
        with (
            patch_all("load_tft_accounts", ("tracker_ranks", "tracker_tft"), return_value={"1": account}),
            patch_all("load_tft_tracker_state", ("tracker_ranks", "tracker_tft"), return_value=state),
            patch_all(
                "fetch_tft_rank", ("tracker_ranks", "tracker_tft"),
                return_value=RankSnapshot("EMERALD", "II", 5),
            ) as fetch_rank,
            patch_all("save_tft_tracker_state", ("tracker_ranks", "tracker_tft")) as save,
        ):
            self.assertEqual(update_all_tft_rank_snapshots(), (0, 0))
        fetch_rank.assert_not_called()
        self.assertEqual(state["1"].rank, before)
        save.assert_not_called()

    def test_unseen_tft_match_uses_shared_formatter(self) -> None:
        account = Account("1", "p1", "NA1", "Player#NA1")
        state = TftPlayerState(matches=["NA1_1"], initialized=True)
        match = {
            "info": {
                "game_datetime": 2,
                "participants": [{"puuid": "p1", "placement": 1}],
            }
        }
        announcement = MatchAnnouncement("tft", "Victory", match, {"p1"}, "tft")
        client = Mock()
        client.tft_match_ids.return_value = ["NA1_2", "NA1_1"]
        client.tft_match.return_value = match
        with (
            patch_all("load_tft_accounts", ("tracker_ranks", "tracker_tft"), return_value={"1": account}),
            patch_all("load_tft_tracker_state", ("tracker_ranks", "tracker_tft"), return_value={"1": state}),
            patch_all("get_client", ("tracker_league", "tracker_tft"), return_value=client),
            patch_all("format_match", ("tracker_league", "tracker_tft"), return_value=announcement) as formatter,
            patch_all("save_tft_tracker_state", ("tracker_ranks", "tracker_tft")),
        ):
            self.assertEqual(collect_new_tft_matches(), [announcement])
        self.assertEqual(state.matches, ["NA1_1", "NA1_2"])
        self.assertEqual(formatter.call_args.kwargs["game_type"], "tft")

    def test_ranked_tft_match_attributes_lp_change_and_persists_rank(self) -> None:
        account = Account("1", "p1", "NA1", "Player#NA1")
        state = TftPlayerState(
            matches=["NA1_1"],
            initialized=True,
            rank=RankSnapshot("GOLD", "IV", 50, wins=4, losses=3),
        )
        match = {
            "info": {
                "game_datetime": 2,
                "queue_id": 1100,
                "participants": [{"puuid": "p1", "placement": 2, "level": 9}],
            }
        }
        client = Mock()
        client.tft_match_ids.return_value = ["NA1_2", "NA1_1"]
        client.tft_match.return_value = match
        after = RankSnapshot("GOLD", "IV", 75, wins=5, losses=3)
        with (
            patch_all("load_tft_accounts", ("tracker_ranks", "tracker_tft"), return_value={"1": account}),
            patch_all("load_tft_tracker_state", ("tracker_ranks", "tracker_tft"), return_value={"1": state}),
            patch_all("get_client", ("tracker_league", "tracker_tft"), return_value=client),
            patch_all("fetch_tft_rank", ("tracker_ranks", "tracker_tft"), return_value=after) as fetch_rank,
            patch_all("save_tft_tracker_state", ("tracker_ranks", "tracker_tft")),
        ):
            announcements = collect_new_tft_matches()
        fetch_rank.assert_called_once_with("p1", "NA1")
        self.assertIn("+25 LP", announcements[0].text)
        self.assertEqual(state.rank, after)
        self.assertEqual([p["v"] for p in state.history], [after.value])
        saved = TftPlayerState.from_json(state.to_json()).history[-1]
        self.assertEqual((saved["m"], saved["d"]), ("NA1_2", 25))

    def test_ranked_tft_match_retries_a_stale_standing_without_losing_the_delta(self) -> None:
        account = Account("1", "p1", "NA1", "Player#NA1")
        before = RankSnapshot("GOLD", "IV", 50, wins=4, losses=3)
        after = RankSnapshot("GOLD", "IV", 28, wins=4, losses=4, updated_at=1120)
        state = TftPlayerState(matches=["NA1_1"], initialized=True, rank=before)
        client = Mock()
        client.tft_match_ids.return_value = ["NA1_2", "NA1_1"]
        client.tft_match.return_value = {
            "info": {
                "gameDatetime": 990_000,
                "queueId": 1100,
                "participants": [{"puuid": "p1", "placement": 7, "level": 7}],
            }
        }

        with (
            patch_all("load_tft_accounts", ("tracker_ranks", "tracker_tft"), return_value={"1": account}),
            patch_all("load_tft_tracker_state", ("tracker_ranks", "tracker_tft"), return_value={"1": state}),
            patch_all("get_client", ("tracker_league", "tracker_tft"), return_value=client),
            patch_all("fetch_tft_rank", ("tracker_ranks", "tracker_tft"), side_effect=[before, after]),
            patch_all("save_tft_tracker_state", ("tracker_ranks", "tracker_tft")) as save,
            patch("bot_app.tracker_league.time.time", return_value=1000) as clock,
        ):
            self.assertEqual(collect_new_tft_matches(), [])
            self.assertEqual(state.matches, ["NA1_1"])
            self.assertEqual(state.rank, before)
            save.assert_not_called()
            clock.return_value = 1120
            announcements = collect_new_tft_matches()
            self.assertEqual(collect_new_tft_matches(), [])

        self.assertEqual(len(announcements), 1)
        self.assertIn("-22 LP", announcements[0].text)
        self.assertEqual(announcements[0].lp_changes, {"p1": "-22 LP"})
        self.assertEqual(state.history[-1]["d"], -22)

    def test_ranked_tft_match_posts_without_lp_after_retry_window(self) -> None:
        account = Account("1", "p1", "NA1", "Player#NA1")
        before = RankSnapshot("GOLD", "IV", 50, wins=4, losses=3)
        state = TftPlayerState(matches=["NA1_1"], initialized=True, rank=before)
        client = Mock()
        client.tft_match_ids.return_value = ["NA1_2", "NA1_1"]
        client.tft_match.return_value = {
            "info": {
                "game_datetime": 1_000_000,
                "queue_id": 1100,
                "participants": [{"puuid": "p1", "placement": 4}],
            }
        }

        with (
            patch_all("load_tft_accounts", ("tracker_ranks", "tracker_tft"), return_value={"1": account}),
            patch_all("load_tft_tracker_state", ("tracker_ranks", "tracker_tft"), return_value={"1": state}),
            patch_all("get_client", ("tracker_league", "tracker_tft"), return_value=client),
            patch_all("fetch_tft_rank", ("tracker_ranks", "tracker_tft"), return_value=None),
            patch_all("save_tft_tracker_state", ("tracker_ranks", "tracker_tft")),
            patch("bot_app.tracker_league.time.time", return_value=1240),
        ):
            announcements = collect_new_tft_matches()
            self.assertEqual(collect_new_tft_matches(), [])

        self.assertEqual(len(announcements), 1)
        self.assertIn("LP change unavailable", announcements[0].text)
        self.assertEqual(announcements[0].lp_changes, {})
        self.assertEqual(state.rank, before)

    def test_multiple_ranked_tft_games_record_one_observed_standing(self) -> None:
        account = Account("1", "p1", "NA1", "Player#NA1")
        state = TftPlayerState(initialized=True)
        client = Mock()
        client.tft_match_ids.return_value = ["NA1_2", "NA1_1"]
        client.tft_match.side_effect = lambda match_id, server: {
            "info": {"queue_id": 1100, "game_datetime": int(match_id[-1]) * 1000,
                     "participants": [{"puuid": "p1", "placement": 2}]}
        }
        after = RankSnapshot("GOLD", "IV", 75, updated_at=300)
        with (
            patch_all("load_tft_accounts", ("tracker_ranks", "tracker_tft"), return_value={"1": account}),
            patch_all("load_tft_tracker_state", ("tracker_ranks", "tracker_tft"), return_value={"1": state}),
            patch_all("get_client", ("tracker_league", "tracker_tft"), return_value=client),
            patch_all("fetch_tft_rank", ("tracker_ranks", "tracker_tft"), return_value=after) as fetch,
            patch_all("save_tft_tracker_state", ("tracker_ranks", "tracker_tft")),
        ):
            announcements = collect_new_tft_matches()
            self.assertEqual(collect_new_tft_matches(), [])
        self.assertEqual(len(announcements), 2)
        self.assertTrue(all(not post.lp_changes for post in announcements))
        fetch.assert_called_once_with("p1", "NA1")
        self.assertEqual(state.history, [{"t": 300, "v": after.value, "tier": "GOLD"}])

    def test_unranked_tft_match_never_looks_up_tft_rank(self) -> None:
        account = Account("1", "p1", "NA1", "Player#NA1")
        state = TftPlayerState(matches=["NA1_1"], initialized=True)
        match = {
            "info": {
                "game_datetime": 2,
                "queue_id": 1090,
                "participants": [{"puuid": "p1", "placement": 5, "level": 8}],
            }
        }
        client = Mock()
        client.tft_match_ids.return_value = ["NA1_2", "NA1_1"]
        client.tft_match.return_value = match
        with (
            patch_all("load_tft_accounts", ("tracker_ranks", "tracker_tft"), return_value={"1": account}),
            patch_all("load_tft_tracker_state", ("tracker_ranks", "tracker_tft"), return_value={"1": state}),
            patch_all("get_client", ("tracker_league", "tracker_tft"), return_value=client),
            patch_all("fetch_tft_rank", ("tracker_ranks", "tracker_tft")) as fetch_rank,
            patch_all("save_tft_tracker_state", ("tracker_ranks", "tracker_tft")),
        ):
            collect_new_tft_matches()
        fetch_rank.assert_not_called()

    def test_tft_live_lobby_has_independent_dedupe_state(self) -> None:
        account = Account("1", "p1", "NA1", "Player#NA1")
        game = {"gameId": 123, "participants": [{"puuid": "p1"}]}
        announcement = Mock()
        client = Mock()
        client.tft_active_game.return_value = game
        client.tft_match.side_effect = RiotAPIError("still live", status_code=404)
        with (
            patch_all("load_tft_accounts", ("tracker_ranks", "tracker_tft"), return_value={"1": account}),
            patch("bot_app.tracker_tft.load_tft_live_game_state", return_value={}),
            patch_all("get_client", ("tracker_league", "tracker_tft"), return_value=client),
            patch("bot_app.tracker_tft.save_tft_live_game_state") as save,
            patch_all("format_live_game", ("tracker_league", "tracker_tft"), return_value=announcement) as formatter,
        ):
            self.assertEqual(collect_new_tft_live_games(), [announcement])
        save.assert_called_once_with({"1": "tft:NA1_123"})
        self.assertEqual(formatter.call_args.kwargs["game_type"], "tft")

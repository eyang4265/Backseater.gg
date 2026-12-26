"""Tracked players sharing one game cost few requests and get one complete post."""

import unittest
from collections import Counter
from unittest.mock import Mock, patch

import bot_app.daily_summary  # noqa: F401  (see test_tracker: import on the main thread)
from bot_app.queues import SOLO_QUEUE_ID
from bot_app.ranks import RankSnapshot
from bot_app.riot import RiotAPIError
from bot_app.store import Account, PlayerState
from bot_app.tracker_league import _LOBBIES, collect_new_live_games, collect_new_matches

STACK = ("p1", "p2", "p3", "p4", "p5")
POLL_SECONDS = 120


class FakeRiot:
    """Riot as each player would see it, counting every request."""

    def __init__(self) -> None:
        self.live = {}
        self.history = {}
        self.results = {}
        self.failing = set()
        self.failing_history = set()
        self.calls = Counter()
        self.asked = []

    def start(self, game_id, puuids, queue_id=SOLO_QUEUE_ID, hidden=()):
        """Put players in a lobby; hidden ones have no PUUID in its list."""
        game = {
            "gameId": game_id,
            "gameQueueConfigId": queue_id,
            "participants": [
                {"puuid": None if puuid in hidden else puuid} for puuid in puuids
            ],
        }
        self.live.update({puuid: game for puuid in puuids})

    def publish(self, game_id, puuids, queue_id=SOLO_QUEUE_ID, *, end=None, listed=True):
        """Make a finished result available, and list it in each history."""
        match_id = f"NA1_{game_id}"
        self.results[match_id] = {
            "metadata": {"matchId": match_id},
            "info": {
                "queueId": queue_id,
                "gameEndTimestamp": (end or game_id) * 1000,
                "participants": [{"puuid": puuid, "win": True} for puuid in puuids],
            },
        }
        if listed:
            for puuid in puuids:
                self.history.setdefault(puuid, []).insert(0, match_id)

    def finish(self, game_id, puuids, queue_id=SOLO_QUEUE_ID, **options):
        """End a lobby and publish its result."""
        for puuid in puuids:
            self.live.pop(puuid, None)
        self.publish(game_id, puuids, queue_id, **options)

    def active_game(self, puuid, _server):
        self.calls["active_game"] += 1
        self.asked.append(puuid)
        if puuid in self.failing:
            raise RiotAPIError("down")
        return self.live.get(puuid)

    def match_ids(self, puuid, _server, **_options):
        self.calls["match_ids"] += 1
        if puuid in self.failing_history:
            raise RiotAPIError("down")
        return list(self.history.get(puuid, []))

    def match(self, match_id, _server):
        self.calls["match"] += 1
        if match_id not in self.results:
            raise RiotAPIError("missing", status_code=404)
        return self.results[match_id]


class SharedLobbyCase(unittest.TestCase):
    """Both League collectors against a fake Riot and in-memory state files."""

    def setUp(self) -> None:
        _LOBBIES.clear()
        self.addCleanup(_LOBBIES.clear)
        self.now = 10_000.0
        self.riot = FakeRiot()
        self.accounts = {
            puuid: Account(puuid, puuid, "NA1", f"{puuid}#NA1") for puuid in STACK
        }
        self.live_state = {}
        self.processed = set()
        self.lp = {puuid: 10 for puuid in STACK}
        self.state = {
            puuid: PlayerState(ranks={SOLO_QUEUE_ID: self.rank(puuid)}) for puuid in STACK
        }

        def save_live(state):
            self.live_state = dict(state)

        for target, replacement in {
            "get_client": Mock(return_value=self.riot),
            "get_settings": Mock(return_value=Mock(poll_interval_seconds=POLL_SECONDS)),
            "load_accounts": Mock(side_effect=lambda: dict(self.accounts)),
            "load_teammates": Mock(return_value={}),
            "load_tracker_state": Mock(side_effect=lambda: self.state),
            "save_tracker_state": Mock(),
            "load_live_game_state": Mock(side_effect=lambda: dict(self.live_state)),
            "save_live_game_state": Mock(side_effect=save_live),
            "load_live_game_messages": Mock(return_value={}),
            "load_live_game_snapshots": Mock(return_value={}),
            "load_embed_button_states": Mock(return_value=[]),
            "load_processed_match_ids": Mock(side_effect=lambda _state: set(self.processed)),
            "remember_processed_match_ids": Mock(side_effect=self.processed.update),
            "deliveries.queue": Mock(),
            "fetch_ranks": Mock(
                side_effect=lambda puuid, _server: {SOLO_QUEUE_ID: self.rank(puuid)}
            ),
            "format_live_game": Mock(side_effect=lambda game, players: (
                game["gameId"], [player.puuid for player in players])),
            "format_match": Mock(side_effect=lambda match, players, **_options: (
                match["metadata"]["matchId"],
                {player.puuid: player.lp_change for player in players})),
            "time.monotonic": Mock(side_effect=lambda: self.now),
        }.items():
            patcher = patch(f"bot_app.tracker_league.{target}", new=replacement)
            patcher.start()
            self.addCleanup(patcher.stop)

    def rank(self, puuid):
        """The player's current standing."""
        return RankSnapshot("GOLD", "II", self.lp[puuid], 5, 4)

    def win_lp(self, amount=20, puuids=STACK):
        """Give players LP, as a finished ranked game does."""
        for puuid in puuids:
            self.lp[puuid] += amount

    def counted(self, collect):
        """Run one poll; return its posts and the requests it made."""
        self.riot.calls.clear()
        self.riot.asked.clear()
        return collect(), Counter(self.riot.calls)

    def live_poll(self):
        return self.counted(collect_new_live_games)

    def match_poll(self):
        return self.counted(collect_new_matches)

    def play(self, minutes=10):
        """Poll as the bot does while nothing changes, expecting no post."""
        for _ in range(int(minutes * 60 / POLL_SECONDS)):
            self.now += 40
            self.assertEqual(self.live_poll()[0], [])
            self.now += 80
            self.assertEqual(self.match_poll()[0], [])

    def saved_lp(self):
        """Each player's recorded LP changes as (match, change)."""
        return {
            puuid: [(entry["m"], entry["d"]) for entry in player.history.get(SOLO_QUEUE_ID, [])]
            for puuid, player in self.state.items()
        }


class SharedLiveTests(SharedLobbyCase):
    def test_new_stack_is_one_post_naming_everyone(self) -> None:
        self.riot.start(1, STACK)
        self.assertEqual(self.live_poll()[0], [(1, list(STACK))])
        self.assertEqual(self.live_state, dict.fromkeys(STACK, "NA1:1"))
        self.assertEqual(self.live_poll()[0], [])

    def test_running_stack_costs_one_live_request(self) -> None:
        self.riot.start(1, STACK)
        self.live_poll()
        posts, calls = self.live_poll()
        self.assertEqual((posts, calls), ([], {"active_game": 1}))
        self.assertEqual(self.live_state, dict.fromkeys(STACK, "NA1:1"))

    def test_next_game_of_the_same_stack_costs_one_live_request(self) -> None:
        self.riot.start(1, STACK)
        self.live_poll()
        self.riot.live.clear()
        self.assertEqual(self.live_poll()[1]["active_game"], 5)
        self.assertEqual(self.live_state, {})
        self.riot.start(2, STACK)
        posts, calls = self.live_poll()
        self.assertEqual(posts, [(2, list(STACK))])
        self.assertEqual(calls["active_game"], 1)

    def test_player_who_left_the_stack_is_followed(self) -> None:
        self.riot.start(1, STACK)
        self.live_poll()
        for leaver in ("p1", "p3"):
            with self.subTest(leaver=leaver):
                game = 10 + STACK.index(leaver)
                rest = [puuid for puuid in STACK if puuid != leaver]
                self.riot.start(game, rest)
                self.riot.start(game + 10, [leaver])
                posts, _calls = self.live_poll()
                self.assertCountEqual(posts, [(game, rest), (game + 10, [leaver])])
                self.assertEqual(self.live_state[leaver], f"NA1:{game + 10}")
                self.assertEqual(self.live_state["p5"], f"NA1:{game}")

    def test_failed_first_check_falls_back_to_the_others(self) -> None:
        self.riot.start(1, STACK)
        self.live_poll()
        self.riot.failing = {"p1"}
        _posts, calls = self.live_poll()
        self.assertEqual(calls["active_game"], 5)
        self.assertEqual(self.live_state, dict.fromkeys(STACK, "NA1:1"))

    def test_first_player_out_of_the_game_does_not_end_it_for_the_others(self) -> None:
        self.riot.start(1, STACK)
        self.live_poll()
        del self.riot.live["p1"]
        self.live_poll()
        self.assertEqual(self.live_state, dict.fromkeys(STACK[1:], "NA1:1"))

    def test_hidden_player_is_checked_directly(self) -> None:
        self.riot.start(1, STACK, hidden={"p4"})
        self.assertEqual(self.live_poll()[0], [(1, list(STACK))])
        self.assertEqual(self.live_poll()[1]["active_game"], 2)
        self.assertCountEqual(self.riot.asked, ["p1", "p4"])
        self.assertEqual(self.live_state, dict.fromkeys(STACK, "NA1:1"))

    def test_modes_players_can_leave_early_are_checked_one_by_one(self) -> None:
        for queue_id in (1700, 1750, 1840, 0, None, 99999):
            with self.subTest(queue_id=queue_id):
                _LOBBIES.clear()
                self.live_state = {}
                self.riot.start(1, STACK, queue_id)
                self.live_poll()
                self.riot.start(2, ["p3"], queue_id)
                self.assertEqual(self.live_poll()[1]["active_game"], 5)
                self.assertEqual(self.live_state["p3"], "NA1:2")

    def test_two_lobbies_cost_one_request_each(self) -> None:
        self.riot.start(1, STACK[:2])
        self.riot.start(2, STACK[2:])
        self.assertCountEqual(self.live_poll()[0], [(1, ["p1", "p2"]), (2, ["p3", "p4", "p5"])])
        self.assertEqual(self.live_poll()[1]["active_game"], 2)

    def test_same_puuid_on_another_server_is_not_assumed(self) -> None:
        self.accounts["p2"] = Account("p2", "p2", "EUW1", "p2#EUW")
        self.riot.start(1, ["p1", "p2"])
        self.live_poll()
        self.assertEqual(self.live_state, {"p1": "NA1:1", "p2": "EUW1:1"})
        self.live_poll()
        self.assertTrue({"p1", "p2"} <= set(self.riot.asked))

    def test_restart_mid_game_keeps_one_post_and_full_state(self) -> None:
        self.riot.start(1, STACK)
        self.live_poll()
        _LOBBIES.clear()
        self.assertEqual(self.live_poll()[0], [])
        self.assertEqual(self.live_state, dict.fromkeys(STACK, "NA1:1"))


class SharedResultTests(SharedLobbyCase):
    def running_stack(self, queue_id=SOLO_QUEUE_ID):
        """A stack far enough into a game for its histories to be settled."""
        self.riot.start(100, STACK, queue_id)
        self.live_poll()
        self.play()

    def test_running_stack_costs_one_history_request(self) -> None:
        self.running_stack()
        self.assertEqual(self.match_poll(), ([], {"match_ids": 1}))

    def test_everyone_is_checked_in_the_first_minutes(self) -> None:
        self.riot.start(100, STACK)
        self.live_poll()
        self.now += 80
        self.assertEqual(self.match_poll()[1]["match_ids"], 5)

    def test_checks_rotate_through_the_stack(self) -> None:
        self.running_stack()
        with patch.object(self.riot, "match_ids", return_value=[]) as listed:
            self.play()
        self.assertEqual({call.args[0] for call in listed.call_args_list}, set(STACK))

    def test_finished_stack_is_one_post_with_everyones_lp(self) -> None:
        self.running_stack()
        self.riot.finish(100, STACK)
        self.win_lp()
        self.live_poll()
        posts, calls = self.match_poll()
        self.assertEqual(posts, [("NA1_100", dict.fromkeys(STACK, "+20 LP"))])
        self.assertEqual(calls, {"match_ids": 5, "match": 1})
        self.assertEqual(self.saved_lp(), dict.fromkeys(STACK, [("NA1_100", 20)]))
        self.assertEqual(self.match_poll()[0], [])

    def test_result_seen_before_the_lobby_closes_is_not_delayed_or_partial(self) -> None:
        self.running_stack()
        self.riot.finish(100, STACK)
        self.win_lp()
        posts, calls = self.match_poll()
        self.assertEqual(posts, [("NA1_100", dict.fromkeys(STACK, "+20 LP"))])
        self.assertEqual(calls, {"match_ids": 5, "match": 1})
        self.assertEqual(self.match_poll()[0], [])

    def test_history_that_lags_for_some_still_names_everyone(self) -> None:
        self.running_stack()
        self.riot.finish(100, STACK, listed=False)
        self.win_lp()
        for puuid in STACK:
            self.riot.history[puuid] = []
        with patch.object(
            self.riot, "match_ids",
            side_effect=lambda puuid, *_a, **_k: ["NA1_100"] if puuid == "p1" else [],
        ):
            posts = self.match_poll()[0]
            for _ in range(4):
                posts += self.match_poll()[0]
        self.assertEqual(posts, [("NA1_100", dict.fromkeys(STACK, "+20 LP"))])

    def test_failed_history_check_falls_back_to_the_others(self) -> None:
        self.running_stack()
        self.riot.failing_history = {"p1", "p2", "p3", "p4"}
        self.assertEqual(self.match_poll()[1]["match_ids"], 5)

    def test_failed_early_check_never_credits_lp_to_one_game(self) -> None:
        """An unread history may hold another game, so its LP is not split out."""
        self.riot.start(100, STACK)
        self.live_poll()
        self.riot.finish(100, STACK)
        self.win_lp()
        self.riot.failing_history = {"p3"}
        self.assertEqual(
            self.match_poll()[0],
            [("NA1_100", {**dict.fromkeys(STACK, "+20 LP"), "p3": None})],
        )
        self.assertEqual(self.saved_lp()["p3"], [(None, None)])

    def test_failed_check_after_the_lobby_closed_still_credits_lp(self) -> None:
        self.running_stack()
        self.riot.finish(100, STACK)
        self.win_lp()
        self.live_poll()
        self.riot.failing_history = {"p3"}
        self.assertEqual(
            self.match_poll()[0], [("NA1_100", dict.fromkeys(STACK, "+20 LP"))]
        )

    def test_failed_check_in_a_settled_game_still_credits_lp(self) -> None:
        self.running_stack()
        self.riot.finish(100, STACK)
        self.win_lp()
        self.riot.failing_history = {"p3"}
        self.assertEqual(
            self.match_poll()[0], [("NA1_100", dict.fromkeys(STACK, "+20 LP"))]
        )

    def test_late_earlier_game_never_lends_its_lp_to_the_stack_game(self) -> None:
        self.running_stack()
        self.riot.publish(90, ["p3"])
        self.riot.finish(100, STACK)
        self.win_lp()
        self.win_lp(puuids=["p3"])
        self.live_poll()
        posts = self.match_poll()[0]
        self.assertEqual(posts, [
            ("NA1_90", {"p3": None}),
            ("NA1_100", {**dict.fromkeys(STACK, "+20 LP"), "p3": None}),
        ])
        self.assertEqual(self.saved_lp()["p3"], [(None, None)])
        self.assertEqual(self.saved_lp()["p1"], [("NA1_100", 20)])

    def test_late_game_shared_with_the_stack_credits_all_its_players(self) -> None:
        self.running_stack()
        self.riot.publish(90, STACK)
        self.win_lp()
        self.assertEqual(self.match_poll()[0], [("NA1_90", dict.fromkeys(STACK, "+20 LP"))])

    def test_late_game_found_by_someone_outside_the_stack_credits_both(self) -> None:
        self.accounts["out"] = Account("out", "out", "NA1", "out#NA1")
        self.lp["out"] = 10
        self.state["out"] = PlayerState(ranks={SOLO_QUEUE_ID: self.rank("out")})
        self.running_stack()
        for skipped in STACK:
            with self.subTest(skipped=skipped):
                game = 90 + STACK.index(skipped)
                self.riot.publish(game, [skipped, "out"])
                self.win_lp(puuids=[skipped, "out"])
                self.assertEqual(
                    self.match_poll()[0], [(f"NA1_{game}", dict.fromkeys((skipped, "out"), "+20 LP"))]
                )

    def test_player_in_another_game_is_checked_normally(self) -> None:
        self.running_stack()
        self.riot.start(200, ["p5"])
        self.riot.start(300, STACK[:4])
        self.live_poll()
        self.now += 80
        self.assertEqual(self.match_poll()[1]["match_ids"], 5)
        self.play()
        self.assertEqual(self.match_poll()[1]["match_ids"], 2)

    def test_unconfirmed_lobby_returns_to_normal_checks(self) -> None:
        self.running_stack()
        self.now += 2 * POLL_SECONDS
        self.assertEqual(self.match_poll()[1]["match_ids"], 5)

    def test_restart_mid_game_returns_to_normal_checks(self) -> None:
        self.running_stack()
        _LOBBIES.clear()
        self.assertEqual(self.match_poll()[1]["match_ids"], 5)
        self.live_poll()
        self.assertEqual(self.match_poll()[1]["match_ids"], 5)

    def test_arena_and_clash_histories_are_always_checked(self) -> None:
        for queue_id in (1700, 700):
            with self.subTest(queue_id=queue_id):
                _LOBBIES.clear()
                self.running_stack(queue_id)
                self.assertEqual(self.match_poll()[1]["match_ids"], 5)

    def test_clash_result_missing_from_history_is_still_one_full_post(self) -> None:
        self.running_stack(700)
        self.riot.finish(100, STACK, 700, listed=False)
        self.assertEqual(self.match_poll()[0], [("NA1_100", dict.fromkeys(STACK))])

    def test_mayhem_result_missing_from_history_is_still_one_full_post(self) -> None:
        self.running_stack(2400)
        self.riot.finish(100, STACK, 2400, listed=False)
        self.live_poll()
        self.assertEqual(self.match_poll()[0], [("NA1_100", dict.fromkeys(STACK))])


class WholeGameTests(SharedLobbyCase):
    def test_requests_for_a_thirty_minute_stack_game(self) -> None:
        """Two posts and five LP records from far fewer than 150 list checks."""
        total = Counter()
        posts = []
        self.riot.start(100, STACK)
        for poll in range(16):
            if poll == 15:
                self.riot.finish(100, STACK)
                self.win_lp()
            for wait, collect in ((40, self.live_poll), (80, self.match_poll)):
                self.now += wait
                found, calls = collect()
                posts += found
                total += calls
        self.assertEqual(posts, [(100, list(STACK)), ("NA1_100", dict.fromkeys(STACK, "+20 LP"))])
        self.assertEqual(self.saved_lp(), dict.fromkeys(STACK, [("NA1_100", 20)]))
        self.assertEqual(
            (total["active_game"], total["match_ids"]), (5 + 14 + 5, 5 * 3 + 12 + 5), total
        )


if __name__ == "__main__":
    unittest.main()

"""One win/loss rule for every counter: recorded LP decides remakes, Riot decides the rest."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from bot_app import daily_summary, duo_winrate, streaks
from bot_app.announce_formatting import _with_saved_standings
from bot_app.announcement_models import MatchAnnouncement, TrackedPlayer
from bot_app.best_player import aggregate_best_players
from bot_app.commands.tft_match_history import _history_line as tft_history_line
from bot_app.counterstats import aggregate as aggregate_counters
from bot_app.history import (
    format_lp_change, format_match_history_line, is_remake, match_history_score, player_result, result_label,
    tft_result,
)
from bot_app.lp_history import remake_lp_changes, summarize, summary_text
from bot_app.match_cache import MatchCache
from bot_app.party_records import aggregate_parties
from bot_app.queues import SOLO_QUEUE_ID
from bot_app.ranks import RankSnapshot, lp_change
from bot_app.store import Account, PlayerState, save_accounts, save_tracker_state
from bot_app.synergy_records import aggregate_synergies
from bot_app.winrate import record
from tests.support import temporary_state

ROSTER = "abcde"
# The saved win flag of a remake is meaningless, so the cases contradict it.
REMAKES = (("gain", False, 9, True), ("loss", True, -5, False), ("zero", False, 0, None), ("unknown", True, None, None))


def game(match_id="1", *, win=True, remake=False, seconds=1800, start=1_800_000_000_000):
    """Return a Solo/Duo game that the five-player roster ``abcde`` won or lost."""
    players = [{"puuid": puuid, "teamId": 100, "win": win, "teamPosition": "TOP", "championId": 1,
                "championName": "Garen", "gameEndedInEarlySurrender": remake} for puuid in ROSTER]
    players.append({"puuid": "enemy", "teamId": 200, "win": not win, "teamPosition": "TOP",
                    "championName": "Teemo", "gameEndedInEarlySurrender": remake})
    return {"metadata": {"matchId": match_id}, "info": {
        "queueId": SOLO_QUEUE_ID, "gameDuration": seconds, "gameStartTimestamp": start,
        "gameEndTimestamp": start + 1000, "participants": players}}


def tally(result):
    """Return the games and wins one result adds to a counter."""
    return (0, 0) if result is None else (1, int(result))


class ResultRuleTests(unittest.TestCase):
    def test_remakes_count_by_recorded_lp_in_every_counter(self):
        for name, win, lp, expected in REMAKES:
            match = game(win=win, remake=True, seconds=90)
            info, player = match["info"], match["info"]["participants"][0]
            known = {} if lp is None else {"1": lp}
            with self.subTest(case=name):
                self.assertIs(player_result(info, player, lp), expected)
                self.assertEqual(record([match], "a", remake_lp=known), tally(expected))
                wins, losses = match_history_score([match], "a", known)
                self.assertEqual((wins + losses, wins), tally(expected))
                counters = aggregate_counters([match], "a", "Garen", remake_lp=known)
                self.assertEqual((counters.games, counters.wins), tally(expected))
                for rows in (
                    aggregate_best_players([match], ["a"], 1, remake_lp={"a": known}),
                    aggregate_parties([match], "a", ROSTER, remake_lp=known),
                    aggregate_synergies([match], "a", ROSTER, min_games=1, remake_lp=known),
                ):
                    found = [(row.games, row.wins) for row in rows]
                    self.assertEqual(found, [] if expected is None else [tally(expected)])

    def test_other_games_follow_the_win_flag_however_short(self):
        for win in (True, False):
            for lp in (None, 0, 20, -20):
                match = game(win=win, seconds=200)
                self.assertIs(player_result(match["info"], match["info"]["participants"][0], lp), win)
                self.assertEqual(record([match], "a", remake_lp={"1": lp}), (1, int(win)))
        self.assertEqual(record([game(seconds=0)], "a"), (0, 0))
        self.assertFalse(is_remake({}))

    def test_history_labels_an_uncounted_remake(self):
        labels = {True: ("🟦", "Victory"), False: ("🟥", "Defeat"), None: ("⬜", "Remake")}
        for name, win, lp, expected in REMAKES:
            info = game(win=win, remake=True)["info"]
            with self.subTest(case=name):
                line = format_match_history_line(
                    info, info["participants"][0], champion_label="Garen", time_label="now", lp_change=lp)
                icon, label = labels[expected]
                self.assertEqual(result_label(info, info["participants"][0], lp), label)
                suffix = f" · {lp:+d} LP" if lp else ""
                self.assertEqual(line.splitlines()[0], f"{icon} **Garen** — {label}{suffix}")

    def test_lp_summary_ignores_the_saved_flag_of_a_remake(self):
        entries = [{"m": name, "w": win, "d": lp} for name, win, lp, _ in REMAKES]
        entries += [{"m": "win", "w": True, "d": 0}, {"m": "defeat", "w": False, "d": 0}]
        summary = summarize(entries, {name for name, *_ in REMAKES})
        self.assertEqual((summary.wins, summary.losses, summary.net, summary.unattributed), (2, 2, 4, 1))


class LpFormatTests(unittest.TestCase):
    def test_known_zero_takes_the_sign_of_the_result(self):
        for delta, won, expected in ((0, False, "-0"), (0, True, "+0"), (0, None, "+0"), (18, True, "+18"),
                                     (-18, False, "-18"), (3, False, "+3"), (-3, True, "-3")):
            self.assertEqual(format_lp_change(delta, won), expected)

    def test_history_shows_zero_for_wins_and_losses_and_hides_unknown(self):
        for win, lp, expected in ((True, 0, "Victory · +0 LP"), (False, 0, "Defeat · -0 LP"), (False, None, "Defeat")):
            info = game(win=win)["info"]
            line = format_match_history_line(
                info, info["participants"][0], champion_label="Garen", time_label="now", lp_change=lp)
            self.assertTrue(line.splitlines()[0].endswith(f"— {expected}"), line)

    def test_only_a_lone_loss_makes_a_zero_total_negative(self):
        loss, win = {"w": False, "d": 0}, {"w": True, "d": 0}
        for entries, expected in (([loss], "-0"), ([win], "+0"), ([loss, loss], "+0"), ([loss, win], "+0")):
            self.assertIn(f"**Net LP:** {expected}\n", summary_text(summarize(entries)))

    def test_saved_standings_and_rank_differences_use_the_result(self):
        rank = RankSnapshot("GOLD", "I", 50, 10, 8)
        self.assertEqual(lp_change(rank, rank, False), "-0 LP")
        self.assertEqual(lp_change(rank, rank, True), "+0 LP")
        self.assertIsNone(lp_change(None, rank, False))
        for win, expected in ((True, "+0 LP"), (False, "-0 LP")):
            state = PlayerState(history={SOLO_QUEUE_ID: [{"m": "1", "v": 1450, "d": 0, "w": win}]})
            with temporary_state():
                save_accounts({"1": Account("1", "a", "NA1", "One#NA1")})
                save_tracker_state({"1": state})
                filled = _with_saved_standings(game(win=win), [TrackedPlayer("a", "One#NA1", "NA1")])
            self.assertEqual(filled[0].lp_change, expected)

    def test_tft_uses_the_top_four_as_the_win(self):
        self.assertEqual([tft_result({"placement": place}) for place in (1, 4, 5, 8, 0, None)],
                         [True, True, False, False, None, None])
        for place, expected in ((4, "+0 LP"), (5, "-0 LP")):
            info = {"queue_id": 1100, "participants": [{"puuid": "a", "placement": place}]}
            line, _ = tft_history_line({"info": info}, "a", lp_change=0)
            self.assertIn(f" · {expected} · ", line)
            self.assertNotIn(" LP", tft_history_line({"info": info}, "a", lp_change=None)[0])


class SavedRemakeTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.cache = MatchCache(self.root / "matches.sqlite")
        self.addCleanup(self.cache.close)
        for module in ("lp_history", "duo_winrate", "daily_summary"):
            patcher = patch(f"bot_app.{module}.get_match_cache", return_value=self.cache)
            patcher.start()
            self.addCleanup(patcher.stop)
        for name, win, *_ in REMAKES:
            self.assertTrue(self.cache.put(name, "NA1", game(name, win=win, remake=True)))
        self.assertTrue(self.cache.put("normal", "NA1", game("normal", win=False)))

    def test_saved_lp_reaches_pairs_and_streaks(self):
        history = [{"m": name, "d": lp, "w": win} for name, win, lp, _ in REMAKES]
        with temporary_state():
            save_accounts({"1": Account("1", "a", "NA1", "One#NA1")})
            save_tracker_state({"1": PlayerState(history={SOLO_QUEUE_ID: history})})
            changes = remake_lp_changes("a")
            self.assertEqual(changes, {"gain": 9, "loss": -5, "zero": 0})
            self.assertEqual(remake_lp_changes("stranger"), {})
            self.assertEqual(self.cache.duo_record("a", "b", remake_lp=changes), (3, 1))
            self.assertEqual(self.cache.duo_record("a", "b", queues=frozenset({450}), remake_lp=changes), (0, 0))
            self.assertEqual(self.cache.duo_record("a", "b"), (1, 0))
            for name, win, _lp, expected in REMAKES:
                self.assertIs(streaks._outcome(game(name, win=win, remake=True), "a"), expected)

    def recap(self, *names, old=False):
        """Journal these games as announcements and build that day's recap."""
        games = {name: (win, lp) for name, win, lp, _ in REMAKES}
        with patch.object(daily_summary, "STATE_PATH", self.root / "daily.json"):
            for name in names:
                win, lp = games.get(name, (False, -20))
                daily_summary.record_announcement(1, MatchAnnouncement(
                    "", None, game(name, win=win, remake=name in games), {"a"},
                    lp_changes={} if lp is None else {"a": f"{lp:+d} LP"}), names={"a": "One#NA1"})
            events = daily_summary._state(0)["channels"]["1"]["events"]
            if old:
                for event in events.values():
                    del event["remake"]
            now = daily_summary.datetime.now(daily_summary.PACIFIC)
            return daily_summary.summary_embeds(
                daily_summary.recap_events(events)["solo"], *daily_summary.completed_window(now))[0]

    def test_recap_counts_remakes_by_lp_in_new_and_old_events(self):
        for old in (False, True):
            with self.subTest(old=old):
                embed = self.recap("gain", "loss", "zero", "unknown", "normal", old=old)
                self.assertEqual([(field.name, field.value) for field in embed.fields],
                                 [("One · 🟥 −16 LP", "1W 2L · 3 games")])
                self.assertEqual(embed.description, "**3 games** · **−16 LP**")

    def test_recap_keeps_the_result_of_a_lone_zero_lp_game(self):
        for win, expected in ((True, "+0"), (False, "−0")):
            event = {"game_type": "lol", "unavailable": False,
                     "players": [{"puuid": "a", "name": "One", "win": win, "lp": 0}]}
            now = daily_summary.datetime.now(daily_summary.PACIFIC)
            for events, lp in (([event], expected), ([event, event], "+0")):
                embed = daily_summary.summary_embeds(events, *daily_summary.completed_window(now))[0]
                self.assertEqual(embed.fields[0].name, f"One · {lp} LP")

    def test_recap_of_only_uncounted_remakes_is_empty(self):
        embed = self.recap("zero", "unknown")
        self.assertEqual(embed.fields, [])
        self.assertEqual(embed.description, "No ranked solo games this gaming day.")


if __name__ == "__main__":
    unittest.main()

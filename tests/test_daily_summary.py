"""Gaming-day boundaries, result accuracy, restart deduplication, and retries."""

from datetime import datetime, timezone
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import threading
import unittest
from unittest.mock import AsyncMock, Mock, patch

import discord

from bot_app import daily_summary as daily
from bot_app.announcement_models import MatchAnnouncement
from bot_app.match_cache import MatchCache
from bot_app.store import Account, PlayerState, save_accounts, save_tracker_state
from tests.support import temporary_state

REMEMBER_RECAP_VIEW = daily.remember_recap_view  # The poll tests replace it.


def announcement(match_id="one", *, unavailable=False, kind="lol", win=True, lp="+18 LP", queue=420):
    return MatchAnnouncement("", None, {"metadata": {"matchId": match_id}, "info": {"queueId": queue, "participants": [
        {"puuid": "a", "riotIdGameName": "Player", "riotIdTagline": "NA1", "win": win, "placement": 2},
    ]}}, {"a"}, game_type=kind, lp_changes={"a": lp}, result_unavailable=unavailable)


def at(day, hour=12, minute=0):
    return datetime(2026, 10, day, hour, minute, tzinfo=daily.PACIFIC)


class DailySummaryTests(unittest.TestCase):
    def test_mayhem_names_include_registered_teammates_and_recover_old_events(self):
        tracked = SimpleNamespace(puuid="a", riot_id="Tracked#NA1")
        teammate = SimpleNamespace(puuid="b", riot_id="Teammate#NA1")
        item = announcement(unavailable=True, lp="")
        item.match["info"].update(queueId=2400, participants=[{"puuid": "a"}, {"puuid": "b"}])
        item.highlight_puuids.add("b")
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(daily, "STATE_PATH", Path(directory)/"daily.json"), \
             patch.object(daily, "load_accounts", return_value={"owner": tracked}), \
             patch.object(daily, "load_teammates", return_value={"b": teammate}), \
             patch.object(daily, "load_tft_accounts") as tft:
            daily.record_announcement(1, item, now=at(12), names={"a": tracked.riot_id})
            events = list(daily._state(0)["channels"]["1"]["events"].values())
            self.assertEqual({p["puuid"]: p["name"] for p in events[0]["players"]},
                             {"a": "Tracked#NA1", "b": "Teammate#NA1"})
            for player in events[0]["players"]:
                player["name"] = "Unknown player"
            embed = daily.summary_embeds(events, *daily.completed_window(at(13)))[0]
            self.assertEqual({(field.name, field.value) for field in embed.fields}, {("Tracked", "1 game"), ("Teammate", "1 game")})
            tft.assert_not_called()

    def test_four_am_window_and_dst(self):
        start, end = daily.completed_window(at(13, 3, 59))
        self.assertEqual((start.day, end.day, end.hour), (11, 12, 4))
        start, end = daily.completed_window(at(13, 4))
        self.assertEqual((start.day, end.day), (12, 13))
        for now, hours in [(datetime(2026, 3, 8, 4, tzinfo=daily.PACIFIC), 23),
                           (datetime(2026, 11, 1, 4, tzinfo=daily.PACIFIC), 25)]:
            start, end = daily.completed_window(now)
            self.assertEqual((end.timestamp()-start.timestamp())/3600, hours)

    def test_journal_channel_dedup_and_unavailable_results(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(daily, "STATE_PATH", Path(directory)/"daily.json"):
            daily.record_announcement(1, announcement(), now=at(12))
            daily.record_announcement(1, announcement(), now=at(12, 13))
            daily.record_announcement(1, announcement("missing", unavailable=True), now=at(12, 14))
            daily.record_announcement(2, announcement(), now=at(12))
            state = daily._state(0)
            self.assertEqual(len(state["channels"]["1"]["events"]), 2)
            self.assertEqual(len(state["channels"]["2"]["events"]), 1)
            events = list(state["channels"]["1"]["events"].values())
            start, end = daily.completed_window(at(13, 4))
            embed = daily.summary_embeds(events, start, end)[0]
            self.assertEqual([(f.name, f.value) for f in embed.fields], [("Player · 🟦 +18 LP", "1W 0L · 2 games")])
            self.assertNotIn("unavailable", str(embed.to_dict()))
            unknown = daily.summary_embeds([events[1]], start, end)[0]
            self.assertEqual([(f.name, f.value) for f in unknown.fields], [("Player", "1 game")])

    def test_pagination_and_tft_separation(self):
        players = [{"puuid": str(i), "name": "_*"*100, "win": False, "placement": 2, "lp": None} for i in range(50)]
        events = [{"game_type": "tft", "unavailable": False, "players": players}]
        start, end = daily.completed_window(at(13))
        embeds = daily.summary_embeds(events, start, end)
        self.assertEqual(len(embeds), 7)
        self.assertTrue(all(len(f.value) <= 1024 for e in embeds for f in e.fields))
        self.assertEqual(embeds[0].fields[0].value, "1W 0L · 1 game")
        self.assertIn("(TFT)", embeds[0].fields[0].name)


def event(*players, unavailable=False):
    """One journaled match with (name, win, lp) players."""
    return {"game_type": "lol", "unavailable": unavailable, "players": [
        {"puuid": name, "name": f"{name}#NA1", "win": win, "lp": lp} for name, win, lp in players]}


class RecapLayoutTests(unittest.TestCase):
    """The day's total, colors, sorting, win rates, footers, and stable replays."""

    def render(self, *events):
        """Render events as one gaming day."""
        return daily.summary_embeds(list(events), *daily.completed_window(at(13)))

    def blocks(self, embed):
        """Return each player's field name and value."""
        self.assertFalse(any(field.inline for field in embed.fields))
        return [(field.name, field.value) for field in embed.fields]

    def test_blocks_sort_by_lp_and_a_shared_match_counts_once(self):
        embed = self.render(
            event(("Low", False, -20), ("beta", False, 10)), event(("Alpha", True, 10)),
            event(("Unknown", None, None)), event(("Aaa", True, None)), event(("Top", True, 25)),
        )[0]
        self.assertEqual(embed.description, "**5 games** · **+25 LP**")
        self.assertEqual(self.blocks(embed), [
            ("Top · 🟦 +25 LP", "1W 0L · 1 game"), ("Alpha · 🟦 +10 LP", "1W 0L · 1 game"),
            ("beta · 🟦 +10 LP", "0W 1L · 1 game"), ("Low · 🟥 −20 LP", "0W 1L · 1 game"),
            ("Aaa", "1W 0L · 1 game"), ("Unknown", "1 game")])

    def test_names_are_escaped_and_never_blank_and_typical_lines_stay_short(self):
        embed = self.render(event(("_a*", True, 5), ("", True, 4), ("SixteenLetters16", True, -123)))[0]
        self.assertEqual([field.name for field in embed.fields],
                         ["\\_a\\* · 🟦 +5 LP", "Unknown player · 🟦 +4 LP", "SixteenLetters16 · 🟥 −123 LP"])
        self.assertLessEqual(max(len(line) for pair in self.blocks(embed) for line in pair), 28)

    def test_longest_names_fit_discord_limits(self):
        embeds = self.render(event(*(("*" * 90 + str(index), True, -1000) for index in range(8))))
        self.assertEqual(len(embeds), 1)
        self.assertEqual(len(embeds[0].fields), 8)
        self.assertLessEqual(max(len(field.name) for field in embeds[0].fields), 256)
        self.assertLessEqual(len(embeds[0]), 6000)

    def test_squares_show_whether_a_player_gained_or_lost_lp(self):
        """Blue is a net gain and red a net loss, on both ranked pages; 0 and unknown LP have none."""
        games = (event(("Up", True, 38), ("Down", False, -4), ("Even", True, 9), ("Unknown", True, None),
                       ("Win", True, 0), ("Loss", False, 0)), event(("Up", False, -8), ("Even", False, -9)))
        for page in (daily.SOLO_PAGE, daily.FLEX_PAGE):
            with self.subTest(page=page.key):
                embed = daily.summary_embeds(list(games), *daily.completed_window(at(13)), page)[0]
                self.assertEqual({field.name for field in embed.fields}, {
                    "Up · 🟦 +30 LP", "Down · 🟥 −4 LP", "Even · +0 LP", "Unknown", "Win · +0 LP", "Loss · −0 LP"})
                self.assertEqual(embed.description, "**2 games** · **+26 LP**")

    def test_other_games_never_show_squares(self):
        embed = daily.summary_embeds([event(("Up", True, 38), ("Down", False, -4))],
                                     *daily.completed_window(at(13)), daily.OTHER_PAGE)[0]
        self.assertEqual({field.name for field in embed.fields}, {"Up · 1 game", "Down · 1 game"})

    def test_record_leaves_out_the_win_rate(self):
        games = [event(("A", index < 5, None)) for index in range(8)]
        self.assertEqual(self.render(*games)[0].fields[0].value, "5W 3L · 8 games")
        self.assertEqual(self.render(*games[3:6])[0].fields[0].value, "2W 1L · 3 games")

    def test_color_and_total_follow_net_lp(self):
        green, red, gold = discord.Color.green(), discord.Color.red(), discord.Color.gold()
        for lps, color, total in (((20, -5), green, " · **+15 LP**"), ((-20, 5), red, " · **−15 LP**"),
                                  ((5, -5), gold, " · **+0 LP**"), ((None, None), gold, "")):
            with self.subTest(lps=lps):
                embed = self.render(*(event(("A", True, lp)) for lp in lps))[0]
                self.assertEqual((embed.color, embed.description), (color, "**2 games**" + total))

    def test_pages_share_the_total_and_only_they_are_numbered(self):
        footer = "Ranked Solo/Duo · 4 AM Pacific reset"
        embeds = self.render(*(event((f"P{lp}", False, -lp)) for lp in range(1, 11)))
        self.assertEqual([embed.footer.text for embed in embeds], [f"{footer} · Page 1/2", f"{footer} · Page 2/2"])
        self.assertEqual({(embed.description, embed.color) for embed in embeds},
                         {("**10 games** · **−55 LP**", discord.Color.red())})
        self.assertEqual([field.name for field in embeds[1].fields], ["P9 · 🟥 −9 LP", "P10 · 🟥 −10 LP"])
        self.assertEqual(self.render(event(("A", True, 1)))[0].footer.text, footer)
        empty = self.render()[0]
        self.assertEqual((empty.description, empty.footer.text, empty.color, empty.fields),
                         ("No ranked solo games this gaming day.", footer, discord.Color.gold(), []))

    def test_new_pages_survive_saving_replay_and_restart(self):
        # Players named like old column headers must not trigger the old-layout upgrades.
        names = ("Player", "Games", "G", "LP", "W/L", "G · W/L", "G W/L", "W/L · LP", "Record", "LP Change")
        embeds = self.render(*(event((name, None, None)) for name in names))
        embeds += self.render(event(("Player", None, None), ("Games", True, None), ("LP", None, None)))
        embeds += self.render(event(*((name, None, None) for name in ("Player", "Games", "W/L", "LP Change"))))
        saved = [embed.to_dict() for embed in embeds]
        with patch.object(daily, "read_json", return_value={"channels": {"1": {"latest": {"embeds": saved}}}}):
            self.assertEqual([embed.to_dict() for embed in daily.latest_recap(1)], saved)
        for _restart in range(2):
            embeds = [daily._align_recap_embed(embed) for embed in embeds]
            self.assertEqual([embed.to_dict() for embed in embeds], saved)


class RecapRankAndIconTests(unittest.TestCase):
    """Rank lines come only from saved standings, and icons from the most-played champion."""

    def setUp(self):
        patcher = patch.object(daily, "champion_emoji", side_effect=lambda _champion, name=None: name and f"<{name}>")
        patcher.start()
        self.addCleanup(patcher.stop)

    def block(self, games, history=(), *, queue=420, key="1"):
        """Render one player's (lp, champion) games against their saved standings."""
        events = [{"game_type": "lol", "queue_id": queue, "match_id": f"m{index}", "unavailable": False, "players": [
            {"puuid": "a", "name": "A#NA1", "win": (lp or 0) > 0, "lp": lp, "champion": champion}]}
            for index, (lp, champion) in enumerate(games)]
        page = next((page for page in daily.RECAP_PAGES if page.queue_id == queue), daily.OTHER_PAGE)
        with temporary_state():
            save_accounts({"1": Account("1", "a", "NA1", "A#NA1")})
            save_tracker_state({key: PlayerState(history={queue: list(history)})})
            embed = daily.summary_embeds(events, *daily.completed_window(at(13)), page)[0]
        return embed.fields[0].name, embed.fields[0].value

    def ranks(self, *points, lps=None, **options):
        """Return the rank line for (value, change) standings, one per game."""
        history = [{"t": index, "m": f"m{index}", "v": value, "d": change}
                   for index, (value, change) in enumerate(points)]
        lps = [change for _value, change in points] if lps is None else lps
        lines = self.block([(lp, None) for lp in lps], history, **options)[1].splitlines()
        self.assertLessEqual(max(map(len, lines)), 38)
        return lines[0] if len(lines) == 2 else None

    def test_rank_before_and_after_the_day(self):
        for points, line in (
            (((1767, 20), (1789, 22)), "Plat III 47 LP → Plat III 89 LP"),
            (((1789, 22), (1809, 20)), "Plat III 67 LP → Plat II 9 LP"),
            (((1600, -10), (1525, -75)), "Plat IV 10 LP → Gold I 25 LP"),
            (((2810, 25), (2830, 20)), "Diamond I 85 LP → Master+ 30 LP"),
            (((3400, 20), (3380, -20)), "Master+ 580 LP → Master+ 580 LP"),
        ):
            with self.subTest(line=line):
                self.assertEqual(self.ranks(*points), line)
                self.assertEqual(self.ranks(*points, queue=440), line)
                self.assertEqual(self.ranks(*points, key="teammate:a"), line)

    def test_unreliable_starts_show_only_the_final_rank(self):
        final = "Gold II 30 LP"
        self.assertEqual(self.ranks((1410, None), (1430, 20)), final)
        self.assertEqual(self.ranks((1410, 20), (1430, 25)), final)
        self.assertEqual(self.ranks((1410, 20), (1430, 20), lps=[20, None]), final)
        history = [{"t": 2, "m": "m1", "v": 1430, "d": 20}]
        self.assertEqual(self.block([(20, None), (20, None)], history)[1], f"{final}\n2W 0L · 2 games")

    def test_startup_rank_checks_never_appear(self):
        """Standings saved without a match are ignored, even between the day's games."""
        startup = [{"t": 0, "m": None, "s": None, "v": 100, "d": None}, {"t": 9, "m": None, "v": 2000, "d": 570}]
        history = [startup[0], {"t": 1, "m": "m0", "v": 1410, "d": 20}, startup[1]]
        self.assertEqual(self.block([(20, None)], history)[1], "Gold III 90 LP → Gold II 10 LP\n1W 0L · 1 game")
        self.assertEqual(self.block([(20, None)], startup)[1], "1W 0L · 1 game")

    def test_unknown_final_rank_leaves_the_line_out(self):
        self.assertIsNone(self.ranks(lps=[20]))
        self.assertIsNone(self.ranks((1410, 20), lps=[20, 20]))
        with patch("bot_app.lp_history.load_tracker_state", side_effect=OSError), \
             self.assertLogs(daily.LOGGER, "ERROR"):
            self.assertIsNone(self.ranks((1410, 20)))

    def test_unranked_start_needs_a_saved_placement(self):
        placed = {"t": 1, "m": "m1", "v": 1410, "d": None, "placed": True}
        later = {"t": 2, "m": "m2", "v": 1430, "d": 20}
        games = [(None, None), (None, None), (20, None)]
        self.assertEqual(self.block(games, [placed, later])[1].splitlines()[0], "Unranked → Gold II 30 LP")
        self.assertEqual(self.block(games[:2], [placed])[1].splitlines()[0], "Unranked → Gold II 10 LP")
        del placed["placed"]
        self.assertEqual(self.block(games, [placed, later])[1].splitlines()[0], "Gold II 30 LP")

    def test_icon_is_the_most_played_champion_or_the_latest_of_a_tie(self):
        for champions, icon in ((("Ryze", "Ryze", "Jax"), "<ryze> "), (("Ryze", "Jax"), "<jax> "),
                                (("Jax", None, "Ryze", "Jax", "Ryze"), "<ryze> "), ((None,), "")):
            with self.subTest(champions=champions):
                self.assertEqual(self.block([(None, name) for name in champions])[0], f"{icon}A")

    def test_live_champion_ids_count_with_names(self):
        catalog = Mock(by_key=lambda key: {81: SimpleNamespace(internal_id="Ezreal")}.get(key))
        games = [(None, 81), (None, "Ezreal"), (None, "Jax"), (None, 9999)]
        with patch.object(daily.ddragon, "catalog", return_value=catalog):
            self.assertEqual(self.block(games, queue=450), ("<ezreal> A · 4 games", "4 ARAM"))
        with patch.object(daily.ddragon, "catalog", return_value=None):
            self.assertEqual(self.block([(None, 81)], queue=450)[0], "A · 1 game")

    def test_icons_and_ranks_fit_discord_limits(self):
        icon = "<:" + "x" * 32 + ":" + "1" * 20 + ">"
        with patch.object(daily, "champion_emoji", return_value=icon), \
             patch.object(daily, "_ranks", side_effect=lambda rows, _page: {key: (2799, 3999) for key in rows}):
            embeds = daily.summary_embeds([event(*(("*" * 90 + str(index), True, -1000) for index in range(9)))],
                                          *daily.completed_window(at(13)))
        self.assertEqual([len(embed.fields) for embed in embeds], [8, 1])
        self.assertLessEqual(max(len(field.name) for field in embeds[0].fields), 256)
        self.assertLessEqual(len(embeds[0]), 6000)


class SoloEventTests(unittest.TestCase):
    """Each League game reaches one recap page, while the journal keeps every match."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.cache = MatchCache(root/"matches.sqlite")
        self.addCleanup(self.cache.close)
        for target, value in (("STATE_PATH", root/"daily.json"), ("get_match_cache", lambda: self.cache)):
            patcher = patch.object(daily, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def journal(self, *items):
        """Record posts and return the journaled events by key."""
        for item in items:
            daily.record_announcement(1, item, now=at(12))
        return daily._state(0)["channels"]["1"]["events"]

    def old_events(self, *items):
        """Return events as they were journaled before queue IDs were stored."""
        events = self.journal(*items)
        for event in events.values():
            del event["queue_id"]
        return events

    def kept(self, events, page="solo"):
        """Return the matches one page counts, which these tests identify by LP."""
        kept = daily.recap_events(events)[page]
        self.assertTrue(all(event["queue_id"] is not None for event in kept))
        return [event["players"][0]["lp"] for event in kept]

    def test_each_league_game_goes_to_one_page_and_tft_to_none(self):
        queues = (420, 440, 400, 450, 480, 490, 700, 710, 720, 1700, 1750, 2400, 1100)
        with patch.object(self.cache, "match_queue_id") as lookup:
            events = self.journal(*(announcement(str(queue), queue=queue, lp=f"+{queue} LP") for queue in queues),
                                  *(announcement(str(queue), kind="tft", queue=queue) for queue in (1100, 1090, 420)))
            self.assertEqual(self.kept(events), [420])
            self.assertEqual(self.kept(events, "flex"), [440])
            self.assertEqual(self.kept(events, "other"), [queue for queue in queues if queue not in (420, 440)])
            lookup.assert_not_called()
        self.assertEqual(len(events), len(queues) + 3)

    def test_old_events_need_a_saved_match_even_with_recorded_lp(self):
        for match_id, queue in (("solo", 420), ("flex", 440), ("aram", 450), ("no-queue", None)):
            self.assertTrue(self.cache.put(match_id, "NA1", {"info": {
                "gameEndTimestamp": 1, "queueId": queue, "participants": [{"puuid": "a"}]}}))
        self.assertTrue(self.cache.put_tft("tft", {"metadata": {"match_id": "tft"}, "info": {
            "queue_id": 1100, "participants": [{"puuid": "a", "placement": 2}]}}))
        events = self.old_events(
            announcement("solo", lp=""), announcement("flex", lp="+2 LP"), announcement("aram", lp="+3 LP"),
            announcement("no-queue"), announcement("not-saved"), announcement("tft", kind="tft"))
        before = {key: dict(event) for key, event in events.items()}
        self.assertEqual([self.kept(events, page.key) for page in daily.RECAP_PAGES], [[None], [2], [3]])
        self.assertEqual(events, before)

    def test_old_events_without_results_use_the_saved_live_lobby(self):
        with self.cache._database() as db:
            for match_id, queue in (("mayhem", 2400), ("solo", 440)):
                db.execute("INSERT INTO live_teammate_history (match_id, puuid, queue_id, game_start_ms, team_id) "
                           "VALUES (?, 'a', ?, 1, 100)", (match_id, queue))
        self.assertTrue(self.cache.put("solo", "NA1", {"info": {
            "gameEndTimestamp": 1, "queueId": 420, "participants": [{"puuid": "a"}]}}))
        events = self.old_events(announcement("mayhem", unavailable=True, lp=""), announcement("solo"),
                                 announcement("unknown", unavailable=True, lp=""))
        # The saved match wins over its lobby, and a match in neither place is left out.
        self.assertEqual([self.kept(events, page.key) for page in daily.RECAP_PAGES], [[18], [], [None]])
        other = daily.recap_embeds(events, *daily.completed_window(at(13)))[-1]
        self.assertEqual([(field.name, field.value) for field in other.fields], [("Player · 1 game", "1 ARAM: Mayhem")])

    def test_champions_come_from_the_post_then_results_then_the_live_lobby(self):
        new = announcement("new")
        new.match["info"]["participants"][0]["championName"] = "Ryze"
        live = announcement("live", queue=2400, unavailable=True, lp="")
        live.match["info"]["participants"][0]["championId"] = 81
        events = self.journal(new, live, announcement("saved"), announcement("mayhem", queue=2400), announcement("gone"))
        self.assertEqual([event["players"][0].get("champion") for event in events.values()],
                         ["Ryze", 81, None, None, None])
        self.assertTrue(self.cache.put("saved", "NA1", {"info": {"gameEndTimestamp": 1, "queueId": 420, "participants": [
            {"puuid": "a", "teamId": 100, "championName": "Jax"}]}}))
        with self.cache._database() as db:
            for match_id, payload in (("mayhem", {"match": {"info": {"participants": [
                    {"puuid": "a", "championId": 5}]}}}), ("gone", {"match": None})):
                db.execute("INSERT INTO post_matches VALUES (?, 'match', '', ?)", (match_id, json.dumps(payload)))
        with self.assertLogs("bot_app.match_cache", "WARNING"):
            pages = daily.recap_events(events)
        self.assertEqual({event["match_id"]: event["players"][0]["champion"] for page in pages.values() for event in page},
                         {"new": "Ryze", "live": 81, "saved": "Jax", "mayhem": 5, "gone": None})

    def test_lp_history_still_reads_every_event(self):
        self.journal(announcement("solo"), announcement("other", queue=400, lp="-7 LP"))
        self.assertEqual(daily.announced_lp_changes("lol", "a", ["solo", "other"]), {"solo": 18, "other": -7})


class DailyPollTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.state_patch = patch.object(daily, "STATE_PATH", Path(self.directory.name)/"daily.json")
        self.state_patch.start()
        self.settings_patch = patch.object(daily, "get_settings", return_value=SimpleNamespace(announcement_channel_id=1))
        self.settings_patch.start()
        self.routes_patch = patch.object(daily, "load_guild_channels", return_value={"guild": 2})
        self.routes_patch.start()
        # tests/test_recap_sessions.py covers holding the post.
        hold_patch = patch.object(daily, "_hold_reason", new=AsyncMock(return_value=None))
        hold_patch.start()
        self.addCleanup(hold_patch.stop)
        self.view_patch = patch.object(daily, "remember_recap_view", new=AsyncMock())
        self.remember_view = self.view_patch.start()
        self.channels = {i: SimpleNamespace(id=i, send=AsyncMock()) for i in (1, 2)}
        self.bot = SimpleNamespace(get_channel=lambda i: self.channels[i], fetch_channel=AsyncMock())

    async def asyncTearDown(self):
        self.view_patch.stop()
        self.routes_patch.stop()
        self.settings_patch.stop()
        self.state_patch.stop()
        self.directory.cleanup()

    async def test_once_per_channel_and_no_initial_backfill(self):
        await daily.poll_daily_summary(self.bot, now=at(12, 12))
        self.channels[1].send.assert_not_awaited()
        daily.record_announcement(1, announcement(), now=at(12, 13))
        await daily.poll_daily_summary(self.bot, now=at(13, 3, 59))
        self.channels[1].send.assert_not_awaited()
        await daily.poll_daily_summary(self.bot, now=at(13, 4))
        await daily.poll_daily_summary(self.bot, now=at(13, 6))
        self.channels[1].send.assert_awaited_once()
        self.channels[2].send.assert_awaited_once()
        view = self.channels[1].send.await_args.kwargs["view"]
        self.assertEqual([item.label for item in view.children], ["Solo", "Flex", "Other Games"])
        self.assertIn("No ranked solo games", self.channels[2].send.await_args.kwargs["embed"].description)
        self.assertEqual(daily._state(0)["channels"]["1"]["sent"]["2026-10-12"], "done")

    async def test_failed_channel_retries_without_reposting_success(self):
        await daily.poll_daily_summary(self.bot, now=at(12, 6))
        daily.record_announcement(1, announcement(), now=at(12))
        error = discord.HTTPException(Mock(status=500, reason="failure"), "failed")
        self.channels[2].send.side_effect = error
        with self.assertLogs(daily.LOGGER, level="ERROR"):
            await daily.poll_daily_summary(self.bot, now=at(13, 4))
        self.channels[2].send.side_effect = None
        await daily.poll_daily_summary(self.bot, now=at(13, 6))
        self.assertEqual(self.channels[1].send.await_count, 1)
        self.assertEqual(self.channels[2].send.await_count, 2)

    async def test_recap_opens_on_solo_and_splits_other_queues_into_pages(self):
        daily.record_announcement(1, announcement("solo"), now=at(12, 6))
        daily.record_announcement(1, announcement("flex", queue=440, lp="+20 LP"), now=at(12, 7))
        daily.record_announcement(1, announcement("aram", queue=450, win=False, lp="-9 LP"), now=at(12, 7))
        other = announcement("mayhem", queue=2400, unavailable=True, lp="")
        other.match["info"]["participants"][0].update(puuid="b", riotIdGameName="Other")
        other.highlight_puuids.clear()
        other.highlight_puuids.add("b")
        daily.record_announcement(1, other, now=at(12, 8))
        daily.record_announcement(2, announcement("aram", queue=450), now=at(12, 7))
        threads = []
        with patch.object(daily, "recap_events", side_effect=lambda events, real=daily.recap_events: (
                threads.append(threading.current_thread()), real(events))[1]):
            await daily.poll_daily_summary(self.bot, now=at(13, 4))
        embed = self.channels[1].send.await_args.kwargs["embed"]
        self.assertEqual([(field.name, field.value) for field in embed.fields], [("Player · 🟦 +18 LP", "1W 0L · 1 game")])
        self.assertEqual(embed.title, "Daily Ranked Solo Recap — Oct 12")
        _solo, flex, others = self.channels[1].send.await_args.kwargs["view"].items
        self.assertEqual([(field.name, field.value) for field in flex.fields],
                         [("Player · 🟦 +20 LP", "1W 0L · 1 game")])
        self.assertEqual([(field.name, field.value) for field in others.fields],
                         [("Other · 1 game", "1 ARAM: Mayhem"), ("Player · 1 game", "1 ARAM")])
        empty = self.channels[2].send.await_args.kwargs["embed"]
        self.assertEqual((empty.description, empty.fields), ("No ranked solo games this gaming day.", []))
        self.assertNotIn(threading.main_thread(), threads)

    async def test_boundary_event_is_for_next_gaming_day(self):
        daily.record_announcement(1, announcement("old"), now=at(12, 6))
        daily.record_announcement(1, announcement("new"), now=at(13, 4))
        await daily.poll_daily_summary(self.bot, now=at(13, 4))
        embed = self.channels[1].send.await_args.kwargs["embed"]
        self.assertEqual(embed.fields[0].name, "Player · 🟦 +18 LP")
        self.assertEqual(embed.description, "**1 game** · **+18 LP**")

    async def test_downtime_catches_up_closed_days_once(self):
        await daily.poll_daily_summary(self.bot, now=at(12, 6))
        daily.record_announcement(1, announcement(), now=at(12, 7))
        await daily.poll_daily_summary(self.bot, now=at(15, 3))
        self.assertEqual(self.channels[1].send.await_count, 2)
        await daily.poll_daily_summary(self.bot, now=at(15, 4))
        self.assertEqual(self.channels[1].send.await_count, 3)
        await daily.poll_daily_summary(self.bot, now=at(15, 6))
        self.assertEqual(self.channels[1].send.await_count, 3)

    async def test_oldest_receipt_survives_before_four_am_and_journal_pruning(self):
        await daily.poll_daily_summary(self.bot, now=at(12, 6))
        await daily.poll_daily_summary(self.bot, now=at(26, 3))
        self.assertEqual(self.channels[1].send.await_count, 13)
        # The next calendar date must not expire a still-eligible gaming day.
        await daily.poll_daily_summary(self.bot, now=at(27, 2))
        self.assertEqual(self.channels[1].send.await_count, 14)
        daily.record_announcement(1, announcement(), now=at(27, 3))
        await daily.poll_daily_summary(self.bot, now=at(27, 3))
        await daily.poll_daily_summary(self.bot, now=at(27, 3, 59))
        self.assertEqual(self.channels[1].send.await_count, 14)
        self.assertEqual(daily._state(0)["channels"]["1"]["sent"]["2026-10-12"], "done")
        await daily.poll_daily_summary(self.bot, now=at(27, 4))
        self.assertEqual(self.channels[1].send.await_count, 15)
        self.assertIn("2026-10-12", daily._state(0)["channels"]["1"]["sent"])
        await daily.poll_daily_summary(self.bot, now=at(27, 6))
        self.assertEqual(self.channels[1].send.await_count, 15)

    async def test_a_broken_page_or_unsaved_buttons_do_not_hold_back_or_repeat_the_post(self):
        await daily.poll_daily_summary(self.bot, now=at(12, 6))
        daily.record_announcement(1, announcement(), now=at(12, 7))
        real = daily.summary_embeds

        def broken(events, start, end, page):
            if page is daily.FLEX_PAGE:
                raise ValueError("broken")
            return real(events, start, end, page)

        with patch.object(daily, "summary_embeds", side_effect=broken), \
             patch.object(daily, "remember_recap_view", new=REMEMBER_RECAP_VIEW), \
             patch.object(daily, "remember_embed_button_state", side_effect=OSError("full")), \
             self.assertLogs(daily.LOGGER, level="ERROR"):
            await daily.poll_daily_summary(self.bot, now=at(13, 4))
            await daily.poll_daily_summary(self.bot, now=at(13, 5))
        self.channels[1].send.assert_awaited_once()
        view = self.channels[1].send.await_args.kwargs["view"]
        self.assertEqual([embed.description for embed in view.items],
                         ["**1 game** · **+18 LP**", "This page could not be built.", "No other games this gaming day."])
        self.assertEqual(len(view.children), 3)
        with patch.object(daily, "summary_embeds", side_effect=ValueError("all broken")), \
             self.assertLogs(daily.LOGGER, level="ERROR"), self.assertRaises(ValueError):
            daily.recap_embeds({}, *daily.completed_window(at(13)))

    async def test_multipage_recap_retries_one_message_with_persistent_buttons(self):
        await daily.poll_daily_summary(self.bot, now=at(12, 6))
        for i in range(10):
            item = announcement(str(i))
            item.match["info"]["participants"][0]["puuid"] = str(i)
            item.highlight_puuids.clear()
            item.highlight_puuids.add(str(i))
            daily.record_announcement(1, item, now=at(12, 7))
        error = discord.HTTPException(Mock(status=500, reason="failure"), "failed")
        self.channels[1].send.side_effect = error
        with self.assertLogs(daily.LOGGER, level="ERROR"):
            await daily.poll_daily_summary(self.bot, now=at(13, 4))
        self.assertNotIn("2026-10-12", daily._state(0)["channels"]["1"]["sent"])
        self.channels[1].send.side_effect = None
        await daily.poll_daily_summary(self.bot, now=at(13, 6))
        await daily.poll_daily_summary(self.bot, now=at(13, 7))
        self.assertEqual(self.channels[1].send.await_count, 2)
        options = self.channels[1].send.await_args.kwargs
        self.assertIn("Page 1/2", options["embed"].footer.text)
        self.assertEqual(len(options["view"].items), 4)
        self.assertTrue(options["view"].is_persistent())
        self.assertEqual([call.args[1] for call in self.remember_view.await_args_list], [2, 1])
        self.assertEqual(daily._state(0)["channels"]["1"]["sent"]["2026-10-12"], "done")

"""Regression cases for the days window shared by /today and the LP graph commands."""

import asyncio
import unittest
from datetime import datetime, timedelta
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from zoneinfo import ZoneInfo

import discord

from bot_app import charts_lp
from bot_app.commands import account_switch, lp_graph, today
from bot_app.commands.lp_graph import LpGraphCommands
from bot_app.commands.tft_lp_graph import TftLpGraphCommands
from bot_app.commands.today import TodayCommands
from bot_app.lp_history import SESSION_GAP_SECONDS, recent_standings, summarize
from bot_app.players import Target
from bot_app.queues import FLEX_QUEUE_ID, SOLO_QUEUE_ID
from bot_app.store import PlayerState
from tests.test_account_dropdown import chosen, dropdown, last_edit, pick, pick_after_restart
from tests.test_account_switch import MESSAGE, LinkedCase, click, context

RANGE = "account:set:days"
PACIFIC = ZoneInfo("America/Los_Angeles")


def entry(moment, delta=10, value=1500):
    """Build one stored standing."""
    stamp = int(moment.timestamp())
    return {"t": stamp, "v": value, "d": delta, "m": f"NA1_{stamp}", "w": delta > 0}


def drawn_dates(entries, **options):
    """Render a chart and return the date labels it drew."""
    labels = []
    real_close = charts_lp.plt.close

    def close(figure):
        """Read the tick labels before the figure is discarded."""
        labels.extend(tick.get_text() for tick in figure.axes[0].get_xticklabels())
        real_close(figure)

    with patch.object(charts_lp.plt, "close", close):
        charts_lp.render_lp_chart(entries, **options)
    return labels


class WindowTests(unittest.TestCase):
    def test_window_starts_at_pacific_midnight_and_is_chronological(self):
        """Count calendar days, not 24-hour blocks, and order late-saved matches."""
        now = datetime(2026, 12, 24, 7, tzinfo=PACIFIC)
        yesterday = entry(datetime(2026, 12, 23, 21, tzinfo=PACIFIC))
        early = entry(datetime(2026, 12, 24, 0, 5, tzinfo=PACIFIC))
        late = entry(datetime(2026, 12, 24, 6, tzinfo=PACIFIC))
        history = [yesterday, late, early]
        self.assertEqual(recent_standings(history, 1, now=now), [early, late])
        self.assertEqual(recent_standings(history, 2, now=now), [yesterday, early, late])


@unittest.skipUnless(charts_lp.MATPLOTLIB_AVAILABLE, "matplotlib is unavailable")
class DateAxisTests(unittest.TestCase):
    def test_pacific_evening_keeps_its_own_date(self):
        """Label an evening game by its Pacific date, which is already tomorrow in UTC."""
        points = [entry(datetime(2026, 12, 17, 18, tzinfo=PACIFIC)),
                  entry(datetime(2026, 12, 17, 21, tzinfo=PACIFIC))]
        for scale in (False, True):
            self.assertEqual(drawn_dates(points, show_scale=scale), ["12/17"])

    def test_labels_never_cover_each_other(self):
        """Label every game when there is room, and otherwise keep the ends and extremes."""
        self.assertEqual(charts_lp._labelled_points([(0, 0), (40, 5), (80, 0)]), [0, 1, 2])
        crowded = [(index, 50 + 40 * ((index == 90) - (index == 150))) for index in range(300)]
        chosen = charts_lp._labelled_points(crowded)
        self.assertTrue({0, 90, 150, 299} <= set(chosen))
        self.assertLess(len(chosen), 15)
        for place, first in enumerate(chosen):
            for second in chosen[place + 1:]:
                (x, y), (other_x, other_y) = crowded[first], crowded[second]
                self.assertTrue(abs(x - other_x) >= 30 or abs(y - other_y) >= 26)

    def test_dates_never_repeat(self):
        """Show each date once in a short window and stay readable in a long one."""
        start = datetime(2026, 12, 20, 9, tzinfo=PACIFIC)
        short = [entry(start + timedelta(hours=6 * i)) for i in range(8)]
        long = [entry(start + timedelta(hours=6 * i)) for i in range(240)]
        for scale in (False, True):
            self.assertEqual(drawn_dates(short, show_scale=scale), ["12/20", "12/21", "12/22"])
            dates = drawn_dates(long, show_scale=scale)
            self.assertEqual(len(dates), len(set(dates)))
            self.assertLessEqual(len(dates), 10)


class RangeTests(LinkedCase):
    """The Range dropdown on /lp-graph posts."""

    def setUp(self):
        """Save a history and record what is charted."""
        super().setUp()
        self.now = datetime(2026, 12, 24, 9, tzinfo=PACIFIC)
        self.history = {"ann": [], "alt": []}
        self.chart = Mock(side_effect=lambda entries: discord.File(BytesIO(b"png"), "lp-history.png"))
        clock = Mock(wraps=datetime)
        clock.now.side_effect = lambda zone: self.now.astimezone(zone)
        for patcher in (
            patch.object(lp_graph, "target_state", self.state), patch.object(lp_graph, "render_lp_chart", self.chart),
            patch("bot_app.commands.ranked_history.target_state", self.state),
            patch("bot_app.lp_history.datetime", clock),
            patch("bot_app.winrate.clock.time", lambda: self.now.timestamp()),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def state(self, target):
        """The saved LP of a tracked account."""
        history = self.history[target.puuid]
        return None if history is None else PlayerState(
            history={SOLO_QUEUE_ID: history, FLEX_QUEUE_ID: history[-1:]})

    def days_ago(self, *ages):
        """One game at this time of day, each this many days ago."""
        return [entry(self.now - timedelta(days=age)) for age in ages]

    async def open(self, queue="solo"):
        """Run the command and return its reply."""
        ctx = context()
        await LpGraphCommands.lp_graph.callback(None, ctx, None, None, queue)
        return ctx.respond.await_args.kwargs

    async def draw(self, days, server="NA1"):
        """Draw one saved range."""
        return await lp_graph._lp_graph_reply(Target("ann", server, "Ann#NA1"), queue="solo", days=days)

    def test_opens_on_one_month_with_every_range(self):
        """The current range is selected."""
        self.history["ann"] = self.days_ago(40, 29, 1)
        reply = asyncio.run(self.open())
        menu = dropdown(reply["view"], RANGE)
        self.assertEqual([option.label for option in menu.options], [
            "1 day", "3 days", "7 days", "2 weeks", "1 month", "3 months", "This season"])
        self.assertEqual(chosen(reply["view"], RANGE), "1 month")
        self.assertIn("Last 30 days", reply["embed"].description)
        self.assertEqual(len(self.chart.call_args.args[0]), 2)

    def test_range_account_and_queue_are_kept_across_changes_and_restarts(self):
        """Each dropdown leaves what the other one chose, and the chart is replaced."""
        self.history = {"ann": self.days_ago(100, 80, 10, 5, 1), "alt": self.days_ago(6, 2, 0)}

        async def scenario():
            """Change the range, the account, then the range again from the saved record."""
            first = await pick((await self.open())["view"], "7 days", RANGE)
            second = await pick(last_edit(first)["view"], "alt")
            view = last_edit(second)["view"]
            self.assertEqual((chosen(view, RANGE), chosen(view)), ("7 days", "alt"))
            self.assertEqual(len(self.chart.call_args.args[0]), 3)
            third = await pick_after_restart("3 days", account_switch.register_account_switch, RANGE)
            view = last_edit(third)["view"]
            self.assertEqual((chosen(view, RANGE), chosen(view)), ("3 days", "alt"))
            self.assertEqual(len(self.chart.call_args.args[0]), 2)
            for click in (first, second, third):
                click.response.defer.assert_awaited_once()
                self.assertEqual(last_edit(click)["attachments"], [])
                self.assertIn("file", last_edit(click))
            flex = await pick((await self.open("flex"))["view"], "3 months", RANGE)
            self.assertIn("(1 attributed games)", last_edit(flex)["embed"].description)
        asyncio.run(scenario())

    def test_the_click_is_acknowledged_before_drawing(self):
        """A slow chart cannot make Discord reject the click."""
        self.history["ann"] = self.days_ago(2, 1)
        order = []
        self.chart.side_effect = lambda _entries: order.append("draw")

        async def scenario():
            """Choose a range on a sent post."""
            view = (await self.open())["view"]
            order.clear()
            interaction = click("7 days")
            interaction.response.defer.side_effect = lambda: order.append("defer")
            item = dropdown(view, RANGE)
            item.refresh_state(interaction)
            await item.callback(interaction)
        asyncio.run(scenario())
        self.assertEqual(order, ["defer", "draw"])

    def test_the_season_starts_at_the_current_ranked_reset(self):
        """The start is read for every drawing, so the 2027 season takes over by itself."""
        start = datetime(2026, 1, 8, 12, tzinfo=PACIFIC)
        opening = datetime(2027, 1, 6, 12, tzinfo=PACIFIC)
        games = [entry(moment) for moment in (
            start - timedelta(minutes=1), start, start + timedelta(minutes=20),
            opening - timedelta(minutes=30), opening, opening + timedelta(minutes=30))]
        self.history["ann"] = games
        reply = asyncio.run(self.draw("season"))
        self.assertIn("This season", reply["embed"].description)
        self.assertEqual(self.chart.call_args.args[0], games[1:])
        self.now = opening + timedelta(hours=1)
        asyncio.run(self.draw("season"))
        self.assertEqual(self.chart.call_args.args[0], games[4:])
        # Korea's season opens at noon there, which is earlier.
        asyncio.run(self.draw("season", "KR"))
        self.assertEqual(self.chart.call_args.args[0], games[3:])

    def test_a_range_without_enough_games_says_so_and_keeps_the_menu(self):
        """No chart is drawn for no games or one game, and another range can be chosen."""
        self.history["ann"] = self.days_ago(20)
        for label, text, footer in (
            ("7 days", "Last 7 days · No LP history recorded.", None),
            ("1 day", "Today · No LP history recorded.", None),
            ("2 weeks", "Last 14 days · No LP history recorded.", None),
            ("3 months", "Last 90 days\n**Net LP:** +10", "One game is not enough for a graph."),
        ):
            with self.subTest(label=label):
                async def scenario():
                    """Choose the range on a new post."""
                    return last_edit(await pick((await self.open())["view"], label, RANGE))
                edit = asyncio.run(scenario())
                self.assertTrue(edit["embed"].description.startswith(text))
                self.assertEqual(edit["embed"].footer.text if edit["embed"].footer else None, footer)
                self.assertNotIn("file", edit)
                self.assertEqual(chosen(edit["view"], RANGE), label)
        self.chart.assert_not_called()

    def test_older_posts_keep_their_own_number_of_days(self):
        """A saved number that the menu does not offer still draws, with nothing selected."""
        self.history = {"ann": [], "alt": self.days_ago(50, 44, 3)}
        self.records[MESSAGE] = {"kind": "account_switch", "payload": {
            "command": "lp-graph", "settings": {"queue": "solo", "days": 45, "round_sessions": True}}}
        interaction = asyncio.run(pick_after_restart(
            "alt", account_switch.register_account_switch, "account:switch"))
        edit = last_edit(interaction)
        self.assertIn("Last 45 days", edit["embed"].description)
        self.assertEqual(len(self.chart.call_args.args[0]), 2)
        self.assertFalse(any(option.default for option in dropdown(edit["view"], RANGE).options))

    def test_an_untracked_player_has_no_range_menu(self):
        """There is nothing to choose a range of."""
        self.history["ann"] = None
        reply = asyncio.run(self.open())
        self.assertIsNone(dropdown(reply["view"], RANGE))


class SharedDaysTests(unittest.IsolatedAsyncioTestCase):
    async def test_pacific_days_across_clock_changes(self):
        """Keep an evening game on its Pacific day, also when a day has 23 or 25 hours."""
        for month, day in ((12, 23), (3, 8), (11, 1)):
            now = datetime(2026, month, day, 21, tzinfo=PACIFIC)
            midnight = now.replace(hour=0)
            before = entry(midnight - timedelta(hours=3))
            first = entry(midnight)
            evening = entry(now.replace(hour=18))
            state = PlayerState(history={SOLO_QUEUE_ID: [before, first, evening]})
            target = Target("p", "NA1", "Player#TAG")
            for draw, expected in (
                (lambda: today._today_reply(target, queue="solo", state=state), [first, evening]),
                (lambda: lp_graph._lp_graph_reply(target, queue="solo", days=1, state=state), [first, evening]),
                (lambda: lp_graph._lp_graph_reply(target, queue="solo", days=2, state=state), [before, first, evening]),
            ):
                with self.subTest(date=(month, day)), patch("bot_app.lp_history.datetime") as clock, \
                        patch.object(lp_graph, "render_lp_chart", return_value=None), \
                        patch("bot_app.lp_history.summarize", wraps=summarize) as summary:
                    clock.now.side_effect = now.astimezone
                    await draw()
                    self.assertEqual(summary.call_args.args[0], expected)


class SessionTests(unittest.IsolatedAsyncioTestCase):
    def check(self, now, offsets, kept):
        """Select one day from games at minute offsets around midnight."""
        midnight = now.replace(hour=0, minute=0)
        history = [entry(midnight + timedelta(minutes=offset)) for offset in offsets]
        chosen = recent_standings(history, 1, now=now)
        self.assertEqual([round((e["t"] - midnight.timestamp()) / 60) for e in chosen], kept)
        return chosen

    def test_session_crossing_midnight_is_always_whole(self):
        """Round up whether most of the session came before or after midnight."""
        now = datetime(2026, 12, 24, 9, tzinfo=PACIFIC)
        self.check(now, [-10, 30, 70, 110], [-10, 30, 70, 110])
        self.check(now, [-200, -120, -40, 5], [-200, -120, -40, 5])

    def test_session_stops_at_the_first_long_gap(self):
        """Chain games up to the limit, and no further."""
        now = datetime(2026, 12, 24, 9, tzinfo=PACIFIC)
        limit = SESSION_GAP_SECONDS // 60
        self.check(now, [-900, -31 - limit, -30, 10], [-31 - limit, -30, 10])
        self.check(now, [-30 - limit, -30, 10], [-30 - limit, -30, 10])
        self.check(now, [10 - limit, 10], [10 - limit, 10])
        self.check(now, [9 - limit, 10], [10])

    def test_midnight_outside_a_session_keeps_the_calendar_day(self):
        """Leave the boundary alone, and never pull in yesterday without a game today."""
        now = datetime(2026, 12, 24, 9, tzinfo=PACIFIC)
        self.check(now, [-300, 60], [60])
        self.check(now, [-30, -5], [])

    def test_included_session_is_dated_truthfully(self):
        """Keep the real date of a game before midnight on the axis."""
        now = datetime(2026, 12, 24, 9, tzinfo=PACIFIC)
        chosen = self.check(now, [-60, 30], [-60, 30])
        if charts_lp.MATPLOTLIB_AVAILABLE:
            self.assertEqual(drawn_dates(chosen), ["12/23", "12/24"])

    def test_one_game_before_a_rounded_session_is_added(self):
        """Add one real game wherever rounding moved the start."""
        now = datetime(2026, 12, 24, 9, tzinfo=PACIFIC)
        chosen = self.check(now, [-3000, -2000, -60, 30], [-2000, -60, 30])
        self.assertEqual(summarize(chosen).games, 3)
        self.check(now, [-2000, 30], [30])

    def test_entries_that_are_not_games_are_skipped(self):
        """Look past a baseline standing to the game before it."""
        now = datetime(2026, 12, 24, 9, tzinfo=PACIFIC)
        midnight = now.replace(hour=0)
        game, baseline, late, today = (entry(midnight + timedelta(minutes=m)) for m in (-3000, -2000, -60, 30))
        del baseline["m"]
        self.assertEqual(recent_standings([game, baseline, late, today], 1, now=now), [game, late, today])
        self.assertEqual(recent_standings([baseline, late, today], 1, now=now), [late, today])
        unattributed = {**baseline, "m": None, "s": "NA1_1", "d": None}
        self.assertEqual(recent_standings([unattributed, late, today], 1, now=now), [unattributed, late, today])

    def test_no_game_is_added_across_a_reset(self):
        """Recognize a reset by season games, by the ranked year, or by a lost tier."""
        now = datetime(2027, 1, 7, 9, tzinfo=PACIFIC)
        midnight = now.replace(hour=0)
        before, late, today = (entry(midnight + timedelta(minutes=m)) for m in (-3000, -60, 30))
        history = [before, late, today]
        self.assertEqual(recent_standings(history, 1, now=now), history)
        self.assertEqual(recent_standings(history, 1, now=now, server="NA1"), [late, today])
        for changes in ({"games": 90}, {"v": 2300}):
            with self.subTest(changes=changes):
                edited = [{**before, **changes}, {**late, "games": 1}, today]
                self.assertEqual(recent_standings(edited, 1, now=now), edited[1:])

    def test_clock_changes_do_not_break_sessions(self):
        """Measure real elapsed time around 23- and 25-hour days."""
        for month, day in ((3, 8), (3, 9), (11, 1), (11, 2)):
            with self.subTest(date=(month, day)):
                self.check(datetime(2026, month, day, 21, tzinfo=PACIFIC), [-300, -50, 20], [-300, -50, 20])

    async def test_a_late_session_counts_without_a_note(self):
        """Every command adds the whole session and the game before it, and says nothing of it."""
        now = datetime(2026, 12, 24, 9, tzinfo=PACIFIC)
        midnight = now.replace(hour=0)
        history = [entry(midnight + timedelta(minutes=minutes), delta, value) for minutes, delta, value in (
            (-5000, 40, 1450), (-3000, 5, 1455), (-60, 7, 1462), (30, 9, 1471))]
        target = Target("p", "NA1", "Player#TAG")
        found = AsyncMock(return_value=(target, PlayerState(history={SOLO_QUEUE_ID: history})))
        no_chart = Mock(return_value=None)
        for name, cog, lookup, args, lines in (
            ("today", TodayCommands(None), {"history_target": found}, ("solo",), ("**Net LP:** +21", "3W–0L")),
            ("lp_graph", LpGraphCommands(None), {"history_target": found, "render_lp_chart": no_chart, "_DEFAULT_DAYS": 1},
             ("solo",), ("**Net LP:** +21", "3W–0L")),
            ("tft_lp_graph", TftLpGraphCommands(), {
                "tft_target_for": AsyncMock(return_value=target), "tft_rank_history": Mock(return_value=history),
                "render_lp_chart": no_chart, "_DAYS": 1}, (), ("3 recorded standings", "+16 LP")),
        ):
            ctx = SimpleNamespace(defer=AsyncMock(), respond=AsyncMock())
            with self.subTest(command=name), patch("bot_app.lp_history.datetime") as clock, \
                    patch.multiple(f"bot_app.commands.{name}", log_command=Mock(), **lookup):
                clock.now.side_effect = now.astimezone
                await getattr(cog, name).callback(cog, ctx, None, None, *args)
                text = ctx.respond.await_args.kwargs["embed"].description
                for line in lines:
                    self.assertIn(line, text)
                for word in ("session", "earlier", "12/23"):
                    self.assertNotIn(word, text)


if __name__ == "__main__":
    unittest.main()

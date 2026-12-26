"""Published snapshots, server-scoped routing, and deferred recap replay."""

from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

import discord

from bot_app import daily_summary as daily
from bot_app.commands.daily_recap import DailyRecapCommands
from bot_app.command_views import register_persistent_command_views
from tests.test_daily_summary import announcement, at


class SnapshotTests(unittest.IsolatedAsyncioTestCase):
    async def test_persistent_buttons_acknowledge_before_edit_and_restore_selected_page(self):
        embeds = [discord.Embed(title="First"), discord.Embed(title="Second")]
        embeds[1].add_field(name="Player", value="One#NA1\nTwo#NA1", inline=True)
        embeds[1].add_field(name="G", value="3\n2", inline=True)
        embeds[1].add_field(name="W/L · LP", value="1 / 0 · +18\n- · —", inline=True)
        view = daily.RecapPaginator(embeds)
        interaction = SimpleNamespace(response=SimpleNamespace(defer=AsyncMock()),
                                      edit_original_response=AsyncMock(),
                                      message=SimpleNamespace(id=42), channel_id=7)
        async def edit(**kwargs):
            interaction.response.defer.assert_awaited_once()
            self.assertEqual(kwargs["embed"].title, "Second")
        interaction.edit_original_response.side_effect = edit
        with patch.object(daily, "remember_embed_button_state") as remember:
            await view.next_button.callback(interaction)
        self.assertTrue(view.is_persistent())
        self.assertEqual(view.render().fields[0].value, "One (3)\nTwo (2)")
        self.assertEqual(view.render().fields[1].value, "1/0\n\u200b")
        self.assertEqual(view.render().fields[2].value, "+18\n\u200b")
        self.assertEqual(embeds[1].fields[2].value, "1 / 0 · +18\n- · —")
        self.assertTrue(view.next_button.disabled)
        self.assertFalse(view.previous_button.disabled)
        message_id, channel_id, kind, payload = remember.call_args.args
        self.assertEqual((message_id, channel_id, kind, payload["page"]), (42, 7, "daily_recap", 1))
        bot = Mock()
        with patch("bot_app.command_views.load_embed_button_states", return_value=[
            {"message_id": message_id, "channel_id": channel_id, "kind": kind, "payload": payload},
        ]):
            self.assertEqual(register_persistent_command_views(bot), 1)
        restored = bot.add_view.call_args.args[0]
        self.assertEqual(restored.render().title, "Second")
        self.assertEqual(restored.render().to_dict(), view.render().to_dict())
        self.assertTrue(restored.is_persistent())
        self.assertEqual([item.custom_id for item in restored.children],
                         [item.custom_id for item in view.children])

    def test_legacy_columns_upgrade_without_changing_saved_state(self):
        embed = discord.Embed(title="Daily Recap")
        for name, value in [("Player", "Player#NA1\nOther#EUW (TFT)"),
                            ("Record", "2 / 1 W / L · 1 unavailable\n0 / 0 Top 4 / Bottom 4 · 3 unavailable"),
                            ("Recorded LP change", "+18 (1 games)\n—")]:
            embed.add_field(name=name, value=value, inline=True)
        state = {"channels": {"1": {"latest": {"embeds": [embed.to_dict()]}}}}
        with patch.object(daily, "read_json", return_value=state), patch.object(daily, "write_json") as write:
            result = daily.latest_recap(1)[0]
        self.assertEqual([f.name for f in result.fields], ["Player (Games)", "W/L", "LP"])
        self.assertEqual([f.value for f in result.fields],
                         ["Player (4)\nOther (TFT) (3)", "2/1\n\u200b", "+18\n\u200b"])
        self.assertEqual(state["channels"]["1"]["latest"]["embeds"][0], embed.to_dict())
        write.assert_not_called()
        # Four-column snapshots use the same compact replay as older records.
        embed.clear_fields()
        for name, value in [("Player", "Player#NA1\nOther#EUW (TFT)"), ("Games", "4\n3"),
                            ("W/L", "2 / 1 · 1 unavailable\n0 / 0 · 3 unavailable"),
                            ("LP Change", "+18\n—")]:
            embed.add_field(name=name, value=value, inline=True)
        state["channels"]["1"]["latest"]["embeds"] = [embed.to_dict()]
        with patch.object(daily, "read_json", return_value=state):
            upgraded = daily.latest_recap(1)[0]
        self.assertEqual(upgraded.to_dict(), result.to_dict())
        self.assertEqual(state["channels"]["1"]["latest"]["embeds"][0], embed.to_dict())

    async def test_recaps_posted_with_other_queues_keep_their_title_and_numbers(self):
        embeds = []
        for title, players in (("Daily Recap — Dec 22", "One (5)\nTwo (TFT) (3)"), ("Daily Recap — Dec 22", "Three (1)\nFour (2)")):
            embed = discord.Embed(title=title)
            for name, value in (("Player (Games)", players), ("W/L", "3/2\n2/1"), ("LP", "+18\n\u200b")):
                embed.add_field(name=name, value=value, inline=True)
            embeds.append(embed)
        saved = [embed.to_dict() for embed in embeds]
        with patch.object(daily, "read_json", return_value={"channels": {"1": {"latest": {"embeds": saved}}}}):
            self.assertEqual([embed.to_dict() for embed in daily.latest_recap(1)], saved)
        bot = Mock()
        with patch("bot_app.command_views.load_embed_button_states", return_value=[
            {"message_id": 1, "channel_id": 1, "kind": "daily_recap", "payload": {"embeds": saved, "page": 1}},
        ]):
            register_persistent_command_views(bot)
        self.assertEqual(bot.add_view.call_args.args[0].render().to_dict(), saved[1])

    async def test_snapshot_matches_post_and_survives_pruning_and_partial_new_day(self):
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(daily, "STATE_PATH", Path(directory)/"daily.json"), \
             patch.object(daily, "get_settings", return_value=SimpleNamespace(announcement_channel_id=1)), \
             patch.object(daily, "_hold_reason", new=AsyncMock(return_value=None)), \
             patch.object(daily, "load_guild_channels", return_value={}):
            channel = SimpleNamespace(id=1, send=AsyncMock())
            bot = SimpleNamespace(get_channel=Mock(return_value=channel))
            await daily.poll_daily_summary(bot, now=at(12, 6))
            daily.record_announcement(1, announcement(), now=at(12, 7))
            self.assertEqual(daily.latest_recap(1), [])
            await daily.poll_daily_summary(bot, now=at(13, 4))
            saved = daily.latest_recap(1)
            posted = channel.send.await_args.kwargs
            self.assertEqual([e.to_dict() for e in saved], [e.to_dict() for e in posted["view"].items])
            self.assertEqual(saved[0].to_dict(), posted["embed"].to_dict())
            self.assertEqual([e.title.split(" — ")[0] for e in saved], [page.title for page in daily.RECAP_PAGES])
            self.assertEqual(daily.latest_recap(2), [])
            daily._mark_page(1, "2026-10-13", 1)
            self.assertEqual([e.to_dict() for e in daily.latest_recap(1)], [e.to_dict() for e in saved])
            daily.record_announcement(1, announcement("later"), now=at(13)+timedelta(days=30))
            self.assertIn("2026-10-12", daily._state(0)["channels"]["1"]["sent"])
            self.assertEqual([e.to_dict() for e in daily.latest_recap(1)], [e.to_dict() for e in saved])


def games(count, queue, prefix="P", start=0):
    """Journal events with one game each for this many players."""
    return {f"lol:{queue}-{prefix}{index}": {
        "game_type": "lol", "queue_id": queue, "unavailable": False,
        "players": [{"puuid": f"{prefix}{index}", "name": f"{prefix}{index}#NA1", "win": True, "lp": None}],
    } for index in range(start, start + count)}


class RecapPageTests(unittest.IsolatedAsyncioTestCase):
    """Solo, Flex, and Other Games pages behind one set of buttons."""

    def setUp(self):
        self.cache = Mock()
        self.cache.remake_match_ids.return_value = set()
        self.cache.match_queue_id.return_value = None
        cache_patch = patch.object(daily, "get_match_cache", return_value=self.cache)
        cache_patch.start()
        self.addCleanup(cache_patch.stop)

    def pages(self, events):
        """Build a day's embeds from keyed events."""
        return daily.recap_embeds(events, *daily.completed_window(at(13)))

    async def press(self, view, label):
        """Press a visible, enabled button; check the order and return what was saved."""
        button = next(item for item in view.children if item.label == label)
        self.assertFalse(button.disabled)
        order = []
        interaction = SimpleNamespace(
            response=SimpleNamespace(defer=AsyncMock(side_effect=lambda: order.append("acknowledge"))),
            edit_original_response=AsyncMock(side_effect=lambda **_: order.append("edit")),
            message=SimpleNamespace(id=42), channel_id=7)
        with patch.object(daily, "remember_embed_button_state", side_effect=lambda *_: order.append("save")) as save:
            await button.callback(interaction)
        self.assertEqual(order, ["acknowledge", "edit", "save"])
        self.assertEqual(interaction.edit_original_response.await_args.kwargs["embed"].to_dict(), view.render().to_dict())
        return save.call_args.args[3]

    def rows(self, view):
        """Return the visible button labels by row."""
        return [[item["label"] for item in row["components"]] for row in view.to_components()]

    def restore(self, payload):
        """Rebuild a view from its saved state, as after a restart."""
        bot = Mock()
        with patch("bot_app.command_views.load_embed_button_states", return_value=[
            {"message_id": 1, "channel_id": 7, "kind": "daily_recap", "payload": payload},
        ]):
            register_persistent_command_views(bot)
        return bot.add_view.call_args.args[0]

    async def test_flex_matches_solo_and_other_games_counts_modes(self):
        def match(queue, *players, **extra):
            return {"game_type": "lol", "queue_id": queue, "unavailable": False, "players": [
                {"puuid": name, "name": f"{name}#NA1", "win": win, "lp": lp} for name, win, lp in players], **extra}
        events = {f"lol:{index}": event for index, event in enumerate((
            match(420, ("Solo", True, 20)), match(440, ("Down", False, -9), ("Up", True, 21)),
            match(440, ("Down", False, -11)), match(450, ("Zed", True, None), ("Ann", True, None)),
            match(450, ("Zed", False, None)), match(400, ("Zed", True, None)),
            match(1700, ("Ann", True, None)), match(1710, ("Ann", True, None)),
            match(2400, ("Bob", None, None), unavailable=True),
            match(450, ("Gone", True, None), remake=True), match(None, ("Lost", True, 5)),
        ))}
        events["tft:1"] = {"game_type": "tft", "queue_id": 1100, "unavailable": False,
                           "players": [{"puuid": "t", "name": "T", "win": None, "placement": 1, "lp": 9}]}
        solo, flex, other = self.pages(events)
        self.assertEqual(solo.to_dict(), daily.summary_embeds(
            [events["lol:0"]], *daily.completed_window(at(13)))[0].to_dict())
        self.assertEqual((flex.title, flex.description, flex.color, flex.footer.text), (
            "Daily Ranked Flex Recap — Oct 12", "**2 games** · **+1 LP**", discord.Color.green(),
            "Ranked Flex · 4 AM Pacific reset"))
        self.assertEqual([(field.name, field.value) for field in flex.fields], [
            ("Up · 🟦 +21 LP", "1W 0L · 1 game"), ("Down · 🟥 −20 LP", "0W 2L · 2 games")])
        self.assertEqual((other.title, other.description, other.color, other.footer.text), (
            "Daily Other Games Recap — Oct 12", "**6 games**", discord.Color.light_grey(),
            "ARAM, normals and other modes · 4 AM Pacific reset"))
        self.assertEqual([(field.name, field.value) for field in other.fields], [
            ("Ann · 3 games", "2 Arena · 1 ARAM"), ("Zed · 3 games", "2 ARAM · 1 Normal (Draft)"),
            ("Bob · 1 game", "1 ARAM: Mayhem")])

    async def test_empty_day_has_three_worded_pages(self):
        self.assertEqual([embed.description for embed in self.pages({})], [
            "No ranked solo games this gaming day.", "No ranked flex games this gaming day.",
            "No other games this gaming day."])

    async def test_buttons_switch_pages_and_movement_stays_within_an_overflowing_page(self):
        view = daily.RecapPaginator(self.pages({**games(1, 420), **games(17, 440), **games(9, 450)}))
        modes, moves = ["Solo", "Flex", "Other Games"], ["« First", "◀ Prev", "Next ▶", "Last »"]
        self.assertTrue(view.is_persistent())
        self.assertEqual(view.render().title, "Daily Ranked Solo Recap — Oct 12")
        self.assertEqual(self.rows(view), [modes])
        self.assertEqual([(item.disabled, item.style.name) for item in view.children],
                         [(True, "primary"), (False, "secondary"), (False, "secondary")])
        await self.press(view, "Flex")
        self.assertEqual(self.rows(view), [modes, moves])
        self.assertIn("Page 1/3", view.render().footer.text)
        self.assertTrue(view.first_button.disabled and view.previous_button.disabled)
        await self.press(view, "Last »")
        self.assertIn("Ranked Flex · 4 AM Pacific reset · Page 3/3", view.render().footer.text)
        self.assertTrue(view.next_button.disabled and view.last_button.disabled)
        await self.press(view, "◀ Prev")
        self.assertIn("Page 2/3", view.render().footer.text)
        await self.press(view, "« First")
        # A second quick press on a button that has just been disabled stays on the page.
        with patch.object(daily, "remember_embed_button_state"):
            await view.previous_button.callback(SimpleNamespace(
                response=SimpleNamespace(defer=AsyncMock()), edit_original_response=AsyncMock(),
                message=SimpleNamespace(id=42), channel_id=7))
        self.assertIn("Ranked Flex · 4 AM Pacific reset · Page 1/3", view.render().footer.text)
        await self.press(view, "Other Games")
        self.assertIn("other modes · 4 AM Pacific reset · Page 1/2", view.render().footer.text)
        await self.press(view, "Solo")
        self.assertEqual(self.rows(view), [modes])

    async def test_restart_restores_the_open_page_and_keeps_every_button_working(self):
        view = daily.RecapPaginator(self.pages({**games(1, 420), **games(9, 440)}))
        await self.press(view, "Flex")
        saved = await self.press(view, "Next ▶")
        restored = self.restore(saved)
        self.assertEqual(restored.render().to_dict(), view.render().to_dict())
        self.assertEqual(restored.to_components(), view.to_components())
        self.assertEqual([item.custom_id for item in restored.children], [
            "daily_recap:page:solo", "daily_recap:page:flex", "daily_recap:page:other",
            "daily_recap:first", "daily_recap:previous", "daily_recap:next", "daily_recap:last"])
        await self.press(restored, "Solo")
        # Movement buttons that were hidden at the restart appear again and work.
        restored = self.restore({**saved, "page": 0})
        await self.press(restored, "Flex")
        await self.press(restored, "Next ▶")
        self.assertIn("Page 2/2", restored.render().footer.text)

    async def test_older_recaps_keep_their_own_buttons(self):
        solo = daily.summary_embeds(list(games(9, 420).values()), *daily.completed_window(at(13)))
        columns = [discord.Embed(title="Daily Recap — Dec 22").set_footer(text=f"Page {page}/2") for page in (1, 2)]
        for embeds in (solo, columns):
            view = self.restore({"embeds": [embed.to_dict() for embed in embeds], "page": 0})
            self.assertEqual(self.rows(view), [["« First", "◀ Prev", "Next ▶", "Last »"]])
            await self.press(view, "Next ▶")
            self.assertEqual(view.render().to_dict(), embeds[1].to_dict())
            self.assertTrue(view.next_button.disabled)


class DailyRecapCommandTests(unittest.IsolatedAsyncioTestCase):
    def context(self, guild_id=10):
        return SimpleNamespace(author=SimpleNamespace(id=1), channel=SimpleNamespace(id=100),
                               guild=SimpleNamespace(id=guild_id) if guild_id else None,
                               defer=AsyncMock(), respond=AsyncMock())

    async def invoke(self, ctx, bot=None):
        await DailyRecapCommands.daily_recap.callback(DailyRecapCommands(bot or Mock()), ctx)

    async def test_current_channel_defers_before_read_and_replays_pages(self):
        ctx = self.context()
        embeds = daily.summary_embeds([], *daily.completed_window(at(13)))
        # Duplicate pages are enough to exercise the shared paginator without changing saved content.
        def read(channel_id):
            ctx.defer.assert_awaited_once()
            self.assertEqual(channel_id, 100)
            return embeds * 2
        with patch("bot_app.commands.daily_recap.log_command"), \
             patch("bot_app.commands.daily_recap.latest_recap", side_effect=read), \
             patch("bot_app.commands.daily_recap.remember_recap_view", new=AsyncMock()) as remember, \
             patch("bot_app.commands.daily_recap.load_guild_channels") as routes:
            await self.invoke(ctx)
        remember.assert_awaited_once_with(ctx.respond.return_value, 100, ctx.respond.await_args.kwargs["view"])
        routes.assert_not_called()
        result = ctx.respond.await_args.kwargs
        self.assertEqual(result["embed"].to_dict(), embeds[0].to_dict())
        self.assertIsNotNone(result["view"])
        self.assertEqual(result["view"].max_page, 1)
        self.assertTrue(result["view"].is_persistent())

    async def test_other_channel_uses_server_route(self):
        ctx = self.context()
        embeds = daily.summary_embeds([], *daily.completed_window(at(13)))
        with patch("bot_app.commands.daily_recap.log_command"), \
             patch("bot_app.commands.daily_recap.latest_recap", side_effect=[[], embeds]) as read, \
             patch("bot_app.commands.daily_recap.load_guild_channels", return_value={"10": 200}):
            await self.invoke(ctx)
        self.assertEqual([c.args[0] for c in read.call_args_list], [100, 200])
        self.assertEqual(ctx.respond.await_args.kwargs["embed"].to_dict(), embeds[0].to_dict())
        self.assertNotIn("view", ctx.respond.await_args.kwargs)

    async def test_fallback_does_not_expose_another_servers_recap(self):
        for fallback_guild, expected in [(10, [100, 200]), (11, [100])]:
            ctx = self.context()
            bot = SimpleNamespace(get_channel=Mock(return_value=SimpleNamespace(id=200, guild=SimpleNamespace(id=fallback_guild))))
            with patch("bot_app.commands.daily_recap.log_command"), \
                 patch("bot_app.commands.daily_recap.latest_recap", return_value=[]) as read, \
                 patch("bot_app.commands.daily_recap.load_guild_channels", return_value={}), \
                 patch("bot_app.commands.daily_recap.get_settings", return_value=SimpleNamespace(announcement_channel_id=200)):
                await self.invoke(ctx, bot)
            self.assertEqual([c.args[0] for c in read.call_args_list], expected)
            self.assertIn("No daily recap", ctx.respond.await_args.kwargs["embed"].description)
            self.assertEqual(ctx.respond.await_args.kwargs["embed"].title, "Daily Recap")

    async def test_dm_explains_server_requirement_without_reading_state(self):
        ctx = self.context(None)
        with patch("bot_app.commands.daily_recap.log_command"), patch("bot_app.commands.daily_recap.latest_recap") as read:
            await self.invoke(ctx)
        ctx.defer.assert_awaited_once()
        read.assert_not_called()
        self.assertTrue(ctx.respond.await_args.kwargs["ephemeral"])

"""Regression coverage for combined personal win-rate filters."""
import unittest
from copy import deepcopy
from bot_app.winrate import record
from bot_app.ddragon import ItemMetadata


class WinrateTests(unittest.TestCase):
    def test_combined_filters_boundaries_and_inventory(self):
        metadata = {
            1: ItemMetadata(1, "Full item", (), (10,), 3),
            2: ItemMetadata(2, "Boots", ("Boots",), (10,), 3),
            3: ItemMetadata(3, "Component", (), (10,), 2, (1,)),
        }
        def match(identifier, win=True):
            return {"metadata": {"matchId": identifier}, "info": {
                "gameDuration": 1500, "queueId": 420, "participants": [{
                    "puuid": "p", "championName": "MonkeyKing", "win": win,
                    "teamId": 200, "teamPosition": "TOP",
                    "item0": 1, "item1": 1, "item2": 1, "item3": 2,
                    "item4": 3, "item5": 999}]}}
        good = match("a")
        loss = match("b", False)
        short = match("c")
        short["info"]["gameDuration"] = 1499
        blue = match("d")
        blue["info"]["participants"][0]["teamId"] = 100
        component = match("e")
        component["info"]["participants"][0]["item2"] = 3
        remake = match("f")
        remake["info"]["participants"][0]["gameEndedInEarlySurrender"] = True
        data = [good, deepcopy(good), loss, short, blue, component, remake]
        self.assertEqual(record(data, "p", "Wukong", "All Games", "Top", 25, 3, "Red", metadata), (2, 1))
        self.assertEqual(record(data, "p", items=4, metadata=metadata), (0, 0))
        self.assertEqual(record(data, "p", side="Blue"), (1, 1))
        self.assertEqual(record(data, "p", queue="ARAM"), (0, 0))
        self.assertEqual(record(data, "p", champion="Ahri"), (0, 0))
        self.assertEqual(record(data, "p", role="Support"), (0, 0))
        self.assertEqual(record(data, "p", items=3, metadata={}), (0, 0))


class RankedSeasonTests(unittest.TestCase):
    def test_ranked_scopes_and_server_openings(self):
        from bot_app.winrate import ranked_season_start
        from datetime import datetime, timezone
        expected = int(datetime(2026, 1, 8, 20, tzinfo=timezone.utc).timestamp())
        for scope in ("Ranked", "Ranked Solo/Duo", "Ranked Flex"):
            self.assertEqual(ranked_season_start(scope, "NA1"), expected)
        self.assertIsNone(ranked_season_start("All Games", "NA1"))
        self.assertEqual(ranked_season_start("Ranked", "KR"), expected - 17 * 3600)

    def test_scan_bounds_requests_and_excludes_old_cache(self):
        from unittest.mock import patch, MagicMock
        from types import SimpleNamespace
        from bot_app.commands.winrate import load_record
        from bot_app.winrate import ranked_season_start
        cutoff = ranked_season_start("Ranked", "NA1")
        def match(mid, timestamp):
            info = {"gameDuration": 1800, "queueId": 420,
                    "participants": [{"puuid": "p", "win": True}]}
            if timestamp is not None:
                info["gameStartTimestamp"] = timestamp
            return {"metadata": {"matchId": mid}, "info": info}
        data = [match("old", cutoff*1000-1), match("boundary", cutoff*1000),
                match("new", cutoff*1000+1), match("missing", None)]
        cache = MagicMock()
        cache.player_match_payloads.return_value = data
        client = MagicMock()
        client.match_ids.return_value = []
        target = SimpleNamespace(puuid="p", server="NA1")
        with patch("bot_app.commands.winrate.get_match_cache", return_value=cache), patch("bot_app.commands.winrate.get_client", return_value=client):
            self.assertEqual(load_record(target, None, "Ranked", "All Roles", None, None, None), (2, 2, False))
            self.assertEqual(client.match_ids.call_args.kwargs["start_time"], cutoff)
            self.assertEqual(load_record(target, None, "All Games", "All Roles", None, None, None), (4, 4, False))
            self.assertIsNone(client.match_ids.call_args.kwargs["start_time"])


class WinrateGraphTests(unittest.IsolatedAsyncioTestCase):
    def report(self):
        from bot_app.winrate import graph_report
        from bot_app.ddragon import ItemMetadata
        data = []
        for i, (seconds, win) in enumerate(((1500, True), (1800, False))):
            data.append({"metadata": {"matchId": str(i)}, "info": {
                "gameDuration": seconds, "queueId": 420,
                "participants": [{"puuid": "p", "win": win, "item0": 1, "teamId": 100 if win else 200}]}})
        return graph_report(data, "p", None, "Ranked", "All Roles", None,
                            {1: ItemMetadata(1, "Full", (), (10,), 3)}, None, False)

    async def test_threshold_counts_and_empty_samples(self):
        report = self.report()
        self.assertEqual(report["total"], {"games": 2, "wins": 1})
        self.assertEqual(report["duration"][5], {"threshold": 25, "games": 2, "wins": 1})
        self.assertEqual(report["duration"][6], {"threshold": 30, "games": 1, "wins": 0})
        self.assertEqual(report["items"][1]["games"], 2)
        self.assertEqual(report["items"][2]["games"], 0)
        self.assertEqual(report["sides"]["Blue"]["total"], {"games": 1, "wins": 1})
        self.assertEqual(report["sides"]["Red"]["total"], {"games": 1, "wins": 0})
        from bot_app.winrate_view import WinrateView
        import json
        restored = WinrateView(**json.loads(json.dumps(WinrateView(report, "Test", "Ranked").state())))
        self.assertTrue(restored.is_persistent())
        embed, file = restored.render()
        self.assertIn("50.0%", embed.description)
        self.assertIn(chr(10), embed.description)
        self.assertIsNotNone(file)
        file.close()

    async def test_acknowledge_before_render_and_save(self):
        from unittest.mock import AsyncMock, patch
        from types import SimpleNamespace
        from bot_app.winrate_view import WinrateView
        view = WinrateView(self.report(), "Test", "Ranked")
        interaction = SimpleNamespace(response=SimpleNamespace(defer=AsyncMock()),
                                      edit_original_response=AsyncMock(), message=object())
        def render(selected_view):
            interaction.response.defer.assert_awaited_once()
            return object(), None
        with patch.object(WinrateView, "render", render), patch(
            "bot_app.commands.shared.remember_view_state", new=AsyncMock()
        ) as save:
            await view.children[1].callback(interaction)
        self.assertEqual(save.call_args.args[2]["selected"], "items")
        self.assertEqual(interaction.edit_original_response.call_args.kwargs["attachments"], [])


class WinrateSchemaTests(unittest.TestCase):
    def test_graphs_replace_time_and_items_options(self):
        from bot_app.commands.winrate import WinrateCommands
        names = {option.name for option in WinrateCommands.winrate.options}
        self.assertNotIn("time", names)
        self.assertNotIn("items", names)
        self.assertNotIn("side", names)
        self.assertTrue({"champion", "queue", "role"} <= names)


class WinrateSideButtonTests(WinrateGraphTests):
    async def test_side_switch_preserves_graph_and_saves_selection(self):
        from unittest.mock import AsyncMock, patch
        from types import SimpleNamespace
        from bot_app.winrate_view import WinrateView
        view = WinrateView(self.report(), "Test", "Ranked", selected="items")
        interaction = SimpleNamespace(response=SimpleNamespace(defer=AsyncMock()),
                                      edit_original_response=AsyncMock(), message=object())
        with patch("bot_app.winrate_view.build_graph", return_value=None), patch(
            "bot_app.commands.shared.remember_view_state", new=AsyncMock()
        ) as save:
            await view.children[4].callback(interaction)
        interaction.response.defer.assert_awaited_once()
        state = save.call_args.args[2]
        self.assertEqual((state["selected"], state["side"]), ("items", "Red"))
        embed = interaction.edit_original_response.call_args.kwargs["embed"]
        self.assertIn("0.0%", embed.description)
        self.assertIn("Red", embed.description)
        restored = WinrateView(**state)
        self.assertEqual(restored.side, "Red")
        self.assertEqual(len(restored.children), 5)

    async def test_legacy_report_restores_without_invented_side_data(self):
        from bot_app.winrate_view import WinrateView
        report = self.report()
        del report["sides"]
        self.assertEqual(len(WinrateView(report, "Test", "Ranked").children), 2)


class WinrateUploadTests(unittest.IsolatedAsyncioTestCase):
    async def test_command_fetches_full_message_before_graph_upload(self):
        from unittest.mock import AsyncMock, MagicMock, patch
        from types import SimpleNamespace
        import io
        import discord
        from bot_app.commands.winrate import WinrateCommands
        from bot_app.commands import history_scan_limit
        channel = MagicMock()
        full = SimpleNamespace(edit=AsyncMock())
        channel.fetch_message = AsyncMock(return_value=full)
        reply = SimpleNamespace(id=123, channel=channel)
        ctx = SimpleNamespace(author=SimpleNamespace(id=99), defer=AsyncMock(),
                              respond=AsyncMock(return_value=reply))
        target = SimpleNamespace(riot_id="Player#NA1", server="NA1", puuid="p")
        file = discord.File(io.BytesIO(b"png"), filename="winrate.png")
        with patch.object(history_scan_limit, "_LIMITER", history_scan_limit.HistoryScanLimiter()), patch.object(
            history_scan_limit, "get_settings", return_value=SimpleNamespace(discord_owner_id=99)
        ), patch("bot_app.commands.winrate.target_for", new=AsyncMock(return_value=target)), patch(
            "bot_app.commands.winrate.log_command"
        ), patch("bot_app.commands.winrate.load_record", return_value={}), patch(
            "bot_app.commands.winrate.WinrateView"
        ) as view, patch("bot_app.commands.winrate.remember_view_state", new=AsyncMock()) as save:
            view.return_value.render.return_value = (discord.Embed(title="Win rate"), file)
            view.return_value.state.return_value = {}
            await WinrateCommands.winrate.callback(None, ctx, queue="Ranked")
        channel.fetch_message.assert_awaited_once_with(123)
        full.edit.assert_awaited_once()
        self.assertIs(full.edit.call_args.kwargs["file"], file)
        save.assert_awaited_once()
        file.close()

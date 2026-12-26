"""The Main/Alt dropdown on /winrate, /live-game, and replies that have no result."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import discord
from discord.ui.view import ViewStore

from bot_app import announce, announce_views, winrate_view
from bot_app.account_registry import link_account
from bot_app.announcement_models import (
    AccountSwitch, LiveGameAnnouncement, live_game_announcement_from_payload,
    live_game_announcement_payload,
)
from bot_app.command_views import register_persistent_command_views
from bot_app.commands import account_switch, history_scan_limit, shared, today, winrate
from bot_app.commands.match import match as match_module
from bot_app.commands.player import profile
from bot_app.commands.shared import Target
from bot_app.queues import FLEX_QUEUE_ID, SOLO_QUEUE_ID
from bot_app.riot import RiotAPIError
from bot_app.store import load_live_game_messages
from tests.test_account_switch import MESSAGE, LinkedCase, click, context, match_payload
from tests.test_main_alts import BOB

READER = 77


def dropdown(view, custom_id="account:switch"):
    """The account dropdown of a view, or None."""
    return next((item for item in view.children if item.custom_id == custom_id), None)


def chosen(view, custom_id="account:switch"):
    """The account that a view's dropdown shows as selected."""
    return next(o.value for o in dropdown(view, custom_id).options if o.default)


def last_edit(interaction):
    """What a click put on the post, whichever way it was sent."""
    calls = [*interaction.message.edit.await_args_list,
             *interaction.edit_original_response.await_args_list]
    return calls[-1].kwargs if calls else None


async def pick(view, choice, custom_id="account:switch"):
    """Use a dropdown on the view that is on screen."""
    interaction = click(choice)
    interaction.user = SimpleNamespace(id=READER)
    item = dropdown(view, custom_id)
    item.refresh_state(interaction)
    await item.callback(interaction)
    return interaction


async def pick_after_restart(choice, register, custom_id):
    """Use a dropdown when only the saved record is left."""
    store = ViewStore(Mock())
    register(SimpleNamespace(add_view=store.add_view))
    interaction = click(choice)
    interaction.user = SimpleNamespace(id=READER)
    before = asyncio.all_tasks()
    store.dispatch(discord.ComponentType.string_select.value, custom_id, interaction)
    await asyncio.gather(*(asyncio.all_tasks() - before))
    return interaction


def report(games):
    """A scanned history whose Blue side has one game fewer."""
    def part(count):
        """One side's totals."""
        row = [{"threshold": 0, "games": count, "wins": 1}]
        return {"total": {"games": count, "wins": 1}, "duration": row, "items": row}
    return {**part(games), "partial": False,
            "sides": {"All Sides": part(games), "Blue": part(games - 1), "Red": part(1)}}


class DropdownCase(LinkedCase):
    """Ann has a main and an alt."""

    def replace(self, module, **names):
        """Replace names in one module until the test ends."""
        for name, value in names.items():
            patcher = patch.object(module, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)


class WinrateDropdownTests(DropdownCase):
    def setUp(self):
        """Give each account its own number of games and start without a cooldown."""
        super().setUp()
        self.limiter = history_scan_limit.HistoryScanLimiter()
        self.scan = Mock(side_effect=lambda target, *_a, **_k: report(5 if target.puuid == "ann" else 9))
        self.replace(winrate, load_record=self.scan, load_embed_button_state=self.records.get)
        self.replace(history_scan_limit, _LIMITER=self.limiter,
                  get_settings=lambda: SimpleNamespace(discord_owner_id=0))
        async def teammate(_ctx, _server, name, **_options):
            """Find a teammate without asking Riot."""
            return Target(name.casefold(), "NA1", f"{name}#NA1")

        self.replace(winrate, target_for=teammate)
        self.replace(winrate_view, build_graph=lambda *_args: None)

    async def ask(self, **options):
        """Run the command and return its reply's arguments."""
        ctx = context()
        post = SimpleNamespace(id=MESSAGE, channel=SimpleNamespace(id=2), edit=AsyncMock())
        channel = SimpleNamespace(id=2, get_partial_message=lambda _id: post,
                                  fetch_message=AsyncMock(return_value=post))
        ctx.respond.return_value = SimpleNamespace(id=MESSAGE, channel=channel)
        await winrate.WinrateCommands.winrate.callback(None, ctx, **options)
        return (post.edit.await_args or ctx.respond.await_args).kwargs

    def test_switching_keeps_the_filters_graph_and_side(self):
        """The graph buttons keep the dropdown, and the other account opens on their choice."""
        async def scenario():
            """Choose items and Blue, then the alt."""
            view = (await self.ask(queue="Ranked Flex", role="Jungle"))["view"]
            self.assertEqual([o.label for o in dropdown(view).options], ["Main: Ann#NA1", "Alt: Alt#EUW"])
            for control in ("winrate:items", "winrate:side:Blue"):
                press = click("")
                await dropdown(view, control).callback(press)
                view = last_edit(press)["view"]
            self.assertEqual(chosen(view), "ann")
            return last_edit(await pick(view, "alt"))
        edit = asyncio.run(scenario())
        self.assertEqual((edit["view"].selected, edit["view"].side), ("items", "Blue"))
        self.assertEqual(chosen(edit["view"]), "alt")
        self.assertEqual(edit["embed"].title, "Win Rate — Alt#EUW")
        self.assertIn("Ranked Flex · Jungle", edit["embed"].description)
        self.assertEqual(edit["embed"].fields[2].value, "8")
        self.assertEqual(edit["attachments"], [])
        self.assertEqual([call.args[0].puuid for call in self.scan.call_args_list], ["ann", "alt"])
        self.assertEqual(self.scan.call_args.args[1:4], (None, "Ranked Flex", "Jungle"))

    def test_a_loaded_account_needs_no_scan_even_after_a_restart(self):
        """Going back is free during the cooldown, and the graph buttons are restored too."""
        async def scenario():
            """Load the alt, then restart and go back to the main."""
            view = (await self.ask())["view"]
            await pick(view, "alt")
            self.assertIn(READER, self.limiter.next_start)
            back = await pick_after_restart("ann", account_switch.register_account_switch, "account:switch")
            self.assertEqual(self.scan.call_count, 2)
            self.assertEqual(chosen(last_edit(back)["view"]), "ann")
            saved = {"message_id": MESSAGE, **self.records[MESSAGE]}
            self.assertEqual(saved["kind"], "winrate")
            restored = []
            with patch("bot_app.command_views.load_embed_button_states", return_value=[saved]):
                register_persistent_command_views(
                    SimpleNamespace(add_view=lambda view, message_id: restored.append(view)))
            press = click("")
            await dropdown(restored[0], "winrate:items").callback(press)
            return last_edit(press)["view"]
        view = asyncio.run(scenario())
        self.assertEqual((view.selected, chosen(view)), ("items", "ann"))

    def test_the_cooldown_belongs_to_whoever_clicks(self):
        """A refused click is private, scans nothing, and leaves the post alone."""
        async def scenario():
            """Click while the reader is still waiting."""
            view = (await self.ask())["view"]
            self.limiter.acquire(READER)
            running = await pick(view, "alt")
            self.limiter.release(READER, gave_result=True)
            return running, await pick(view, "alt")
        for interaction in asyncio.run(scenario()):
            self.assertIsNone(last_edit(interaction))
            interaction.followup.send.assert_awaited_once()
            self.assertTrue(interaction.followup.send.await_args.kwargs["ephemeral"])
        self.assertEqual(self.scan.call_count, 1)

    def test_a_failed_scan_starts_no_cooldown(self):
        """The reader can try again at once."""
        async def scenario():
            """Fail once, then succeed."""
            view = (await self.ask())["view"]
            self.scan.side_effect = [RiotAPIError("busy"), report(9)]
            with self.assertLogs("bot_app.commands.winrate", "ERROR"):
                failed = await pick(view, "alt")
            return failed, await pick(view, "alt")
        failed, worked = asyncio.run(scenario())
        self.assertIsNone(last_edit(failed))
        self.assertIn("failed", failed.followup.send.await_args.args[0])
        self.assertEqual(chosen(last_edit(worked)["view"]), "alt")

    def test_no_games_still_has_the_dropdown_and_one_account_has_none(self):
        """An empty main can be left; Bob has nothing to switch to."""
        self.scan.side_effect = lambda *_a, **_k: {
            "total": {"games": 0, "wins": 0}, "duration": [], "items": [], "partial": False}
        reply = asyncio.run(self.ask())
        self.assertIn("No games match", reply["embed"].description)
        self.assertEqual(chosen(reply["view"]), "ann")
        self.limiter.next_start.clear()
        link_account("alt", BOB, allow_reassign=True)
        self.assertIsNone(dropdown(asyncio.run(self.ask(username=f"<@{BOB}>"))["view"]))

    def test_with_a_teammate_only_the_first_player_changes(self):
        """The teammate, queue, and mode stay, without a scan or a cooldown."""
        draw = Mock(return_value=discord.Embed())
        self.replace(winrate, duo_embed=draw)

        async def scenario():
            """Switch in the sent view, then again after a restart."""
            view = (await self.ask(teammate="Bob", queue="Ranked"))["view"]
            await pick(view, "alt")
            await pick_after_restart("ann", account_switch.register_account_switch, "account:switch")
        asyncio.run(scenario())
        self.assertEqual([(c.args[0].puuid, c.args[1].puuid, c.kwargs["queue"]) for c in draw.call_args_list],
                         [("ann", "bob", "Ranked"), ("alt", "bob", "Ranked"), ("ann", "bob", "Ranked")])
        self.scan.assert_not_called()
        self.assertEqual(self.limiter.next_start, {})

    def test_posts_saved_with_a_game_mode_keep_it(self):
        """Switching accounts turns the old option into the queue, for pairs and groups."""
        bob = {"puuid": "bob", "server": "NA1", "riot_id": "Bob#NA1"}
        pair, groups = Mock(return_value=discord.Embed()), Mock(return_value=[])
        self.replace(winrate, duo_embed=pair, load_groups=groups)
        for mode, queue, expected in (
            ("ARAM", None, "ARAM"), ("arena", None, "Arena"), ("Ranked Flex", None, "Ranked Flex"),
            ("Clash", None, "Clash"), ("Ultimate Spellbook", None, "Ultimate Spellbook"),
            (None, "Ranked", "Ranked"), (None, None, "All Games"),
        ):
            for group in (None, "3 players"):
                with self.subTest(mode=mode, queue=queue, group=group):
                    self.records[MESSAGE] = {"kind": "account_switch", "payload": {
                        "command": "winrate together", "settings": {
                            "teammate": bob, "game_mode": mode, "group": group, "queue": queue, "unused": ["role"]}}}
                    interaction = asyncio.run(pick_after_restart(
                        "alt", account_switch.register_account_switch, "account:switch"))
                    interaction.followup.send.assert_not_awaited()
                    used = groups.call_args.args[3] if group else pair.call_args.kwargs["queue"]
                    self.assertEqual(used, expected)
                    saved = self.records[MESSAGE]["payload"]["settings"]
                    self.assertEqual((saved["queue"], saved["role"]), (expected, "All Roles"))
                    self.assertNotIn("game_mode", saved)
        self.assertTrue({700, 720} <= winrate.winrate_queue_ids("Clash"))

    def test_an_account_cannot_be_its_own_teammate(self):
        """The person's alt may be the teammate already."""
        self.replace(winrate, duo_embed=Mock(return_value=discord.Embed()))

        async def scenario():
            """Choose the alt, which is the teammate."""
            return await pick((await self.ask(teammate="Alt"))["view"], "alt")
        interaction = asyncio.run(scenario())
        self.assertIsNone(last_edit(interaction))
        interaction.followup.send.assert_awaited_once()

    def test_group_pages_keep_the_dropdown_and_a_short_list_loses_the_buttons(self):
        """The record follows the post from pages to a single result."""
        group = {"queue": "Ranked Flex", "games": 2, "wins": 1, "lineup_games": 2,
                 "players": [["Ann#NA1", "Top", "Garen"]] * 3}
        self.replace(winrate, load_groups=lambda target, *_a: [group] * (3 if target.puuid == "ann" else 1))

        async def scenario():
            """Turn a page, restart, turn another, then choose the alt."""
            view = (await self.ask(group="Any size"))["view"]
            await view.next_button.callback(click(""))
            saved = {"message_id": MESSAGE, **self.records[MESSAGE]}
            restored = []
            with patch("bot_app.command_views.load_embed_button_states", return_value=[saved]):
                register_persistent_command_views(
                    SimpleNamespace(add_view=lambda view, message_id: restored.append(view)))
            press = click("")
            await restored[0].next_button.callback(press)
            shown = last_edit(press)
            self.assertIn("Group 3/3", shown["embed"].footer.text)
            self.assertEqual(chosen(shown["view"]), "ann")
            return last_edit(await pick(shown["view"], "alt"))
        edit = asyncio.run(scenario())
        self.assertEqual([item.custom_id for item in edit["view"].children], ["account:switch"])
        self.assertEqual(self.records[MESSAGE]["kind"], "account_switch")


def lobby(puuid, queue):
    """A running game with one known player."""
    return {"platformId": "NA1", "gameId": 7, "gameQueueConfigId": queue, "participants": [
        {"puuid": puuid, "teamId": 100, "championId": 1, "riotId": f"{puuid}#NA1"}]}


class LiveDropdownTests(DropdownCase):
    def setUp(self):
        """Ann plays Solo and her alt Flex, unless a test ends a game."""
        super().setUp()
        self.games = {"ann": lobby("ann", SOLO_QUEUE_ID), "alt": lobby("alt", FLEX_QUEUE_ID)}
        self.modes = []

        async def embed(announcement, **options):
            """Record what is drawn."""
            self.modes.append((sorted(announcement.highlight_puuids), options))
            return discord.Embed()

        def live(game, players):
            """An announcement as the shared formatter makes it, without the dropdown."""
            return LiveGameAnnouncement("live", game, {players[0].puuid})

        client = SimpleNamespace(active_game=lambda puuid, _server: self.games.get(puuid))
        self.replace(profile, get_client=lambda: client, build_live_game_embed=embed,
                  format_live_game=live, tracked_players_in_lobby=lambda _game, target: [target])
        self.replace(announce_views, build_live_game_embed=embed, load_embed_button_state=self.records.get)
        self.replace(announce, remember_embed_button_state=lambda message, _channel, kind, payload:
                  self.records.__setitem__(message, {"kind": kind, "payload": payload}))

    async def ask(self):
        """Run /live-game for Ann and return the reply."""
        ctx = context()
        await profile.PlayerCommands.live_game.callback(None, ctx, None, None)
        return ctx.respond.await_args.kwargs

    def test_the_field_decides_so_automatic_posts_have_no_dropdown(self):
        """Both use one view, and the field survives saving."""
        async def controls(switch):
            """The controls for one announcement."""
            post = LiveGameAnnouncement("live", self.games["ann"], {"ann"}, account_switch=switch)
            restored = live_game_announcement_from_payload(live_game_announcement_payload(post))
            self.assertEqual(restored, post)
            return [item.custom_id for item in announce.LiveGameAnnouncementView(restored).children]
        rows = (("ann", "Ann#NA1", True), ("alt", "Alt#EUW", False))
        self.assertEqual(asyncio.run(controls(None)), ["embed:live:display"])
        self.assertEqual(asyncio.run(controls(AccountSwitch("ann", 0, rows))),
                         ["embed:live:display", "embed:live:account"])

    def test_switching_shows_the_other_lobby_in_the_same_display(self):
        """Ranks becomes Flex Rank in a Flex lobby, and back again after a restart."""
        async def scenario():
            """Show ranks, switch, restart, and switch back."""
            view = (await self.ask())["view"]
            shown = await pick(view, "ranks", "embed:live:display")
            view = last_edit(shown)["view"]
            press = click("alt")
            press.message.components = [SimpleNamespace(children=[dropdown(view, "embed:live:display")])]
            item = dropdown(view, "embed:live:account")
            item.refresh_state(press)
            await item.callback(press)
            there = last_edit(press)
            back = await pick_after_restart(
                "ann", announce.register_persistent_embed_views, "embed:live:account")
            return there, last_edit(back)
        there, back = asyncio.run(scenario())
        self.assertEqual(self.modes[-2][0], ["alt"])
        self.assertEqual((self.modes[-2][1]["rank_queue_id"], self.modes[-2][1]["show_rank_names"]),
                         (FLEX_QUEUE_ID, True))
        self.assertEqual(there["embed"].author.name, "Alt#EUW's Lobby")
        self.assertEqual(chosen(there["view"], "embed:live:account"), "alt")
        self.assertEqual(chosen(back["view"], "embed:live:account"), "ann")
        self.assertEqual(self.records[MESSAGE]["kind"], "live_game")
        self.assertEqual(load_live_game_messages(), {})  # Only automatic posts are cleaned up.

    def test_an_account_without_a_game_leaves_the_post_alone(self):
        """The reader is told privately, as for a Riot error."""
        async def scenario(change):
            """Switch to the alt after ``change``."""
            view = (await self.ask())["view"]
            change()
            return await pick(view, "alt", "embed:live:account")

        def fail(*_args):
            """Riot is down."""
            raise RiotAPIError("busy")
        for change, text in ((lambda: self.games.pop("alt"), "is not currently in a game"),
                             (lambda: self.replace(profile, get_client=lambda: SimpleNamespace(
                                 active_game=fail)), "Could not check live game status: busy")):
            interaction = asyncio.run(scenario(change))
            self.assertIsNone(last_edit(interaction))
            sent = interaction.followup.send.await_args.kwargs
            self.assertIn(text, sent["embed"].description)
            self.assertTrue(sent["ephemeral"])

    def test_a_reply_without_a_game_can_become_a_normal_live_post(self):
        """It then has the live post's own controls and record."""
        self.games.pop("ann")

        async def scenario():
            """Ask for the main, which is not playing, and choose the alt."""
            reply = await self.ask()
            self.assertIn("is not currently in a game", reply["embed"].description)
            self.assertEqual(self.records[MESSAGE]["kind"], "account_switch")
            return last_edit(await pick(reply["view"], "alt"))
        edit = asyncio.run(scenario())
        self.assertEqual([item.custom_id for item in edit["view"].children],
                         ["embed:live:display", "embed:live:account"])
        self.assertEqual(self.records[MESSAGE]["kind"], "live_game")

    def test_a_riot_error_has_no_dropdown(self):
        """Only an empty result can be switched."""
        def fail(*_args):
            """Riot is down."""
            raise RiotAPIError("busy")
        self.replace(profile, get_client=lambda: SimpleNamespace(active_game=fail))
        self.assertNotIn("view", asyncio.run(self.ask()))


class EmptyReplyTests(DropdownCase):
    def test_match_without_games_becomes_a_normal_match_post(self):
        """The alt's game opens with the match controls, saved as a match post."""
        client = SimpleNamespace(
            match_ids=lambda puuid, *_a, **_k: [] if puuid == "ann" else ["NA1_7"],
            match=lambda *_a: match_payload("alt"))
        self.replace(match_module, get_client=lambda: client,
                  build_announcement_embed=AsyncMock(return_value=(discord.Embed(), None)))
        self.replace(shared, get_client=lambda: client)
        self.replace(announce, remember_embed_button_state=lambda message, _channel, kind, payload:
                  self.records.__setitem__(message, {"kind": kind, "payload": payload}))

        async def scenario():
            """Ask for the main and choose the alt."""
            ctx = context()
            await match_module.MatchStatsCommands.match.callback(None, ctx, None, None)
            reply = ctx.respond.await_args.kwargs
            self.assertIn("No matching game found", reply["embed"].description)
            return last_edit(await pick(reply["view"], "alt"))
        edit = asyncio.run(scenario())
        controls = [item.custom_id for item in edit["view"].children]
        self.assertIn("embed:match:account", controls)
        self.assertNotIn("account:switch", controls)
        self.assertEqual(self.records[MESSAGE]["kind"], "match")

    def test_today_offers_the_alt_when_the_main_has_no_history(self):
        """A linked account whose LP was never saved is an empty result, not an error."""
        ctx = context()
        with patch("bot_app.commands.ranked_history.target_state", lambda _target: None), \
                patch.object(today, "target_state", lambda _target: None):
            asyncio.run(today.TodayCommands.today.callback(None, ctx, None, None))
        self.assertEqual(chosen(ctx.respond.await_args.kwargs["view"]), "ann")

    def test_a_removed_option_in_an_old_post_is_ignored(self):
        """Posts made before an option was removed still switch."""
        async def render(target, *, queue):
            """A renderer that no longer takes round_sessions."""
            return {"embed": discord.Embed(title=f"{target.puuid} {queue}")}
        with patch.dict(account_switch._RENDERERS, {"today": render}):
            reply = asyncio.run(account_switch.draw_reply(
                "today", [Target("alt", "EUW1", "Alt#EUW")], {"queue": "flex", "round_sessions": True}))
        self.assertEqual(reply["embed"].title, "alt flex")


class SettingMenuTests(DropdownCase):
    """A command's own menu next to the account dropdown."""

    def setUp(self):
        """Register a small command whose range can be changed."""
        super().setUp()
        self.drawn = []

        async def draw(target, *, queue, days):
            """Record what is drawn."""
            self.drawn.append((target.puuid, queue, days))
            return {"embed": discord.Embed()}
        for registry in ("_RENDERERS", "_MENUS"):
            patcher = patch.dict(getattr(account_switch, registry))
            patcher.start()
            self.addCleanup(patcher.stop)
        menu = account_switch.SettingMenu("days", "Range", {"1 day": 1, "1 week": 7})
        self.draw = account_switch.renders("ranged", menus=(menu,))(draw)

    async def send(self, target, days=7):
        """Send the first post and return its view."""
        ctx = context()
        settings = {"queue": "flex", "days": days}
        await account_switch.send_player_reply(
            ctx, "ranged", target, await self.draw(target, **settings), settings)
        return ctx.respond.await_args.kwargs["view"]

    def test_the_account_and_the_setting_keep_each_other(self):
        """Also after a restart, and in either order."""
        async def scenario():
            """Change the range, then the account, then restart and change both."""
            view = await self.send(Target("ann", "NA1", "Ann#NA1"))
            self.assertEqual([item.custom_id for item in view.children],
                             ["account:set:days", "account:switch"])
            view = last_edit(await pick(view, "1 day", "account:set:days"))["view"]
            view = last_edit(await pick(view, "alt"))["view"]
            self.assertEqual((chosen(view, "account:set:days"), chosen(view)), ("1 day", "alt"))
            register = account_switch.register_account_switch
            await pick_after_restart("1 week", register, "account:set:days")
            await pick_after_restart("ann", register, "account:switch")
        asyncio.run(scenario())
        self.assertEqual(self.drawn, [("ann", "flex", 7), ("ann", "flex", 1), ("alt", "flex", 1),
                                      ("alt", "flex", 7), ("ann", "flex", 7)])

    def test_one_account_or_an_unlinked_player_still_gets_the_menu(self):
        """An unusual value selects nothing, and an old choice is refused privately."""
        async def scenario():
            """Use the menu on a player nobody tracks."""
            view = await self.send(Target("stranger", "KR", "Who#KR"), days=30)
            self.assertEqual([item.custom_id for item in view.children], ["account:set:days"])
            self.assertFalse(any(o.default for o in view.children[0].options))
            await pick(view, "1 day", "account:set:days")
            return await pick(view, "1 year", "account:set:days")
        refused = asyncio.run(scenario())
        self.assertEqual(self.drawn[-1], ("stranger", "flex", 1))
        self.assertIsNone(last_edit(refused))
        self.assertTrue(refused.followup.send.await_args.kwargs["ephemeral"])

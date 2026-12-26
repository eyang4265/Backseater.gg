"""Player lookup, the switch dropdown, /account, and one person in one match twice."""

import asyncio
import json
import time
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import discord
from discord.ext.commands import NotOwner
from discord.ui.view import ViewStore

import bot_app.daily_summary  # noqa: F401  (its lock must be made on the main thread)
import main
from bot_app import announce, post_records
from bot_app.account_labels import account_labels
from bot_app.account_registry import link_account, set_main_account, track_account
from bot_app.announcement_models import (
    AccountSwitch, MatchAnnouncement, match_announcement_from_payload, match_announcement_payload,
)
from bot_app.commands import account as account_module
from bot_app.commands import account_switch, mastery, register_all, shared, today
from bot_app.commands.command_directory import is_owner_only, owner_only_commands
from bot_app.commands.leaderboard import _leaderboard_embed
from bot_app.commands.match import match as match_module
from bot_app.commands.shared import Target
from bot_app.leaderboard import leaderboard_rows
from bot_app.queues import SOLO_QUEUE_ID
from bot_app.ranks import RankSnapshot
from bot_app.riot import RiotAPIError
from bot_app.store import (
    Account, load_accounts, load_live_game_state, load_tft_accounts, load_tracker_state,
    save_tft_accounts, save_tracker_state, update_accounts,
)
from bot_app.tracker import _LOBBIES, collect_new_live_games, collect_new_matches
from tests.support import patch_all
from tests.test_main_alts import ANN, BOB, MainAltCase, history, saved_lp

MESSAGE = 1


def context(author=ANN, **options):
    """A slash-command context whose replies are recorded."""
    return SimpleNamespace(
        author=SimpleNamespace(id=int(author)), defer=AsyncMock(), options=options, value="",
        respond=AsyncMock(return_value=SimpleNamespace(id=MESSAGE, channel=SimpleNamespace(id=2))),
    )


def click(choice, message=None):
    """A dropdown click on a sent post."""
    message = message or SimpleNamespace(id=MESSAGE, channel=SimpleNamespace(id=2), embeds=[],
                                         attachments=[], components=[], edit=AsyncMock())
    return SimpleNamespace(
        message=message, data={"values": [choice]}, response=SimpleNamespace(defer=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()), edit_original_response=AsyncMock())


def match_payload(*puuids, match_id="NA1_7", queue=SOLO_QUEUE_ID, end=2_000_000_000_000):
    """A finished match, one player per given account."""
    return {"metadata": {"matchId": match_id}, "info": {
        "queueId": queue, "gameEndTimestamp": end, "gameDuration": 1800, "platformId": "NA1",
        "participants": [
            {"puuid": puuid, "win": index == 0, "teamId": 100 + 100 * index, "championId": 1,
             "championName": "Annie", "kills": 1, "deaths": 1, "assists": 1,
             "riotIdGameName": puuid, "riotIdTagline": "NA1"}
            for index, puuid in enumerate(puuids)
        ],
    }}


def controls_of(announcement):
    """The controls a match post is sent with; Pycord needs a running loop to build them."""
    async def build():
        """Build the shared view."""
        return announce.MatchAnnouncementView(announcement).children
    return asyncio.run(build())


class LinkedCase(MainAltCase):
    """Ann has a main and an alt, and saved post records stay in memory."""

    def setUp(self) -> None:
        """Link the alt and record saved views."""
        super().setUp()
        link_account("alt", ANN)
        self.records = {}
        for target, new in (
            ("bot_app.commands.shared.remember_embed_button_state",
             lambda message, _channel, kind, payload: self.records.__setitem__(
                 message, {"kind": kind, "payload": json.loads(json.dumps(payload))})),
            ("bot_app.commands.account_switch.load_embed_button_state", self.records.get),
            ("bot_app.commands.shared.profile_author_icon", lambda *_args: None),
            ("bot_app.ddragon.catalog", lambda: None),
        ):
            patcher = patch(target, new)
            patcher.start()
            self.addCleanup(patcher.stop)


class LookupTests(LinkedCase):
    def resolve(self, username=None, author=ANN):
        """The PUUID a command would use."""
        target = shared.resolve_username(context(author), None, username)
        return target.puuid if target else None

    def test_an_empty_or_discord_username_means_the_main(self) -> None:
        """The default follows the main when it changes."""
        self.assertEqual((self.resolve(), self.resolve(f"<@{ANN}>", author=BOB)), ("ann", "ann"))
        link_account("alt", ANN, main=True)
        self.assertEqual((self.resolve(), self.resolve(f"<@{ANN}>", author=BOB)), ("alt", "alt"))

    def test_suggestions_follow_the_user_already_entered(self) -> None:
        """The main is suggested first; picking one still sends its full Riot ID."""
        def choose(typed="", **options):
            """The shown name and sent value of each suggestion."""
            ctx = context(BOB, **options)
            ctx.value, ctx.interaction = typed, SimpleNamespace(user=ctx.author)
            return [(item.name, item.value) for item in asyncio.run(shared.account_choices(ctx))]
        both = [("Main: Ann#NA1", "Ann#NA1"), ("Alt: Alt#EUW", "Alt#EUW")]
        self.assertEqual(choose(), [])
        self.assertEqual(choose(user=ANN), both)
        self.assertEqual(choose("#euw", user=ANN), both[1:])
        self.assertEqual(choose("main", user=ANN), both[:1])


class AccountLabelFormattingTests(unittest.TestCase):
    def test_every_label_has_the_role_and_the_full_riot_id(self) -> None:
        """Labels also fit Discord's limit."""
        self.assertEqual(
            account_labels([("whams#amswh", True), ("other#NA1", False)]),
            ["Main: whams#amswh", "Alt: other#NA1"])
        self.assertEqual(account_labels([("Unknown player", True)]), ["Main: Unknown player"])
        self.assertEqual(len(account_labels([("x" * 200 + "#NA1", False)])[0]), 100)


class DropdownTests(LinkedCase):
    def run_today(self, **options):
        """Run /today with every fixture record counted."""
        ctx = context(**options)
        with patch.object(today, "recent_standings", lambda entries, *_args, **_kw: entries), \
                patch.object(today, "league_summary_text", lambda puuid, _entries: puuid):
            async def scenario():
                """Send the post, switch in its own view, then switch back after a restart."""
                await today.TodayCommands.today.callback(None, ctx, None, None, "flex")
                first = click("alt")
                view = ctx.respond.await_args.kwargs.get("view")
                if view is None:
                    return first, None
                view.children[0].refresh_state(first)
                await view.children[0].callback(first)
                store = ViewStore(Mock())
                account_switch.register_account_switch(SimpleNamespace(add_view=store.add_view))
                saved = click("ann")
                before = asyncio.all_tasks()
                store.dispatch(discord.ComponentType.string_select.value, "account:switch", saved)
                await asyncio.gather(*(asyncio.all_tasks() - before))
                return first, saved
            return ctx, *asyncio.run(scenario())

    def test_the_post_is_redrawn_with_the_same_settings(self) -> None:
        """It works from the sent view and, from its saved record, after a restart."""
        seen = []
        real = account_switch._RENDERERS["today"]

        async def spy(target, **settings):
            """Record what is drawn."""
            seen.append((target.puuid, settings))
            return await real(target, **settings)

        with patch.dict(account_switch._RENDERERS, {"today": spy}):
            ctx, first, saved = self.run_today()
        settings = {"queue": "flex"}
        self.assertEqual(seen, [("alt", settings), ("ann", settings)])
        self.assertEqual(
            [option.label for option in ctx.respond.await_args.kwargs["view"].children[0].options],
            ["Main: Ann#NA1", "Alt: Alt#EUW"],
        )
        for interaction, shown in ((first, "alt"), (saved, "ann")):
            interaction.response.defer.assert_awaited_once()
            edit = interaction.message.edit.await_args.kwargs
            self.assertEqual(edit["attachments"], [])
            [chosen] = [o.value for o in edit["view"].children[0].options if o.default]
            self.assertEqual(chosen, shown)

    def test_posts_saved_with_a_removed_option_still_switch(self) -> None:
        """Saved ``round_sessions`` is ignored; ``days`` still counts for /lp-graph, and /today is today."""
        old = {"queue": "flex", "days": 7, "round_sessions": False}
        for command, days in (("today", 1), ("lp-graph", 7)):
            module = f"bot_app.commands.{command.replace('-', '_')}"
            self.records[MESSAGE] = {"kind": "account_switch", "payload": {"command": command, "settings": old}}
            interaction = click("alt")

            async def scenario():
                """Click the dropdown on a post from before a restart."""
                store = ViewStore(Mock())
                account_switch.register_account_switch(SimpleNamespace(add_view=store.add_view))
                before = asyncio.all_tasks()
                store.dispatch(discord.ComponentType.string_select.value, "account:switch", interaction)
                await asyncio.gather(*(asyncio.all_tasks() - before))

            with self.subTest(command=command), \
                    patch(f"{module}.recent_standings", return_value=[{"t": 1, "v": 1}]) as select, \
                    patch(f"{module}.league_summary_text", return_value="LP total"), \
                    patch("bot_app.commands.lp_graph.render_lp_chart", return_value=None):
                asyncio.run(scenario())
                self.assertNotIn("round_sessions", select.call_args.kwargs)
                self.assertEqual(select.call_args.args[1], days)
                embed = interaction.message.edit.await_args.kwargs["embed"]
                self.assertIn("LP total", embed.description)
                interaction.followup.send.assert_not_awaited()

    def test_labels_follow_a_changed_main_on_the_next_redraw(self) -> None:
        """An older post is redrawn from the saved accounts, not from its old labels."""
        interaction = click("ann")
        draw = AsyncMock(return_value={"embed": discord.Embed()})
        set_main_account(ANN, "alt")
        with patch.dict(account_switch._RENDERERS, {"today": draw}):
            asyncio.run(account_switch._switch(interaction, "today", {}, "ann"))
        options = interaction.message.edit.await_args.kwargs["view"].children[0].options
        self.assertEqual([(o.label, o.value, o.default) for o in options],
                         [("Main: Alt#EUW", "alt", False), ("Alt: Ann#NA1", "ann", True)])

    def test_no_dropdown_for_a_single_account(self) -> None:
        """Nothing is added or saved for a person with only a main."""
        link_account("alt", BOB, allow_reassign=True)
        ctx, _first, _saved = self.run_today()
        self.assertNotIn("view", ctx.respond.await_args.kwargs)
        self.assertEqual(self.records, {})

    def test_an_unlinked_choice_leaves_the_post_alone(self) -> None:
        """The reader is told privately."""
        interaction = click("gone")
        asyncio.run(account_switch._switch(interaction, "today", {}, "gone"))
        interaction.edit_original_response.assert_not_awaited()
        self.assertTrue(interaction.followup.send.await_args.kwargs["ephemeral"])

    def test_a_failed_lookup_leaves_the_post_alone(self) -> None:
        """A Riot error is shown privately."""
        interaction = click("alt")
        broken = AsyncMock(side_effect=RiotAPIError("busy"))
        with patch.dict(account_switch._RENDERERS, {"profile": broken}):
            asyncio.run(account_switch._switch(interaction, "profile", {}, "alt"))
        interaction.edit_original_response.assert_not_awaited()
        interaction.followup.send.assert_awaited_once()

    def test_mastery_pages_stop_but_the_dropdown_stays(self) -> None:
        """The page buttons expire after two minutes; the old pages never come back."""
        async def scenario():
            """Send a paged post, let another run out of time, and switch the first."""
            entries = [mastery.MasteryEntry(str(i), None, 1, 1, 0) for i in range(30)]
            pages = mastery.MasteryPaginator("Ann#NA1", entries, 1)
            reply = {"embed": pages.render(), "view": pages}
            await account_switch.send_player_reply(
                context(), "mastery", Target("ann", "NA1", "Ann#NA1"), reply, {})
            pages.message = SimpleNamespace(edit=AsyncMock())
            await pages.on_timeout()
            enabled = [item for item in pages.children if not item.disabled]
            render = AsyncMock(return_value={"embed": discord.Embed()})
            with patch.dict(account_switch._RENDERERS, {"mastery": render}):
                await account_switch._switch(click("alt"), "mastery", {}, "alt", pages)
            return pages, enabled
        pages, enabled = asyncio.run(scenario())
        self.assertEqual([item.custom_id for item in enabled], ["account:switch"])
        self.assertTrue(pages.is_finished())


class ExpiryTests(LinkedCase):
    def click_after(self, seconds, control, register):
        """Click a saved dropdown on a post of this age, as Discord delivers it."""
        now = time.time()
        post, clicked = (int((at - 1_420_070_400) * 1000) << 22 for at in (now - seconds, now))
        interaction = click("alt")
        interaction.id, interaction.message.id = clicked, post
        interaction.type = discord.InteractionType.component
        interaction.data["custom_id"] = control
        interaction.response.send_message = AsyncMock()
        self.records[post] = {"kind": "account_switch",
                              "payload": {"command": "today", "settings": {}}}
        draw = AsyncMock(return_value={"embed": discord.Embed()})

        async def scenario():
            """Deliver the click to the control and to the expiry notice."""
            store = ViewStore(Mock())
            register(SimpleNamespace(add_view=store.add_view))
            before = asyncio.all_tasks()
            store.dispatch(discord.ComponentType.string_select.value, control, interaction)
            await asyncio.gather(*(asyncio.all_tasks() - before))
            await post_records.answer_expired_click(interaction)

        with patch.dict(account_switch._RENDERERS, {"today": draw}), \
                patch("bot_app.announce_views.load_embed_button_state", return_value=None):
            asyncio.run(scenario())
        return interaction

    def test_the_dropdown_stops_after_24_hours(self) -> None:
        """Both saved dropdowns answer until then, and afterwards only explain why not."""
        for control, register in (
            ("account:switch", account_switch.register_account_switch),
            ("embed:match:account", announce.register_persistent_embed_views),
        ):
            with self.subTest(control=control):
                recent = self.click_after(24 * 3600 - 60, control, register)
                recent.response.defer.assert_awaited_once()
                recent.response.send_message.assert_not_awaited()
                old = self.click_after(24 * 3600 + 1, control, register)
                old.response.defer.assert_not_awaited()
                old.edit_original_response.assert_not_awaited()
                self.assertIn("expire after 24 hours", old.response.send_message.await_args.args[0])


class MatchSwitchTests(LinkedCase):
    def setUp(self) -> None:
        """Give each account its own latest match, and both the one before."""
        super().setUp()
        self.matches = {
            "NA1_1": match_payload("ann", match_id="NA1_1"),
            "NA1_2": match_payload("alt", match_id="NA1_2"),
            "NA1_7": match_payload("ann", "alt"),
        }
        self.riot = Mock()
        self.riot.match_ids.side_effect = lambda puuid, _server, count: [
            "NA1_1" if puuid == "ann" else "NA1_2", "NA1_7"][:count]
        self.riot.match.side_effect = lambda match_id, _server: self.matches[match_id]
        for module in (match_module, shared):
            patcher = patch.object(module, "get_client", return_value=self.riot)
            patcher.start()
            self.addCleanup(patcher.stop)

    def announcement(self, *args):
        """Format one account's recent game."""
        with patch("bot_app.announce_formatting.streak_marker", return_value=""):
            return asyncio.run(match_module.recent_match_announcement(*args))

    def test_match_names_the_accounts_and_an_automatic_post_does_not(self) -> None:
        """The only difference is one field, which survives a restart."""
        shown = self.announcement("ann", 0)
        self.assertEqual(shown.account_switch, AccountSwitch(
            "ann", 0, (("ann", "Ann#NA1", True), ("alt", "Alt#EUW", False))))
        self.assertEqual(
            match_announcement_from_payload(json.loads(json.dumps(
                match_announcement_payload(shown)))).account_switch, shown.account_switch)
        controls = [item.custom_id for item in controls_of(shown)]
        self.assertIn("embed:match:account", controls)
        automatic = MatchAnnouncement(shown.text, shown.outcome, shown.match, shown.highlight_puuids)
        self.assertNotIn("account_switch", match_announcement_payload(automatic))
        self.assertEqual(
            [item.custom_id for item in controls_of(automatic)],
            [item for item in controls if item != "embed:match:account"])

    def test_switching_shows_the_same_recent_game_of_the_other_account(self) -> None:
        """The display stays, the chart is drawn again, and the new state is saved."""
        shown = self.announcement("ann", 0)
        display = SimpleNamespace(custom_id="embed:match:display", options=[
            SimpleNamespace(value="players", default=False),
            SimpleNamespace(value="inventory", default=True)])
        interaction = click("alt")
        interaction.message.components = [SimpleNamespace(children=[display])]
        interaction.message.attachments = [SimpleNamespace(filename="gold.png", url="old")]
        select = next(item for item in controls_of(shown)
                      if item.custom_id == "embed:match:account")
        chart = AsyncMock(return_value=None)
        with patch("bot_app.announce_views._build_match_chart", chart), \
                patch("bot_app.announce_views._fetch_match_timeline", AsyncMock(return_value=None)), \
                patch("bot_app.announce_formatting.streak_marker", return_value=""), \
                patch("bot_app.announce.remember_embed_button_state") as remember:
            asyncio.run(select.apply(interaction, "alt"))
        chart.assert_awaited_once()
        self.assertEqual(chart.await_args.args[0]["metadata"]["matchId"], "NA1_2")
        view = interaction.edit_original_response.await_args.kwargs["view"]
        self.assertIsInstance(view, announce._MatchInventoryView)
        saved = remember.call_args.args[3]
        self.assertEqual(saved["account_switch"]["puuid"], "alt")
        self.assertEqual(saved["match"]["metadata"]["matchId"], "NA1_2")

    def test_changing_the_chart_updates_the_account_labels(self) -> None:
        """A /match post follows a changed main from its own view and after a restart."""
        shown = self.announcement("ann", 0)

        async def redraw(restarted):
            """Pick another chart and return the account labels then shown."""
            store = ViewStore(Mock())
            if restarted:
                announce.register_persistent_embed_views(SimpleNamespace(add_view=store.add_view))
            else:
                store.add_view(announce.MatchAnnouncementView(shown), MESSAGE)
            interaction = click("goldEarned")
            before = asyncio.all_tasks()
            store.dispatch(discord.ComponentType.string_select.value, "embed:chart:select", interaction)
            await asyncio.gather(*(asyncio.all_tasks() - before))
            view = interaction.edit_original_response.await_args.kwargs["view"]
            [select] = [i for i in view.children if i.custom_id == "embed:match:account"]
            return [(o.label, o.default) for o in select.options]

        saved = {"kind": "match", "payload": match_announcement_payload(shown)}
        with patch("bot_app.announce_views._build_match_chart", AsyncMock(return_value=None)), \
                patch("bot_app.announce_views.load_embed_button_state", return_value=saved):
            for main, labels in (("ann", [("Main: Ann#NA1", True), ("Alt: Alt#EUW", False)]),
                                 ("alt", [("Main: Alt#EUW", False), ("Alt: Ann#NA1", True)])):
                set_main_account(ANN, main)
                for restarted in (False, True):
                    with self.subTest(main=main, restarted=restarted):
                        self.assertEqual(asyncio.run(redraw(restarted)), labels)

    def test_both_accounts_in_one_match_are_shown_and_switchable(self) -> None:
        """The post lists both players whichever account it was opened for."""
        for puuid in ("ann", "alt"):
            shown = self.announcement(puuid, 1)
            self.assertEqual(shown.highlight_puuids, {"ann", "alt"})
            self.assertIn("Ann", shown.text)
            self.assertIn("Alt", shown.text)
            self.assertEqual(shown.account_switch.puuid, puuid)

    def test_an_account_without_games_is_answered_privately(self) -> None:
        """The post stays as it was."""
        select = controls_of(self.announcement("ann", 0))[-1]
        self.riot.match_ids.side_effect = lambda *_args, **_kw: []
        interaction = click("alt")
        asyncio.run(select.apply(interaction, "alt"))
        interaction.edit_original_response.assert_not_awaited()
        self.assertTrue(interaction.followup.send.await_args.kwargs["ephemeral"])


class SharedGameTests(LinkedCase):
    """Two accounts of one person are two players, together or apart."""

    def setUp(self) -> None:
        """Start with no known lobbies."""
        super().setUp()
        _LOBBIES.clear()
        self.addCleanup(_LOBBIES.clear)
        self.riot = Mock()

    def poll(self, collect):
        """Run one poll against the fake Riot client."""
        with patch_all("get_client", ("tracker_league", "tracker_tft"), return_value=self.riot), \
                patch_all("load_live_game_messages", ("tracker_league", "tracker"), return_value={}), \
                patch("bot_app.tracker_league.load_live_game_snapshots", return_value={}), \
                patch("bot_app.announce_formatting.streak_marker", return_value=""), \
                patch_all("fetch_ranks", ("tracker_ranks", "tracker_league"), side_effect=(
                    lambda puuid, *_args: {SOLO_QUEUE_ID: RankSnapshot(
                        "GOLD", "IV", 32 if puuid == "ann" else 5)})):
            return collect()

    def test_one_match_gives_one_post_and_lp_for_each_account(self) -> None:
        """The same match found through both accounts is announced once."""
        self.riot.match_ids.return_value = ["NA1_7"]
        self.riot.match.return_value = match_payload("ann", "alt")
        [post] = self.poll(collect_new_matches)
        self.assertEqual(post.highlight_puuids, {"ann", "alt"})
        self.assertIsNone(post.account_switch)
        state = load_tracker_state()
        for account in load_accounts().values():
            entries = state[account.discord_id].history[SOLO_QUEUE_ID]
            self.assertEqual(len(entries), 2)
            self.assertEqual(entries[-1]["d"], 22 if account.puuid == "ann" else -15)
        self.assertEqual(self.poll(collect_new_matches), [])

    def test_two_live_games_at_once_are_two_posts(self) -> None:
        """Each account keeps its own current game, and neither is posted twice."""
        games = {"ann": 11, "alt": 12}
        self.riot.active_game.side_effect = lambda puuid, _server: {
            "gameId": games[puuid], "platformId": "NA1", "gameQueueConfigId": SOLO_QUEUE_ID,
            "participants": [{"puuid": puuid, "championId": 1, "teamId": 100}]}
        self.riot.match.return_value = None
        with patch_all("format_live_game", ("tracker_league", "tracker_tft"),
                       side_effect=lambda game, players: (game["gameId"], len(players))):
            self.assertEqual(sorted(self.poll(collect_new_live_games)), [(11, 1), (12, 1)])
            self.assertEqual(self.poll(collect_new_live_games), [])
        self.assertEqual(len(set(load_live_game_state().values())), 2)

    def test_linking_during_a_game_does_not_announce_it_again(self) -> None:
        """The running game stays known under the account's key."""
        link_account("alt", BOB, allow_reassign=True)
        self.riot.active_game.side_effect = lambda puuid, _server: {
            "gameId": 11, "participants": [{"puuid": puuid}]} if puuid == "alt" else None
        self.riot.match.return_value = None
        with patch_all("format_live_game", ("tracker_league", "tracker_tft"), return_value="post"):
            self.assertEqual(self.poll(collect_new_live_games), ["post"])
            link_account("alt", ANN, allow_reassign=True)
            self.assertEqual(self.poll(collect_new_live_games), [])


class AccountCommandCase(LinkedCase):
    """Runs one /account subcommand against the private state."""

    def call(self, name, *args, author=ANN):
        """Run one /account subcommand and return its private reply."""
        ctx = context(author)
        command = next(c for c in account_module.AccountCommands.account.subcommands if c.name == name)
        with patch.object(account_module, "get_settings",
                          return_value=SimpleNamespace(max_tracked_accounts=50)), \
                patch("bot_app.account_types.track_tft_account",
                      side_effect=lambda key, *_args, **_kw: Account(key, "t", "NA1", "T#NA1")):
            asyncio.run(command.callback(account_module.AccountCommands(), ctx, *args))
        self.assertTrue(ctx.respond.await_args.kwargs["ephemeral"])
        ctx.defer.assert_awaited_once()
        return ctx.respond.await_args.kwargs["embed"].description


class AccountCommandTests(AccountCommandCase):
    def test_add_set_main_and_remove(self) -> None:
        """Every reply ends with the resulting list."""
        self.assertIn("⭐ Main — **New#NA1**", self.call("add", "New#NA1", SimpleNamespace(id=int(BOB))))
        self.assertIn("⭐ Main — **Alt#EUW**", self.call("set-main", "Alt#EUW"))
        text = self.call("remove", "Alt#EUW")
        self.assertIn("matches and LP history are kept", text)
        self.assertIn("⭐ Main — **Ann#NA1**", text)
        self.assertIn("1/3", self.call("list", SimpleNamespace(id=int(ANN))))
        self.assertIn("*(unlinked)* — **Loose#NA1**", self.call("add", "loose#NA1") and self.call("list"))

    def test_list_without_a_user_shows_everyone_in_pages(self) -> None:
        """Tracked accounts, teammates, and partymates, each account once."""
        mates = {f"m{i}": Account("", f"m{i}", "NA1", f"Mate{i:02}#NA1") for i in range(14)}
        party = {key: Account("", key, "NA1", "Party#NA1") for key in ("ann", "m1", "p")}
        ctx = context(BOB)
        listing = next(c for c in account_module.AccountCommands.account.subcommands if c.name == "list")

        async def run():
            """Send the list, then open its last page."""
            await listing.callback(account_module.AccountCommands(), ctx)
            sent = ctx.respond.await_args.kwargs
            first, view = sent["embed"], sent["view"]
            view.page = view.max_page
            return sent, first, view.render()

        with patch.object(account_module, "load_teammates", return_value=mates), \
                patch.object(account_module, "load_partymates", return_value=party):
            sent, first, last = asyncio.run(run())
        self.assertTrue(sent["ephemeral"])
        self.assertFalse(sent["allowed_mentions"].users)
        self.assertIn(f"<@{ANN}> — **Alt#EUW** (EUW1) · alt", first.description)
        self.assertIn("__Teammates (14)__", first.description)
        self.assertEqual(first.footer.text, "Page 1/2")
        self.assertIn("__Partymates (1) — inferred__\n👥 **Party#NA1**", last.description)

    def test_another_persons_account_is_refused(self) -> None:
        """/account never moves an account between people."""
        self.assertIn("already tracked by", self.call("add", "alt#NA1", SimpleNamespace(id=int(BOB))))
        self.assertIn("is not one of your accounts", self.call("remove", "Alt#EUW", author=BOB))
        self.assertEqual(len(load_accounts()), 2)


class RemoveUnlinkedTests(AccountCommandCase):
    """``/account remove`` also reaches tracked accounts that belong to nobody."""

    def setUp(self) -> None:
        """Track two unowned accounts beside Ann's linked ones."""
        super().setUp()
        for name in ("loose", "spare one"):
            track_account(None, name, "NA1", "NA1")
        self.key = next(a.discord_id for a in load_accounts().values() if a.puuid == "loose")

    def tracked(self) -> set:
        """The PUUIDs still tracked."""
        return {account.puuid for account in load_accounts().values()}

    def test_removes_only_that_account_and_keeps_its_history(self) -> None:
        """Its LP comes back when it is tracked again, and its TFT account is untouched."""
        state = load_tracker_state()
        state[self.key] = history(33)
        save_tracker_state(state)
        save_tft_accounts({self.key: Account(self.key, "t", "NA1", "Loose#TFT")})
        text = self.call("remove", "Loose#NA1")
        self.assertEqual(text, "Removed **Loose#NA1**. Its matches and LP history are kept.")
        self.assertEqual(self.tracked(), {"ann", "alt", "spare one"})
        self.assertIn(self.key, load_tft_accounts())
        self.assertNotIn(self.key, load_tracker_state())
        track_account(None, "loose", "NA1", "NA1")
        self.assertEqual(saved_lp("loose"), history(33).history[SOLO_QUEUE_ID])

    def test_removing_twice_or_an_unknown_name_changes_nothing(self) -> None:
        """The second try says the account is not there."""
        self.assertIn("Removed", self.call("remove", " loose "))
        before = self.tracked()
        for name in ("Loose#NA1", "Nobody#NA1", ""):
            self.assertIn("is not one of your accounts or an unlinked account",
                          self.call("remove", name))
        self.assertEqual(self.tracked(), before)

    def test_a_shared_name_needs_its_tag(self) -> None:
        """The caller's own account comes first, and a tie between others is never guessed."""
        def rename(puuid, riot_id):
            """Give one saved account another Riot ID."""
            update_accounts(lambda accounts: accounts.update({
                key: replace(item, riot_id=riot_id)
                for key, item in accounts.items() if item.puuid == puuid}))
        rename("spare one", "Loose#EUW")
        self.assertIn("Include the tag", self.call("remove", "loose"))
        self.assertEqual(len(self.tracked()), 4)
        rename("alt", "Loose#KR")
        self.assertIn("Removed **Loose#KR**", self.call("remove", "loose"))
        rename("ann", "Loose#ANN")
        self.assertIn("Removed **Loose#EUW**", self.call("remove", "loose#euw"))
        self.assertEqual(self.tracked(), {"ann", "loose"})

    def test_a_named_user_means_only_their_accounts(self) -> None:
        """Someone else's account is not reached without naming them, nor an unowned one with them."""
        bob = SimpleNamespace(id=int(BOB))
        self.assertIn("is not linked to", self.call("remove", "Loose#NA1", bob))
        self.assertIn("is not one of your accounts", self.call("remove", "Alt#EUW", author=BOB))
        self.assertIn("is not linked to", self.call("set-main", "Loose#NA1"))
        self.assertEqual(len(self.tracked()), 4)

    def test_suggestions_add_unlinked_accounts_to_remove_only(self) -> None:
        """They follow the caller's own, up to Discord's limit of 25."""
        bot = Mock(is_owner=AsyncMock(return_value=True))

        def choose(command, typed="", **options):
            """What one command's account option suggests to Ann."""
            [option] = [o for c in account_module.AccountCommands.account.subcommands
                        if c.name == command for o in c.options if o.autocomplete]
            ctx = SimpleNamespace(bot=bot, options=options, value=typed,
                                  interaction=SimpleNamespace(user=context().author))
            return [(item.name, item.value) for item in asyncio.run(option.autocomplete(ctx))]
        own = [("Main: Ann#NA1", "Ann#NA1"), ("Alt: Alt#EUW", "Alt#EUW")]
        loose = [("Unlinked: Loose#NA1", "Loose#NA1"), ("Unlinked: Spare One#NA1", "Spare One#NA1")]
        self.assertEqual(choose("remove"), own + loose)
        self.assertEqual(choose("remove", "spare"), loose[1:])
        self.assertEqual(choose("remove", user=ANN), own)
        self.assertEqual(choose("set-main"), own)
        update_accounts(lambda accounts: accounts.update({
            f"{i:018d}": Account(f"{i:018d}", f"p{i}", "NA1", f"P{i}#NA1") for i in range(50, 80)}))
        self.assertEqual(len(choose("remove")), 25)


class RegistrationTests(unittest.IsolatedAsyncioTestCase):
    """What Discord is told; the bot object needs a running loop."""

    async def test_it_is_owner_only_and_listed_for_the_owner(self) -> None:
        """The group and each subcommand carry the check, and public help skips it."""
        bot = discord.Bot()
        register_all(bot)
        registered = SimpleNamespace(application_commands=list(bot.pending_application_commands))
        listed = [c.qualified_name for c in owner_only_commands(registered)]
        parts = account_module.AccountCommands.account.subcommands
        self.assertEqual([c.name for c in parts], ["add", "remove", "set-main", "list"])
        for command in parts:
            self.assertTrue(is_owner_only(command))
            self.assertIn(f"account {command.name}", listed)

    async def test_anyone_else_is_refused_before_anything_happens(self) -> None:
        """Every part stops at the owner check, answers privately, and suggests nothing."""
        bot = Mock(is_owner=AsyncMock(return_value=False))
        for command in account_module.AccountCommands.account.subcommands:
            with self.subTest(command=command.name):
                ctx = Mock(bot=bot, author=SimpleNamespace(id=int(BOB)), command=command,
                           defer=AsyncMock(), respond=AsyncMock())
                with self.assertRaises(NotOwner) as refused:
                    for check in command.checks:
                        await check(ctx)
                self.assertTrue(await main.handle_application_command_error(ctx, refused.exception))
                ctx.defer.assert_not_awaited()
                self.assertTrue(ctx.respond.await_args.kwargs["ephemeral"])
                for option in command.options:
                    if option.autocomplete:
                        suggest = Mock(bot=bot, options={"user": ANN}, value="")
                        with patch.object(account_module, "account_choices", AsyncMock()) as choices:
                            self.assertEqual(await option.autocomplete(suggest), [])
                        choices.assert_not_awaited()


class LabelTests(LinkedCase):
    def test_leaderboard_gives_an_alt_its_own_row_and_names_the_main(self) -> None:
        """Nothing is added together."""
        text = _leaderboard_embed(
            leaderboard_rows(load_accounts(), load_tracker_state(), SOLO_QUEUE_ID), 0, 1).description
        self.assertIn("**1. Alt#EUW** (alt of Ann#NA1) — ", text)
        self.assertIn("**2. Ann#NA1** — ", text)


if __name__ == "__main__":
    unittest.main()

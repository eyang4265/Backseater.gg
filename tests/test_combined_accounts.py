"""One person's accounts added together, and the dropdown entry that shows them."""

import asyncio
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import discord
from discord.ui.view import ViewStore

from bot_app.commands import account_switch, mastery, shared
from bot_app.commands.player import match_history
from bot_app.riot import RiotAPIError
from bot_app.store import load_accounts
from bot_app.account_registry import link_account
from tests.test_account_switch import LinkedCase, click, context, match_payload
from tests.test_main_alts import ANN, BOB

ALL = "all:ann"


def champion_entry(key, points, level=1):
    """One champion's mastery as Riot returns it."""
    return {"championId": key, "championPoints": points, "championLevel": level,
            "lastPlayTime": int(time.time() * 1000) - 86_400_000 * key}


def shown_entry(reply):
    """The label selected in a reply's dropdown."""
    [select] = [item for item in reply["view"].children if isinstance(item, discord.ui.Select)]
    return next(option.label for option in select.options if option.default)


def labels(reply):
    """Every dropdown entry."""
    [select] = [item for item in reply["view"].children if isinstance(item, discord.ui.Select)]
    return [option.label for option in select.options]


def edited(interaction):
    """What a click changed the post to: with a new file, or with its old one removed."""
    for edit in (interaction.edit_original_response, interaction.message.edit):
        if edit.await_args:
            assert edit.await_args.kwargs["attachments"] == []
            return edit.await_args.kwargs
    raise AssertionError("The post was not edited")


def restarted_click(choice):
    """Click a post through its saved record only, and return its interaction."""
    async def scenario():
        """Dispatch as Discord does after a restart."""
        store = ViewStore(Mock())
        account_switch.register_account_switch(SimpleNamespace(add_view=store.add_view))
        interaction = click(choice)
        before = asyncio.all_tasks()
        store.dispatch(discord.ComponentType.string_select.value, "account:switch", interaction)
        await asyncio.gather(*(asyncio.all_tasks() - before))
        return interaction
    return asyncio.run(scenario())


class CombinedMasteryTests(LinkedCase):
    def setUp(self) -> None:
        """Twelve champions on the main; the alt's best is outside the main's first page."""
        super().setUp()
        self.lists = {
            "ann": [champion_entry(key, 1000 - key, 5) for key in range(1, 13)],
            "alt": [champion_entry(12, 5000, 9), champion_entry(20, 7)],
        }
        self.broken = set()
        self.servers = {}
        self.riot = Mock()
        self.riot.champion_masteries.side_effect = self.fetch
        self.riot.champion_mastery.side_effect = lambda puuid, server, key: next(
            (item for item in self.fetch(puuid, server) if item["championId"] == key), None)
        patcher = patch.object(mastery, "get_client", return_value=self.riot)
        patcher.start()
        self.addCleanup(patcher.stop)

    def fetch(self, puuid, server):
        """Answer for one account, or fail like Riot."""
        self.servers[puuid] = server
        if puuid in self.broken:
            raise RiotAPIError("busy")
        return self.lists[puuid]

    def run_mastery(self, author=ANN, username=None, champion=None):
        """Run the command and return what it sent."""
        ctx = context(author)
        with patch.object(shared, "get_client", return_value=self.client):
            asyncio.run(mastery.MasteryCommands.mastery.callback(
                None, ctx, None, username, champion))
        ctx.defer.assert_awaited_once()
        return ctx.respond.await_args.kwargs

    def test_points_are_added_over_the_full_lists_and_ranked_again(self) -> None:
        """A champion outside the main's top ten can lead the total."""
        reply = self.run_mastery()
        self.assertEqual(labels(reply), ["All Accounts", "Main: Ann#NA1", "Alt: Alt#EUW"])
        self.assertEqual(shown_entry(reply), "All Accounts")
        entries = reply["view"].entries
        self.assertEqual([(e.name, e.points) for e in entries[:2]],
                         [("Champion 12", 988 + 5000), ("Champion 1", 999)])
        self.assertEqual(len(entries), 13)
        self.assertEqual(entries[0].level, 9)
        embed = reply["embed"]
        self.assertEqual(embed.author.name, "Champion Mastery: Ann#NA1 (All Accounts)")
        total = sum(item["championPoints"] for rows in self.lists.values() for item in rows)
        self.assertEqual(embed.fields[-1].value,
                         f"Champions: 13 · Mastery Points: {total:,} · Accounts Added: 2")
        self.assertTrue(all(len(field.value) <= 1024 for field in embed.fields))
        stored = {item.puuid: item.server for item in load_accounts().values()}
        self.assertEqual(self.servers, stored)

    def test_naming_one_account_opens_on_it(self) -> None:
        """The combined entry is still offered; a mention means the whole person."""
        for options, shown in (
            ({"username": "Ann#NA1"}, "Main: Ann#NA1"), ({"username": "Alt#EUW"}, "Alt: Alt#EUW"),
            ({"username": f"<@{ANN}>", "author": BOB}, "All Accounts"),
        ):
            with self.subTest(options=options):
                reply = self.run_mastery(**options)
                self.assertEqual(shown_entry(reply), shown)
                self.assertEqual(labels(reply)[0], "All Accounts")

    def test_one_account_looks_as_before(self) -> None:
        """No entry, no dropdown, and the level total stays."""
        link_account("alt", BOB, allow_reassign=True)
        reply = self.run_mastery()
        self.assertFalse([i for i in reply["view"].children if isinstance(i, discord.ui.Select)])
        self.assertEqual(reply["embed"].author.name, "Champion Mastery: Ann#NA1")
        self.assertEqual(reply["embed"].fields[-1].value,
                         "Champions: 12 · Mastery Levels: 60 · Mastery Points: 11,922")
        self.assertEqual(self.records, {})

    def test_a_missing_account_is_named_instead_of_a_partial_total(self) -> None:
        """The dropdown still offers the accounts that work."""
        self.broken = {"alt"}
        for champion in (None, "Annie"):
            with self.subTest(champion=champion), self.catalog():
                reply = self.run_mastery(champion=champion)
                self.assertEqual(
                    reply["embed"].description,
                    "Could not fetch champion mastery for Alt#EUW, so there is no combined total.")
                self.assertEqual(reply["embed"].fields, [])
                self.assertEqual(shown_entry(reply), "All Accounts")

    def catalog(self):
        """A catalog that knows one champion."""
        annie = SimpleNamespace(key=12, name="Annie", internal_id="Annie")
        return patch("bot_app.ddragon.catalog", lambda: SimpleNamespace(
            by_key=lambda key: annie if key == 12 else None,
            by_query=lambda name: annie if name == "Annie" else None))

    def test_one_champion_shows_the_total_and_each_account(self) -> None:
        """Levels stay with their own account."""
        with self.catalog():
            text = self.run_mastery(champion="Annie")["embed"].description
            self.lists["ann"].pop()
            without = self.run_mastery(champion="Annie")["embed"].description
        self.assertIn("Champion Points: 5,988\n", text)
        self.assertIn("**Ann#NA1**: Level 5 · 988 points\n**Alt#EUW**: Level 9 · 5,000 points", text)
        self.assertIn("**Ann#NA1**: never played\n", without)

    def test_the_entries_work_after_a_restart(self) -> None:
        """Alt alone, then all again, each acknowledged first."""
        self.run_mastery()
        for choice, shown in (("alt", "Alt: Alt#EUW"), (ALL, "All Accounts")):
            interaction = restarted_click(choice)
            interaction.response.defer.assert_awaited_once()
            self.assertEqual(shown_entry(edited(interaction)), shown)

    def test_every_champion_is_one_line_in_each_column(self) -> None:
        """Names and points have their own columns, without chests or tokens."""
        self.lists["alt"].append(champion_entry(20, 12_345_678))
        for reply in (self.run_mastery(), self.run_mastery(username="Ann#NA1")):
            fields = reply["embed"].fields
            self.assertEqual([f.name for f in fields[:3]], ["Champion", "Points", "Last Played"])
            self.assertEqual([len(f.value.split("\n")) for f in fields[:3]], [10, 10, 10])
            text = str(reply["embed"].to_dict())
            self.assertNotIn("Chest", text)
            self.assertNotIn("Token", text)

    def test_the_table_keeps_its_own_width_in_every_direction(self) -> None:
        """No image caps the columns, and an older post's image is removed."""
        async def scenario():
            """Send the post, switch in every direction, then turn the page."""
            ctx = context()
            with patch.object(shared, "get_client", return_value=self.client):
                await mastery.MasteryCommands.mastery.callback(
                    None, ctx, None, None, None)
            replies = [ctx.respond.await_args.kwargs]
            for choice in ("ann", "alt", ALL, "alt", "ann", ALL):
                interaction = click(choice)
                view = replies[-1]["view"]
                select = next(i for i in view.children if isinstance(i, discord.ui.Select))
                select.refresh_state(interaction)
                await select.callback(interaction)
                interaction.response.defer.assert_awaited_once()
                interaction.edit_original_response.assert_not_awaited()
                replies.append(edited(interaction))
            page = click("")
            page.response.edit_message = AsyncMock()
            view = replies[-1]["view"]
            await view._go_to(1, page)
            return replies, page.response.edit_message.await_args.kwargs

        replies, second = asyncio.run(scenario())
        self.assertEqual([shown_entry(reply) for reply in replies], [
            "All Accounts", "Main: Ann#NA1", "Alt: Alt#EUW", "All Accounts", "Alt: Alt#EUW",
            "Main: Ann#NA1", "All Accounts"])
        for reply in (*replies, second):
            self.assertNotIn("image", reply["embed"].to_dict())
            self.assertFalse({"file", "files"} & set(reply))
        self.assertEqual(second["embed"].footer.text, "Page 2/2")
        self.assertEqual(shown_entry(second), "All Accounts")

    def test_a_status_without_columns_has_no_image(self) -> None:
        """Switching from it to the table clears the files of older posts."""
        self.broken = {"alt"}
        self.assertNotIn("image", self.run_mastery()["embed"].to_dict())
        interaction = restarted_click("ann")
        interaction.edit_original_response.assert_not_awaited()
        self.assertEqual(edited(interaction)["attachments"], [])

    def test_all_accounts_after_the_alt_was_unlinked_shows_the_one_left(self) -> None:
        """Nothing is left to add."""
        self.run_mastery()
        link_account("alt", BOB, allow_reassign=True)
        edit = edited(restarted_click(ALL))
        self.assertEqual(edit["embed"].author.name, "Champion Mastery: Ann#NA1")

    def test_other_commands_have_no_combined_entry(self) -> None:
        """Only commands that registered a combined renderer offer it."""
        async def build():
            """Build another command's dropdown."""
            return account_switch.AccountSelect("profile", {}, account_switch.switch_choices("ann"), "ann")
        self.assertEqual([o.label for o in asyncio.run(build()).options],
                         ["Main: Ann#NA1", "Alt: Alt#EUW"])


class CombinedHistoryTests(LinkedCase):
    def setUp(self) -> None:
        """Twelve main games and four alt ones, with the alt's between them; one is shared."""
        super().setUp()
        self.ids = {"ann": [f"NA1_{n}" for n in range(24, 0, -2)],
                    "alt": ["NA1_24", "NA1_23", "NA1_21", "NA1_1"]}
        self.players = {}
        for puuid, ids in self.ids.items():
            for match_id in ids:
                self.players.setdefault(match_id, []).append(puuid)
        self.broken = set()
        self.lp = {"ann": {"NA1_24": 20}, "alt": {"NA1_24": -17, "NA1_23": 0}}
        self.remakes = set()
        self.riot = Mock()
        self.riot.match_ids.side_effect = self.listing
        self.riot.match.side_effect = self.match
        for name, value in (("get_client", lambda: self.riot),
                            ("ranked_match_lp_changes", lambda puuid, _ids: self.lp[puuid])):
            patcher = patch.object(match_history, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        saved = patch("bot_app.match_history.saved_match_ids", return_value=[])
        saved.start()
        self.addCleanup(saved.stop)

    def listing(self, puuid, _server, count, start=0, **_window):
        """One account's match IDs, or a Riot failure."""
        if puuid in self.broken:
            raise RiotAPIError("busy")
        return self.ids[puuid][start:start + count]

    def match(self, match_id, _server):
        """Ann wins every game and Alt loses every game; IDs count up over time."""
        number = int(match_id.partition("_")[2])
        payload = match_payload(*self.players[match_id], match_id=match_id,
                                end=1_700_000_000_000 + number * 60_000)
        for player in payload["info"]["participants"]:
            player.update(win=player["puuid"] == "ann", kills=number,
                          teamPosition="TOP" if number % 3 else "JUNGLE",
                          gameEndedInEarlySurrender=match_id in self.remakes)
        payload["info"]["mapId"] = 11
        return payload

    def run_history(self, author=ANN, username=None, role=None,
                    game_mode=None):
        """Run the command and return what it sent."""
        ctx = context(author)
        with patch.object(shared, "get_client", return_value=self.client):
            asyncio.run(match_history.MatchHistoryCommands.match_history.callback(
                None, ctx, None, username, game_mode, None, role))
        ctx.defer.assert_awaited_once()
        return ctx.respond.await_args.kwargs

    def rows(self, reply):
        """Each game's number and account marker, in the order shown."""
        found = []
        for row in reply["embed"].description.split("\n\n"):
            first, second = row.split("\n")
            found.append((int(second.split(" · ")[1].split("/")[0]), first.split(" · ")[-1]))
        return found

    def test_the_newest_games_across_accounts_with_one_record(self) -> None:
        """The shared game is listed for each account with that account's own LP."""
        reply = self.run_history()
        self.assertEqual(shown_entry(reply), "All Accounts")
        self.assertEqual(self.rows(reply), [
            (24, "Ann"), (24, "Alt"), (23, "Alt"), (22, "Ann"), (21, "Alt"),
            (20, "Ann"), (18, "Ann"), (16, "Ann"), (14, "Ann"), (12, "Ann")])
        embed = reply["embed"]
        self.assertEqual(embed.title, "Match History (7W 3L)")
        self.assertNotIn("image", embed.to_dict())
        self.assertEqual(embed.author.name, "Ann#NA1 (All Accounts)")
        first, second, third = embed.description.split("\n\n")[:3]
        self.assertIn("Victory · +20 LP · Ann", first)
        self.assertIn("Defeat · -17 LP · Alt", second)
        self.assertIn("Defeat · -0 LP · Alt", third)

    def test_an_uncounted_remake_is_left_out_of_the_combined_record(self) -> None:
        """Each account's own recorded LP decides."""
        self.remakes = {"NA1_24", "NA1_22"}
        self.assertIn("(6W 3L)", self.run_history()["embed"].title)

    def test_filters_apply_before_the_accounts_are_merged(self) -> None:
        """A role search still finds the newest matching games of both."""
        reply = self.run_history(role="Jungle", game_mode="Ranked Solo")
        self.assertEqual(self.rows(reply), [
            (24, "Ann"), (24, "Alt"), (21, "Alt"), (18, "Ann"), (12, "Ann"), (6, "Ann")])
        self.assertEqual(reply["embed"].footer.text, "Jungle · Ranked Solo")

    def test_one_account_has_no_marker(self) -> None:
        """Named accounts, and people with only one, look as before."""
        def check(reply):
            """Only Ann's games, without a marker."""
            self.assertEqual([number for number, _ in self.rows(reply)], list(range(24, 4, -2)))
            self.assertIn("Victory · +20 LP\n", reply["embed"].description)
            self.assertEqual(reply["embed"].author.name, "Ann#NA1")
        reply = self.run_history(username="Ann#NA1")
        check(reply)
        self.assertEqual(shown_entry(reply), "Main: Ann#NA1")
        self.assertEqual(shown_entry(self.run_history(username="Alt#EUW")), "Alt: Alt#EUW")
        link_account("alt", BOB, allow_reassign=True)
        reply = self.run_history()
        check(reply)
        self.assertNotIn("view", reply)

    def test_a_missing_account_is_named_instead_of_a_partial_list(self) -> None:
        """The same rule as /mastery."""
        self.broken = {"alt"}
        reply = self.run_history()
        self.assertEqual(reply["embed"].description,
                         "Could not fetch match history for Alt#EUW, so there is no combined list.")
        self.assertEqual(shown_entry(reply), "All Accounts")

    def test_one_unreadable_game_marks_the_list_partial(self) -> None:
        """As for one account."""
        def load(match_id, server):
            """Fail for one game."""
            if match_id == "NA1_23":
                raise RiotAPIError("gone")
            return self.match(match_id, server)
        self.riot.match.side_effect = load
        self.assertEqual(self.run_history()["embed"].footer.text, "Partial history")

    def test_the_entries_and_filters_work_after_a_restart(self) -> None:
        """Alt alone, then all again."""
        self.run_history(role="Jungle")
        for choice, shown, count in (("alt", "Alt: Alt#EUW", 2), (ALL, "All Accounts", 6)):
            interaction = restarted_click(choice)
            interaction.response.defer.assert_awaited_once()
            edit = edited(interaction)
            self.assertEqual((shown_entry(edit), len(self.rows(edit))), (shown, count))
            self.assertEqual(edit["embed"].footer.text, "Jungle")

    def test_accounts_that_share_a_name_are_marked_with_their_tags(self) -> None:
        """A name alone would not tell them apart."""
        def markers(*riot_ids):
            """The marker of each account."""
            return match_history._account_markers([shared.Target("p", "NA1", i) for i in riot_ids])
        self.assertEqual(markers("Ann#NA1", "ann#EUW", "Bo#1"), ["Ann#NA1", "ann#EUW", "Bo"])


if __name__ == "__main__":
    unittest.main()

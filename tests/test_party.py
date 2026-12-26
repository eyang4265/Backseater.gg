"""Exact group membership, queue separation, and Discord-safe party output."""

import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch
from types import SimpleNamespace

import discord

from bot_app.match_cache import MatchCache
from bot_app.party_records import aggregate_parties
from bot_app.command_views import register_persistent_command_views
from bot_app import commands as registry
from bot_app.commands import winrate
from bot_app.commands.shared import Target
from bot_app.commands.winrate_groups import GROUP_SIZES, VIEW_KIND, WinrateGroupsView, group_embed, group_records
from bot_app.match_cache import POST_KINDS_WITHOUT_MATCH_DATA
from bot_app.post_records import EXPIRED_TEXT, answer_expired_click


def match(match_id, roster, *, win=True, queue=440, remake=False):
    members = list(roster) + [f"random{i}" for i in range(5-len(roster))]
    return {"metadata": {"matchId": match_id}, "info": {
        "queueId": queue, "gameEndTimestamp": 100000, "gameDuration": 1800,
        "participants": [{"puuid": p, "teamId": 100, "win": win,
                          "teamPosition": "TOP", "championName": "Garen",
                          "gameEndedInEarlySurrender": remake} for p in members]
        + [{"puuid": "enemy", "teamId": 200, "win": not win}],
    }}


class PartyTests(unittest.TestCase):
    def test_exact_groups_do_not_count_subsets_or_duplicate_matches(self):
        matches = [match("1", "abc"), match("2", "abc", win=False),
                   match("3", "abcde"), match("3", "abcde"), match("4", "abd")]
        rows = aggregate_parties(matches, "a", "abcde")
        records = {r.roster: (r.games, r.wins) for r in rows}
        self.assertEqual(records, {tuple("abc"): (2, 1), tuple("abcde"): (1, 1), tuple("abd"): (1, 1)})

    def test_queue_ids_are_exact(self):
        matches = [match("1", "abc"), match("2", "abc", queue=710)]
        self.assertEqual(len(aggregate_parties(matches, "a", "abcde")), 2)
        [row] = aggregate_parties(matches, "a", "abcde", queues=frozenset({420, 440}))
        self.assertEqual(row.queue_id, 440)

    def test_champion_and_role_filter_every_game_by_the_selected_player(self):
        """Different picks by the others never change which games count."""
        matches = [match(str(number), "abc", win=number != 2) for number in range(4)]
        for number, payload in enumerate(matches):
            a, b, c = payload["info"]["participants"][:3]
            a.update(championName="Ahri" if number == 3 else "Lux", teamPosition="MIDDLE")
            b.update(championName="Jinx", teamPosition="BOTTOM")
        for filters, record in (({}, (4, 3)), ({"champion": "Lux"}, (3, 2)), ({"champion": "Ahri"}, (1, 1)),
                                ({"role": "Mid"}, (4, 3)), ({"champion": "Lux", "role": "Mid"}, (3, 2))):
            with self.subTest(filters=filters):
                [row] = aggregate_parties(matches, "a", "abc", **filters)
                self.assertEqual((row.games, row.wins), record)
        for filters in ({"champion": "Jinx"}, {"role": "ADC"}):
            self.assertEqual(aggregate_parties(matches, "a", "abc", **filters), [])

    def test_filters_and_exclusions(self):
        matches = [match("1", "abc"), match("2", "abc", queue=450),
                   match("3", "abcde"), match("4", "abc", remake=True),
                   match("5", "abc", queue=1750), match("6", "abc", queue=9999)]
        incomplete = match("7", "abc")
        incomplete["info"]["participants"] = incomplete["info"]["participants"][:3]
        unavailable = match("8", "abc")
        unavailable["info"]["resultUnavailable"] = True
        rows = aggregate_parties(matches + [incomplete, unavailable], "a", "abcde", 3, queues={440})
        self.assertEqual([(r.games, r.wins) for r in rows], [(1, 1)])
        self.assertEqual(len(aggregate_parties(matches, "a", "abcde")), 3)

    def test_opponents_and_unknown_players_are_not_members(self):
        payload = match("1", "ab")
        rows = aggregate_parties([payload], "a", {"a", "b", "enemy"})
        self.assertEqual(rows, [])

    def test_roles_lineups_and_field_limits(self):
        payload = match("1", "abcde")
        payload["info"]["participants"][0]["championName"] = "MonkeyKing"
        row = aggregate_parties([payload], "a", "abcde")[0]
        self.assertEqual(dict(row.lineups.most_common(1)[0][0])["a"], "Wukong")
        embed = group_embed(group_records([row], {p: "_*"*100 for p in "abcde"}), "Name")
        self.assertGreater(len(embed.fields), 1)
        self.assertEqual([f.name for f in embed.fields[:3]], ["Win Rate", "Record", "Games"])
        players = embed.fields[3:]
        lines = "\n".join(f.value for f in players).split("\n")
        self.assertEqual(len(lines), 5)
        self.assertTrue(all(len(f.value) <= 1024 and not f.inline for f in players))
        self.assertTrue(all(line.startswith("**") and " — Top · " in line for line in lines))
        self.assertTrue(lines[0].endswith("Wukong"))

    def test_modes_without_roles_leave_the_role_out(self):
        payload = match("1", "abc", queue=450)
        for participant in payload["info"]["participants"]:
            participant["teamPosition"] = ""
        embed = group_embed(group_records(aggregate_parties([payload], "a", "abc"), {"a": "A#1"}), "Name")
        self.assertEqual(embed.fields[3].name, "Most-used lineup (1 game)")
        self.assertEqual(embed.fields[3].value.split("\n")[0], "**A#1** — Garen")

    def test_cache_query_is_player_scoped_and_keeps_remakes(self):
        with tempfile.TemporaryDirectory() as directory:
            cache = MatchCache(Path(directory)/"matches.sqlite")
            try:
                for payload in [match("1", "abc"), match("2", "abc", remake=True), match("3", "xyz")]:
                    cache.put(payload["metadata"]["matchId"], "NA1", payload)
                self.assertEqual([m["metadata"]["matchId"] for m in cache.player_match_payloads("a")], ["2", "1"])
                self.assertEqual(cache.remake_match_ids("a"), {"2"})
                self.assertEqual(cache.remake_match_ids("x"), set())
                self.assertEqual(cache.remake_match_ids(), {"2"})
            finally:
                cache.close()


def message_id(age_hours=0):
    return (int((time.time() - age_hours * 3600) * 1000) - 1420070400000) << 22


class GroupCommandTests(unittest.IsolatedAsyncioTestCase):
    """``/winrate group:`` shows records for groups of tracked teammates."""

    PLAYERS = {None: Target("a", "NA1", "A#1"), "B#1": Target("b", "NA1", "B#1"),
               "D#1": Target("d", "NA1", "D#1"), "New#1": Target("new", "NA1", "New#1")}

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.cache = MatchCache(Path(folder.name) / "matches.sqlite")
        self.addCleanup(self.cache.close)
        for payload in (match("1", "abc"), match("2", "abc", win=False), match("3", "abc", queue=450),
                        match("4", "abcd"), match("5", "abcde"), match("6", "abc", remake=True),
                        match("7", ["a", "b", "new"], win=False, queue=420)):
            self.cache.put(payload["metadata"]["matchId"], "NA1", payload)

    async def ask(self, remake_lp=None, **options):
        self.saved = AsyncMock()
        ctx = SimpleNamespace(author=SimpleNamespace(id=1), defer=AsyncMock(), respond=AsyncMock(), selected_options=None)

        async def lookup(_ctx, _server, name, **_kwargs):
            ctx.defer.assert_awaited_once()
            return self.PLAYERS.get(name)

        known = {p: SimpleNamespace(puuid=p, riot_id=f"{p.upper()}#1") for p in "abcde"}
        with patch.object(winrate, "log_command"), patch.object(winrate, "target_for", lookup), \
                patch("bot_app.commands.shared.target_for", lookup), \
                patch.object(winrate, "load_accounts", return_value=known), \
                patch.object(winrate, "load_teammates", return_value={}), \
                patch.object(winrate, "load_partymates", return_value={}), \
                patch.object(winrate, "get_match_cache", return_value=self.cache), \
                patch.object(winrate, "remake_lp_changes", return_value=remake_lp or {}), \
                patch("bot_app.commands.account_switch.remember_view_state", self.saved), \
                patch.object(winrate, "load_record") as scan:
            await winrate.WinrateCommands.winrate.callback(Mock(), ctx, **options)
            scan.assert_not_called()
        ctx.respond.assert_awaited_once()
        return ctx.respond.await_args.kwargs

    async def test_lists_every_group_without_choosing_teammates(self):
        reply = await self.ask(group="Any size")
        view, embed = reply["view"], reply["embed"]
        self.assertEqual(embed.title, "Group Win Rate — A#1")
        self.assertEqual(embed.description, "3 players · Ranked Flex")
        self.assertEqual([f.value for f in embed.fields[:3]], ["50.0%", "1W–1L", "2"])
        self.assertEqual(embed.fields[3].name, "Most-played role · Most-used lineup (2 games)")
        self.assertEqual(embed.fields[3].value, "\n".join(f"**{p}#1** — Top · Garen" for p in "ABC"))
        self.assertEqual(embed.footer.text, "Group 1/4 · All saved games, including earlier seasons")
        self.assertEqual(self.saved.await_args.args[1:], (VIEW_KIND, view.state()))
        self.assertEqual(json.loads(json.dumps(view.state())), view.state())

    async def test_each_size_lists_only_that_size(self):
        for label, size in GROUP_SIZES.items():
            with self.subTest(label=label):
                reply = await self.ask(group=label)
                groups = reply["view"].items if "view" in reply else [reply["embed"]]
                if size == 3:
                    self.assertEqual({len(g["players"]) for g in groups}, {3})
                elif size:
                    self.assertIn(f"{size} players · ", reply["embed"].description)
                    self.assertIn("Group 1/1", reply["embed"].footer.text)

    async def test_teammate_narrows_the_list_and_may_be_unlisted(self):
        reply = await self.ask(group="Any size", teammate="D#1")
        self.assertEqual(reply["embed"].title, "Group Win Rate — A#1 + D#1")
        self.assertEqual([len(g["players"]) for g in reply["view"].items], [4, 5])
        unlisted = (await self.ask(group="Any size", teammate="New#1"))["embed"]
        self.assertEqual((unlisted.description, unlisted.fields[1].value), ("3 players · Ranked Solo/Duo", "0W–1L"))
        self.assertIn("New#1", unlisted.fields[3].value)

    async def test_filters_and_empty_result(self):
        aram = (await self.ask(group="Any size", queue="ARAM"))["embed"]
        self.assertEqual(aram.description, "3 players · ARAM")
        catalog = SimpleNamespace(by_query=lambda name: SimpleNamespace(name=name))
        with patch.object(winrate.ddragon, "catalog", return_value=catalog):
            played = await self.ask(group="Any size", queue="Ranked", champion="Garen", role="Top")
            other = await self.ask(group="Any size", queue="Ranked", champion="Ahri", role="Top")
        self.assertEqual(played["embed"].description, "3 players · Ranked Flex · Garen · Top")
        self.assertIn("Garen · Top", WinrateGroupsView(**played["view"].state()).render().description)
        self.assertEqual(other["embed"].description, "Ranked · Ahri · Top\nNo games match these filters.")
        by_queue = await self.ask(group="3 players", queue="Ranked Flex")
        self.assertIn("Ranked Flex", by_queue["embed"].description)
        self.assertNotIn("view", by_queue)
        empty = await self.ask(group="5 players", queue="ARAM")
        self.assertEqual(empty["embed"].description, "ARAM\nNo games match these filters.")
        self.assertNotIn("view", empty)
        self.saved.assert_not_awaited()

    async def test_posts_from_before_the_new_look_still_turn_pages(self):
        """Their saved record has no filters and may name unused options."""
        state = (await self.ask(group="Any size"))["view"].state()
        old = {"groups": state["groups"], "title": "Groups — A#1", "note": "Not used for groups: role", "page": 1}
        embed = WinrateGroupsView(**old).render()
        self.assertEqual(embed.title, "Groups — A#1")
        self.assertEqual(embed.footer.text, "Group 2/4 · Not used for groups: role")
        self.assertEqual([f.name for f in embed.fields[:3]], ["Win Rate", "Record", "Games"])

    async def test_remakes_follow_recorded_lp(self):
        for change, record in ((None, "1W–1L"), (20, "2W–1L"), (-20, "1W–2L")):
            embed = (await self.ask({"6": change} if change else None, group="3 players", queue="Ranked Flex"))["embed"]
            self.assertEqual(record, embed.fields[1].value)

    async def test_buttons_restore_page_and_expire(self):
        state = (await self.ask(group="Any size"))["view"].state()
        state = json.loads(json.dumps({**state, "page": 2}))
        self.assertIn(VIEW_KIND, POST_KINDS_WITHOUT_MATCH_DATA)
        bot = Mock()
        states = [{"message_id": message_id(age), "kind": VIEW_KIND, "payload": state} for age in (1, 25)]
        with patch("bot_app.command_views.load_embed_button_states", return_value=states):
            self.assertEqual(register_persistent_command_views(bot), 1)
        view = bot.add_view.call_args.args[0]
        self.assertTrue(view.is_persistent())
        self.assertIn("Group 3/4", view.render().footer.text)

        message = SimpleNamespace(id=message_id(1), channel=SimpleNamespace(id=5))
        click = SimpleNamespace(id=message_id(), message=message, response=SimpleNamespace(defer=AsyncMock()),
                                edit_original_response=AsyncMock())
        self.assertTrue(await view.interaction_check(click))
        with patch("bot_app.commands.winrate_groups.remember_view_state", AsyncMock()) as save:
            await view.next_button.callback(click)
        click.response.defer.assert_awaited_once()
        self.assertIn("Group 4/4", click.edit_original_response.await_args.kwargs["embed"].footer.text)
        self.assertEqual(save.await_args.args[2]["page"], 3)

        old = SimpleNamespace(id=message_id(), type=discord.InteractionType.component,
                              message=SimpleNamespace(id=message_id(25)), data={"custom_id": "winrate:groups:next"},
                              response=SimpleNamespace(send_message=AsyncMock()))
        self.assertFalse(await view.interaction_check(old))
        await answer_expired_click(old)
        old.response.send_message.assert_awaited_once_with(EXPIRED_TEXT, ephemeral=True)

    async def test_registered_winrate_has_group_as_its_last_option(self):
        bot = discord.Bot()
        registry.register_all(bot)
        registered = {command.name: command for command in bot.pending_application_commands}
        options = registered["winrate"].to_dict()["options"]
        self.assertEqual([o["name"] for o in options], ["username", "champion", "queue", "role", "server",
                                                        "teammate", "group"])
        self.assertEqual([c["name"] for c in options[-1]["choices"]], list(GROUP_SIZES))
        self.assertFalse(any(o["required"] for o in options))
        self.assertTrue(all(len(o["description"]) <= 100 for o in options))

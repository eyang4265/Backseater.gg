"""The ``/profile`` embed layout."""

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import discord
from discord.ui.view import ViewStore

from bot_app.commands import account_switch
from bot_app.commands.player import profile
from bot_app.commands.shared import Target, account_target
from bot_app.queues import FLEX_QUEUE_ID, SOLO_QUEUE_ID
from bot_app.ranks import RankSnapshot
from bot_app.riot import RiotAPIError
from bot_app.store import load_accounts
from tests.test_account_switch import LinkedCase, click, context

TARGET = Target("p", "NA1", "jisiyi2005#NA1", icon_url="https://example.com/icon.png")
SOLO = RankSnapshot("DIAMOND", "II", 14, wins=107, losses=77)
FLEX = RankSnapshot("EMERALD", "III", 13, wins=94, losses=89)
CHAMPIONS = {13: "Ryze", 81: "Ezreal", 157: "Yasuo"}
MASTERIES = [
    {"championId": 13, "championPoints": 875289},
    {"championId": 81, "championPoints": 225484},
    {"championId": 157, "championPoints": 185833},
]


def build(ranks, masteries=MASTERIES, tft_entries=None):
    """The embed dictionary for one account with the given Riot answers."""
    client = Mock()
    client.summoner_level.return_value = 501
    if isinstance(masteries, Exception):
        client.top_champion_masteries.side_effect = masteries
    else:
        client.top_champion_masteries.return_value = masteries
    client.tft_league_entries.return_value = tft_entries
    catalog = Mock()
    catalog.by_key.side_effect = lambda key: SimpleNamespace(name=CHAMPIONS[key])
    accounts = {"a": SimpleNamespace(puuid="p", discord_id=1)}
    tft_accounts = {"1": SimpleNamespace(puuid="tft", server="NA1")}
    with patch.object(profile, "get_client", return_value=client), patch.object(
        profile, "fetch_ranks", return_value=ranks
    ), patch.object(profile.ddragon, "catalog", return_value=catalog), patch.object(
        profile, "champion_emoji", side_effect=lambda champion: f"<:{champion.name}:1>"
    ), patch("bot_app.emoji.rank_emoji", side_effect=lambda tier: f"<:{tier.lower()}:2>"), patch.object(
        profile, "load_accounts", return_value=accounts
    ), patch.object(profile, "load_tft_accounts", return_value=tft_accounts):
        return asyncio.run(profile._profile_reply(TARGET))["embed"].to_dict()


class ProfileLayoutTests(unittest.TestCase):
    def test_ranks_sit_side_by_side_above_the_champions(self) -> None:
        embed = build({SOLO_QUEUE_ID: SOLO, FLEX_QUEUE_ID: FLEX})
        self.assertEqual(embed["author"]["name"], "jisiyi2005#NA1")
        self.assertEqual(embed["author"]["icon_url"], TARGET.icon_url)
        self.assertEqual(embed["description"], "Level 501")
        self.assertEqual(
            [(field["name"], field["value"], field["inline"]) for field in embed["fields"]],
            [
                ("Ranked Solo", "<:diamond:2> **Diamond II** · 14 LP\n107W 77L · 58%\n\u200b", True),
                ("Ranked Flex", "<:emerald:2> **Em III** · 13 LP\n94W 89L · 51%", True),
                (
                    "Top Champions",
                    "<:Ryze:1> **Ryze** · 875,289 pts\n"
                    "<:Ezreal:1> **Ezreal** · 225,484 pts\n"
                    "<:Yasuo:1> **Yasuo** · 185,833 pts",
                    False,
                ),
            ],
        )

    def test_unranked_and_failed_rank_lookups_show_only_unranked(self) -> None:
        for ranks in ({SOLO_QUEUE_ID: RankSnapshot(), FLEX_QUEUE_ID: RankSnapshot()}, None):
            embed = build(ranks)
            self.assertEqual([field["value"] for field in embed["fields"][:2]], ["Unranked\n\u200b", "Unranked"])

    def test_apex_rank_without_games_has_no_record_line(self) -> None:
        embed = build({SOLO_QUEUE_ID: RankSnapshot("MASTER", "I", 120)})
        self.assertEqual(embed["fields"][0]["value"], "<:master:2> **Master** · 120 LP\n\u200b")

    def test_missing_masteries_leave_the_champions_out(self) -> None:
        for masteries in ([], RiotAPIError("down")):
            names = [field["name"] for field in build({}, masteries)["fields"]]
            self.assertEqual(names, ["Ranked Solo", "Ranked Flex"])

    def test_a_tft_standing_is_a_third_column(self) -> None:
        entry = {"queueType": "RANKED_TFT", "tier": "GOLD", "rank": "I", "leaguePoints": 5,
                 "wins": 6, "losses": 4}
        field = build({}, tft_entries=[entry])["fields"][2]
        self.assertEqual(
            (field["name"], field["value"], field["inline"]),
            ("TFT", "<:gold:2> **Gold I** · 5 LP\n6W 4L · 60%", True),
        )


class ProfileControlTests(LinkedCase):
    """A profile's only control is the Account dropdown."""

    def setUp(self) -> None:
        """Answer every Riot lookup without a request."""
        super().setUp()
        for target, new in (("fetch_ranks", Mock(return_value={})), ("get_client", Mock()),
                            ("_top_mastery_lines", Mock(return_value=[])), ("_tft_rank_value", Mock(return_value=None))):
            patcher = patch.object(profile, target, new)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_the_dropdown_is_alone_from_the_first_post_to_after_a_restart(self) -> None:
        """The saved control also redraws older posts, which drops their OP.GG button."""
        async def scenario():
            """Send Ann's main, pick the alt, then pick the main through the saved control."""
            ctx = context()
            main = account_target(next(a for a in load_accounts().values() if a.puuid == "ann"))
            await account_switch.send_player_reply(
                ctx, "profile", main, await profile._profile_reply(main), {})
            sent = ctx.respond.await_args.kwargs
            picked = click("alt")
            select = sent["view"].children[-1]
            select.refresh_state(picked)
            await select.callback(picked)
            store = ViewStore(Mock())
            account_switch.register_account_switch(SimpleNamespace(add_view=store.add_view))
            saved = click("ann")
            before = asyncio.all_tasks()
            store.dispatch(discord.ComponentType.string_select.value, "account:switch", saved)
            await asyncio.gather(*(asyncio.all_tasks() - before))
            return [sent] + [i.message.edit.await_args.kwargs for i in (picked, saved)]

        for options, name in zip(asyncio.run(scenario()), ("Ann#NA1", "Alt#EUW", "Ann#NA1")):
            [[select]] = [row["components"] for row in options["view"].to_components()]
            self.assertEqual(select["placeholder"], "Account")
            self.assertEqual(options["embed"].author.name, name)

    def test_one_account_has_no_controls(self) -> None:
        """There is nothing to switch to."""
        reply = asyncio.run(profile._profile_reply(Target("else", "NA1", "Else#NA1")))
        self.assertEqual(set(reply), {"embed"})

    def test_saved_dropdown_with_an_unavailable_renderer_replies_privately(self) -> None:
        self.records[1] = {"kind": "account_switch", "payload": {"command": "opgg", "settings": {}}}
        old = click("alt")
        asyncio.run(account_switch._SavedSelect(account_switch.CONTROL_ID).callback(old))
        old.followup.send.assert_awaited_once_with("This post's saved data is unavailable.", ephemeral=True)
        old.edit_original_response.assert_not_awaited()

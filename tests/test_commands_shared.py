"""Player target resolution across stored and explicit options."""

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call, patch

from bot_app.commands.shared import (
    _discord_user_id,
    command_option_fields,
    log_command,
    log_command_completion,
    not_found_embed,
    resolve_username,
    resolve_tft_username,
    supplied_options_text,
    Target,
    latest_match_id_or_reply,
    tracked_players_in_lobby,
    tracked_players_in_match,
)
from bot_app.store import Account


class TargetResolutionTests(unittest.TestCase):
    def setUp(self) -> None:
        """Prepare fixtures for the test case."""
        self.ctx = SimpleNamespace(author=SimpleNamespace(id=1))
        self.accounts = {
            "1": Account("1", "p1", "NA1", "One#NA1"),
            "2": Account("2", "p2", "EUW1", "Two#EUW"),
        }
        self.teammates: dict[str, Account] = {}
        patcher = patch(
            "bot_app.commands.shared.load_teammates",
            side_effect=lambda: self.teammates,
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_defaults_to_callers_stored_account(self) -> None:
        """Verify that defaults to callers stored account."""
        with patch("bot_app.commands.shared.load_accounts", return_value=self.accounts):
            target = resolve_username(self.ctx, None, None, include_icon=False)
        self.assertEqual(
            (target.puuid, target.server, target.riot_id), ("p1", "NA1", "One#NA1")
        )

    def test_tft_defaults_to_separate_tft_registry(self) -> None:
        """A TFT command never inherits the caller's League PUUID."""
        tft_accounts = {
            "1": Account("1", "tft-p1", "NA1", "TftOne#NA1")
        }
        with patch(
            "bot_app.commands.shared.load_tft_accounts", return_value=tft_accounts
        ):
            target = resolve_tft_username(self.ctx, None, None)
        self.assertEqual(target.puuid, "tft-p1")
        self.assertNotEqual(target.puuid, self.accounts["1"].puuid)

    def test_typed_tracked_and_untracked_mentions(self) -> None:
        """A mention resolves the mentioned user's tracked account, or nothing."""
        with patch("bot_app.commands.shared.load_accounts", return_value=self.accounts):
            tracked = resolve_username(self.ctx, None, "<@2>", include_icon=False)
            missing = resolve_username(self.ctx, None, "<@3>", include_icon=False)
        self.assertEqual(tracked.puuid, "p2")
        self.assertIsNone(missing)
        self.assertIn(
            "no tracked Riot account",
            not_found_embed("<@3>", None).description,
        )

    def test_mention_resolves_a_teammate_when_not_tracked(self) -> None:
        """A ``username`` mention of a teammate-only user still resolves."""
        self.teammates = {
            "tm-puuid": Account("9", "tm-puuid", "EUW1", "Mate#EUW"),
        }
        with patch("bot_app.commands.shared.load_accounts", return_value=self.accounts):
            target = resolve_username(self.ctx, None, "<@9>", include_icon=False)
        self.assertEqual(
            (target.puuid, target.server, target.riot_id),
            ("tm-puuid", "EUW1", "Mate#EUW"),
        )

    def test_default_target_falls_back_to_a_linked_teammate(self) -> None:
        """With no username and no tracked account, the caller's teammate is used."""
        self.teammates = {
            "tm-puuid": Account("1", "tm-puuid", "NA1", "Mate#NA1"),
        }
        with patch("bot_app.commands.shared.load_accounts", return_value={}):
            target = resolve_username(self.ctx, None, None, include_icon=False)
        self.assertEqual(target.puuid, "tm-puuid")

    def test_combined_riot_id_and_embedded_platform_tag(self) -> None:
        """Verify that a combined Name#Tag summoner resolves, including a stray region tag."""
        client = Mock()
        client.puuid.return_value = "explicit"
        client.home_platform.side_effect = lambda _puuid, candidates: candidates[0]
        client.riot_id.return_value = "Name#Tag"
        with (
            patch("bot_app.commands.shared.load_accounts", return_value={}),
            patch("bot_app.commands.shared.get_client", return_value=client),
        ):
            combined = resolve_username(
                self.ctx, None, "Name#Tag", include_icon=False
            )
            pasted = resolve_username(
                self.ctx, None, "The Honored One\n#NA11", include_icon=False
            )
            platform_tag = resolve_username(
                self.ctx, None, "Name#EUW1", include_icon=False
            )
        self.assertEqual(combined.puuid, "explicit")
        self.assertEqual(pasted.puuid, "explicit")
        self.assertIn(call("The Honored One", "NA11", "NA1"), client.puuid.mock_calls)
        self.assertEqual(platform_tag.server, "EUW1")
        self.assertIn(call("Name", "EUW1", "EUW1"), client.puuid.mock_calls)

    def test_supplied_server_only_orders_the_na_euw_kr_sweep(self) -> None:
        """Verify that a named server is tried first but the others still get checked."""
        client = Mock()
        client.puuid.side_effect = lambda name, tag, server: (
            "found" if server == "KR" else None
        )
        client.home_platform.side_effect = lambda _puuid, candidates: next(
            (item for item in candidates if item == "KR"), None
        )
        client.riot_id.return_value = "Name#Tag"
        with (
            patch("bot_app.commands.shared.load_accounts", return_value={}),
            patch("bot_app.commands.shared.get_client", return_value=client),
        ):
            target = resolve_username(self.ctx, "EUW1", "Name#Tag", include_icon=False)
        self.assertEqual((target.puuid, target.server), ("found", "KR"))
        self.assertEqual(
            [item.args[2] for item in client.puuid.mock_calls],
            ["EUW1", "NA1", "KR"],
        )
        self.assertIn(
            "EUW1, NA1, or KR", not_found_embed("Name#Tag", "EUW1").description
        )

    def test_home_platform_probe_decides_the_server(self) -> None:
        """Verify the summoner probe, not the regional riot-id route, picks the server."""
        client = Mock()
        client.puuid.return_value = "found"
        client.home_platform.return_value = "EUW1"
        client.riot_id.return_value = "Name#Tag"
        with (
            patch("bot_app.commands.shared.load_accounts", return_value={}),
            patch("bot_app.commands.shared.get_client", return_value=client),
        ):
            target = resolve_username(self.ctx, None, "Name#Tag", include_icon=False)
        self.assertEqual(target.server, "EUW1")
        client.home_platform.assert_called_once_with("found", ["NA1", "EUW1", "KR"])

    def resolve_name(self, username, server=None, *, accounts=None, found=None):
        """Resolve a typed name; ``found`` maps the (name, tag) pairs that Riot knows."""
        client = Mock()
        client.puuid.side_effect = lambda name, tag, _server: (found or {}).get((name, tag))
        client.home_platform.side_effect = lambda _puuid, candidates: candidates[0]
        client.riot_id.side_effect = lambda puuid, _server: f"{puuid}#riot"
        with (
            patch("bot_app.commands.shared.load_accounts",
                  return_value=self.accounts if accounts is None else accounts),
            patch("bot_app.commands.shared.get_client", return_value=client),
        ):
            return resolve_username(self.ctx, server, username, include_icon=False), client

    def test_a_name_without_a_tag_finds_the_tracked_account(self) -> None:
        """Any tag and any case match, from saved data only."""
        accounts = {"5": Account("5", "tea", "NA1", "BlyTea#Tea"),
                    "6": Account("6", "tee", "NA1", "Blytee#NA1")}
        for typed in ("blytea", "BLYTEA", " BlyTea "):
            target, client = self.resolve_name(typed, accounts=accounts)
            self.assertEqual((target.puuid, target.server, target.riot_id), ("tea", "NA1", "BlyTea#Tea"))
            client.puuid.assert_not_called()

    def test_an_untracked_name_tries_the_na1_tag_first(self) -> None:
        """Similar tracked names do not match."""
        accounts = {"6": Account("6", "tee", "NA1", "Blytee#NA1")}
        target, client = self.resolve_name("blytea", accounts=accounts, found={("blytea", "NA1"): "riot"})
        self.assertEqual((target.puuid, target.server), ("riot", "NA1"))
        client.puuid.assert_called_once_with("blytea", "NA1", "NA1")

    def test_an_unknown_name_is_not_found(self) -> None:
        """Nothing tracked and nothing at Riot ends in the usual reply."""
        target, client = self.resolve_name("nobody")
        self.assertIsNone(target)
        self.assertEqual([item.args[1] for item in client.puuid.mock_calls], ["NA1", "EUW1", "KR"])

    def test_a_failed_lookup_names_the_riot_ids_it_tried(self) -> None:
        """The reply lists exactly the Riot IDs asked for, in order, tags included."""
        for typed, server, expected in (
            ("blytea", None, "Couldn't find blytea#NA1, blytea#EUW1, or blytea#KR."),
            ("blytea", "EUW1", "Couldn't find blytea#EUW1, blytea#NA1, or blytea#KR."),
            ("blytea", "BR1", "Couldn't find blytea#BR1, blytea#NA1, blytea#EUW1, or blytea#KR."),
            ("blytea#kr", None, "Couldn't find blytea#KR, blytea#NA1, or blytea#EUW1."),
            ("blytea#abc", None, "blytea#abc could not be found on NA1, EUW1, or KR."),
            ("blytea # abc", "EUW1", "blytea#abc could not be found on EUW1, NA1, or KR."),
            ("blytea#NA1", "EUW1", "blytea#NA1 could not be found on EUW1, NA1, or KR."),
        ):
            with self.subTest(typed=typed, server=server):
                target, client = self.resolve_name(typed, server)
                self.assertIsNone(target)
                description = not_found_embed(typed, server).description
                self.assertEqual(description, expected)
                for name, tag, _platform in (item.args for item in client.puuid.mock_calls):
                    self.assertIn(f"{name}#{tag}", description)

    def test_a_full_riot_id_ignores_tracked_names(self) -> None:
        """A typed tag means exactly that account, even when only the name is tracked."""
        accounts = {"5": Account("5", "tea", "NA1", "BlyTea#Tea")}
        for typed, tag in (("blytea#NA1", "NA1"), ("blytea#other", "other")):
            target, _client = self.resolve_name(typed, accounts=accounts, found={("blytea", tag): "riot"})
            self.assertEqual(target.puuid, "riot")

    def test_duplicate_tracked_names_have_a_fixed_order(self) -> None:
        """The chosen server wins, then the NA1 tag, then the Riot ID's order."""
        zed, abc = Account("1", "z", "NA1", "Same#zed"), Account("2", "a", "NA1", "Same#abc")
        euw, na1 = Account("3", "e", "EUW1", "Same#EUW"), Account("4", "n", "NA1", "Same#NA1")
        for accounts, server, expected in (
            ([zed, abc, euw, na1], None, "n"),
            ([zed, abc, euw, na1], "EUW1", "e"),
            ([zed, abc], None, "a"),
            ([abc, zed], None, "a"),
        ):
            target, _client = self.resolve_name(
                "same", server, accounts={item.discord_id: item for item in accounts})
            self.assertEqual(target.puuid, expected)

    def test_a_shared_name_prefers_a_main(self) -> None:
        """A main wins on the chosen server, then the NA1 tag and Riot ID decide."""
        na1_alt = Account("1", "na1-alt", "NA1", "Same#NA1", owner="90", main=False)
        abc_alt = Account("2", "abc-alt", "NA1", "Same#abc", owner="91", main=False)
        nobodys = Account("3", "nobodys", "NA1", "Same#aaa", owner="", main=False)
        tea_main = Account("4", "tea-main", "NA1", "Same#Tea", owner="92", main=True)
        zed_main = Account("5", "zed-main", "NA1", "Same#zed", owner="93", main=True)
        na1_main = Account("6", "na1-main", "NA1", "Same#NA1", owner="94", main=True)
        euw_alt = Account("7", "euw-alt", "EUW1", "Same#aaa", owner="95", main=False)
        euw_main = Account("8", "euw-main", "EUW1", "Same#EUW", owner="96", main=True)
        for case, accounts, server, expected in (
            ("main beats an NA1-tagged alt", [na1_alt, tea_main], None, "tea-main"),
            ("both alts use the NA1 tag", [abc_alt, na1_alt], None, "na1-alt"),
            ("two mains use the NA1 tag", [tea_main, na1_main], None, "na1-main"),
            ("two mains without NA1 use the Riot ID", [zed_main, tea_main], None, "tea-main"),
            ("main beats an account with no owner", [nobodys, tea_main], None, "tea-main"),
            ("server beats a main elsewhere", [tea_main, euw_alt], "EUW1", "euw-alt"),
            ("main wins within the server", [tea_main, euw_alt, euw_main], "EUW1", "euw-main"),
            ("a single alt is used", [na1_alt], None, "na1-alt"),
        ):
            for order in (accounts, accounts[::-1]):
                with self.subTest(case, first=order[0].puuid):
                    target, client = self.resolve_name(
                        "same", server, accounts={item.discord_id: item for item in order})
                    self.assertEqual(target.puuid, expected)
                    client.puuid.assert_not_called()

    def test_a_chosen_server_is_not_overridden_by_a_tracked_name(self) -> None:
        """A tracked account elsewhere does not replace the lookup that was asked for."""
        target, client = self.resolve_name("one", "EUW1", found={("one", "EUW1"): "riot"})
        self.assertEqual((target.puuid, target.server), ("riot", "EUW1"))
        client.puuid.assert_called_once_with("one", "EUW1", "EUW1")

    def test_a_discord_mention_wins_over_account_names(self) -> None:
        """A mention is looked up by user, even if an account has the same text as its name."""
        accounts = {**self.accounts, "7": Account("7", "odd", "NA1", "<@2>#NA1")}
        target, client = self.resolve_name("<@2>", accounts=accounts)
        self.assertEqual(target.puuid, "p2")
        client.puuid.assert_not_called()

    def test_mention_parser_is_exact(self) -> None:
        """Verify that mention parser is exact."""
        self.assertEqual(_discord_user_id("<@!123>"), "123")
        self.assertEqual(_discord_user_id("123"), "123")
        self.assertIsNone(_discord_user_id("!!123"))

    def test_match_and_livegame_include_every_tracked_participant(self) -> None:
        """Both announcement commands highlight all tracked players present."""
        target = Target("p1", "NA1", "One#NA1")
        participants = [{"puuid": "p1"}, {"puuid": "p2"}, {"puuid": "other"}]
        with patch("bot_app.commands.shared.load_accounts", return_value=self.accounts):
            match_players = tracked_players_in_match(
                {"info": {"participants": participants}}, target
            )
            live_players = tracked_players_in_lobby(
                {"participants": participants}, target
            )

        self.assertEqual({player.puuid for player in match_players}, {"p1", "p2"})
        self.assertEqual({player.puuid for player in live_players}, {"p1", "p2"})

    def test_match_and_livegame_include_linked_teammates_present(self) -> None:
        """Command summaries include teammates once and exclude absent accounts."""
        target = Target("p1", "NA1", "One#NA1")
        teammates = {
            "mate": Account("3", "mate", "NA1", "Mate#NA1"),
            "absent": Account("4", "absent", "NA1", "Absent#NA1"),
            "duplicate": self.accounts["1"],
        }
        participants = [{"puuid": "p1"}, {"puuid": "mate"}]
        with (
            patch("bot_app.commands.shared.load_accounts", return_value=self.accounts),
            patch("bot_app.commands.shared.load_teammates", return_value=teammates),
        ):
            for players in (
                tracked_players_in_match({"info": {"participants": participants}}, target),
                tracked_players_in_lobby({"participants": participants}, target),
            ):
                self.assertEqual([player.puuid for player in players], ["p1", "mate"])

    def test_explicit_untracked_target_is_still_highlighted(self) -> None:
        """A selected player remains highlighted even without a stored account."""
        target = Target("guest", "KR", "Guest#KR")
        participants = [{"puuid": "p2"}, {"puuid": "guest"}]
        with patch("bot_app.commands.shared.load_accounts", return_value=self.accounts):
            players = tracked_players_in_match(
                {"info": {"participants": participants}}, target
            )

        self.assertEqual({player.puuid for player in players}, {"p2", "guest"})

    def test_not_found_replies_echo_every_supplied_option(self) -> None:
        """A failed lookup names the platforms searched and the caller's own inputs."""
        ctx = SimpleNamespace(
            selected_options=[
                {"name": "username", "value": "Nmae#Tag"},
                {"name": "server", "value": "EUW1"},
                {"name": "match_id", "value": ""},
            ]
        )
        description = not_found_embed("Nmae#Tag", "EUW1", ctx=ctx).description
        self.assertIn("EUW1, NA1, or KR", description)
        self.assertIn("username: `Nmae#Tag`", description)
        self.assertIn("server: `EUW1`", description)
        self.assertNotIn("match_id", description)

    def test_not_found_reply_says_when_no_option_was_supplied(self) -> None:
        """Bare invocations explain that the caller's own linked account was used."""
        ctx = SimpleNamespace(selected_options=[])
        description = not_found_embed(None, None, ctx=ctx).description
        self.assertIn("no tracked Riot account", description)
        self.assertIn("defaulted to your own linked account", description)

    def test_supplied_options_text_is_empty_without_a_context(self) -> None:
        """Call sites that cannot pass a context keep the plain message."""
        self.assertEqual(supplied_options_text(None), "")

    def test_command_duration_is_logged_at_info(self) -> None:
        """Slow commands can be found without turning on DEBUG."""
        ctx = SimpleNamespace(command="match", _debug_command_started_at=10.0)
        with patch("bot_app.commands.shared.time.perf_counter", return_value=12.5), \
                self.assertLogs("bot_app.commands.shared", level="INFO") as logs:
            log_command_completion(ctx)
        self.assertIn("/match completed in 2500ms", logs.output[0])

    def test_command_debugging_logs_selected_options_once(self) -> None:
        """Use the common logger for every command without duplicate lines."""
        ctx = SimpleNamespace(
            command="trends",
            author="Tester",
            channel="#bot",
            selected_options=[{"name": "champion", "value": "Ahri"}],
        )
        self.assertEqual(command_option_fields(ctx), {"champion": "Ahri"})
        with self.assertLogs("bot_app.commands.shared", level="INFO") as logs:
            log_command(ctx, **command_option_fields(ctx))
            log_command(ctx, champion="Ahri")
        self.assertEqual(len(logs.output), 1)
        self.assertIn("champion=Ahri", logs.output[0])

    def test_private_text_is_reduced_to_length_after_merging_options(self) -> None:
        for name, option in (("msg", "message"),):
            for explicit in ({}, {option: "private-override"}):
                with self.subTest(command=name, explicit=bool(explicit)):
                    ctx = SimpleNamespace(
                        command=name,
                        interaction=SimpleNamespace(data={
                            "options": [{"name": option, "value": "private-raw"}]
                        }),
                        selected_options=[{"name": "channel", "value": "allowed"}],
                    )
                    with self.assertLogs("bot_app.commands.shared", level="DEBUG") as logs:
                        log_command(ctx, **explicit)
                        log_command_completion(ctx)
                    output = "\n".join(logs.output)
                    self.assertNotIn("private-", output)
                    self.assertIn(f"{option}_length={len(explicit.get(option, 'private-raw'))}", output)
                    self.assertIn("channel=allowed", output)
                    self.assertIn(f"/{name} completed in", output)

    def test_command_logging_recovers_all_nested_interaction_arguments(self) -> None:
        """INFO diagnostics retain arguments from the raw nested payload."""
        ctx = SimpleNamespace(
            command="example",
            author="Tester",
            channel="#bot",
            selected_options=[{"name": "champion", "value": "Ahri"}],
            interaction=SimpleNamespace(
                data={
                    "options": [
                        {
                            "name": "lookup",
                            "options": [
                                {"name": "username", "value": "Player#NA1"},
                                {"name": "position", "value": 3},
                            ],
                        }
                    ]
                }
            ),
        )
        self.assertEqual(
            command_option_fields(ctx),
            {"username": "Player#NA1", "position": 3, "champion": "Ahri"},
        )
        with self.assertLogs("bot_app.commands.shared", level="INFO") as logs:
            log_command(ctx)
        self.assertIn("username=Player#NA1", logs.output[0])
        self.assertIn("position=3", logs.output[0])
        self.assertIn("champion=Ahri", logs.output[0])


class LatestMatchTests(unittest.IsolatedAsyncioTestCase):
    async def test_latest_game_or_a_reply(self) -> None:
        """One helper serves every command that shows a player's latest game."""
        target = Target("p", "NA1", "P#NA1")
        client = Mock(match_ids=Mock(return_value=["NA1_3"]), tft_match_ids=Mock(return_value=[]))
        with patch("bot_app.commands.shared.get_client", return_value=client):
            ctx = SimpleNamespace(respond=AsyncMock())
            self.assertEqual(await latest_match_id_or_reply(ctx, target), "NA1_3")
            client.match_ids.assert_called_once_with("p", "NA1", count=1)
            ctx.respond.assert_not_awaited()
            self.assertIsNone(await latest_match_id_or_reply(ctx, target, tft=True, missing="None yet."))
            self.assertEqual(ctx.respond.await_args.kwargs["embed"].description, "None yet.")

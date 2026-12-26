"""Every offered platform must produce usable request hosts."""

import unittest
from unittest.mock import Mock, patch

from bot_app.account_registry import RegistryError, track_account
from bot_app.account_types import register_companion
from bot_app.riot import RiotUnavailableError
from bot_app.routing import (
    SERVERS,
    account_route,
    match_route,
    not_found_text,
    opgg_url,
    platform,
    split_riot_id,
)

_ACCOUNT_ROUTES = {"americas", "asia", "europe"}
_MATCH_ROUTES = {"americas", "asia", "europe", "sea"}


class RoutingTests(unittest.TestCase):
    def test_every_offered_server_routes(self) -> None:
        """Verify that every offered server routes."""
        for code in SERVERS:
            with self.subTest(server=code):
                self.assertIn(account_route(code), _ACCOUNT_ROUTES)
                self.assertIn(match_route(code), _MATCH_ROUTES)

    def test_account_add_failures_use_the_shared_wording(self) -> None:
        """Tracked accounts and companions both name the Riot ID and servers tried."""
        client = Mock()
        client.puuid.return_value = None
        with (
            patch("bot_app.account_registry.get_client", return_value=client),
            patch("bot_app.account_types.get_client", return_value=client),
        ):
            for add in (
                lambda: track_account("1", "blytea", "abc", "NA1"),
                lambda: register_companion("1", "blytea", "abc", "teammate"),
            ):
                with self.assertRaises(RegistryError) as caught:
                    add()
                self.assertEqual(str(caught.exception), not_found_text("blytea", "abc", "NA1"))

    def test_account_add_reports_riot_trouble_instead(self) -> None:
        """An outage while adding an account is not a missing player."""
        client = Mock()
        client.puuid.side_effect = RiotUnavailableError()
        with (
            patch("bot_app.account_registry.get_client", return_value=client),
            patch("bot_app.account_types.get_client", return_value=client),
        ):
            with self.assertRaises(RiotUnavailableError):
                track_account("1", "blytea", "abc", "NA1")
            with self.assertRaises(RiotUnavailableError):
                register_companion("1", "blytea", "abc", "teammate")

    def test_routing_is_case_insensitive(self) -> None:
        """Verify that routing is case insensitive."""
        self.assertEqual(account_route("na1"), "americas")
        self.assertEqual(match_route("oc1"), "sea")

    def test_unknown_platform_returns_none(self) -> None:
        """Verify that unknown platform returns none."""
        self.assertIsNone(platform("ZZ9"))
        self.assertIsNone(account_route("ZZ9"))
        self.assertIsNone(match_route(None))

    def test_opgg_url_escapes_names(self) -> None:
        """Verify that opgg url escapes names."""
        self.assertEqual(
            opgg_url("NA1", "Some Name#NA1"),
            "https://op.gg/lol/summoners/na/Some%20Name-NA1?hl=en_US",
        )

    def test_opgg_url_absent_for_unsupported_platform_or_malformed_id(self) -> None:
        """Verify that opgg url absent for unsupported platform or malformed id."""
        self.assertIsNone(opgg_url("PBE1", "Name#TAG"))
        self.assertIsNone(opgg_url("NA1", "no-hash-here"))

    def test_split_riot_id_prefers_an_explicit_tag(self) -> None:
        """Verify that split riot id prefers an explicit tag."""
        self.assertEqual(split_riot_id("Name#EUW", None), ("Name", "EUW"))
        self.assertEqual(split_riot_id("Name#EUW", "NA1"), ("Name#EUW", "NA1"))
        self.assertEqual(split_riot_id("Name", None), ("Name", None))


if __name__ == "__main__":
    unittest.main()

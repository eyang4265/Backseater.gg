"""Riot match endpoint integration with the injected cache."""

import unittest
from unittest.mock import Mock

from bot_app.riot import RiotClient


class RiotMatchCacheTests(unittest.TestCase):
    def _client(self, cache):
        """Handle client."""
        client = object.__new__(RiotClient)
        client._match_cache = cache
        client._get = Mock(return_value={"info": {"gameEndTimestamp": 1}})
        return client

    def test_cache_hit_skips_http(self) -> None:
        """Verify that cache hit skips http."""
        cache = Mock()
        cache.get.return_value = {"cached": True}
        client = self._client(cache)
        self.assertEqual(client.match("NA1_1", "NA1"), {"cached": True})
        client._get.assert_not_called()

    def test_cache_miss_fetches_and_stores(self) -> None:
        """Verify that cache miss fetches and stores."""
        cache = Mock()
        cache.get.return_value = None
        client = self._client(cache)
        payload = client.match("NA1_1", "NA1")
        client._get.assert_called_once()
        cache.put.assert_called_once_with("NA1_1", "NA1", payload)

    def test_match_ids_cannot_change_the_request_path(self) -> None:
        """Every character of an ID stays inside its own path segment."""
        client = self._client(None)
        client._timeline_cache = Mock(get_or_set=lambda _key, fetch: fetch())
        client._require_tft_api_key = Mock(return_value="test")
        for match_id, sent in (
            ("NA1_1", "NA1_1"), ("NA1_1#a", "NA1_1%23a"), ("NA1_1?x", "NA1_1%3Fx"),
            ("../NA1_1", "..%2FNA1_1"), ("NA1_1%23a", "NA1_1%2523a"),
        ):
            with self.subTest(match_id=match_id):
                client.match(match_id, "NA1")
                self.assertEqual(client._get.call_args.args[1], f"/lol/match/v5/matches/{sent}")
                client.match_timeline(match_id, "NA1")
                self.assertEqual(client._get.call_args.args[1], f"/lol/match/v5/matches/{sent}/timeline")
                client.tft_match(match_id, "NA1")
                self.assertEqual(client._get.call_args.args[1], f"/tft/match/v1/matches/{sent}")

    def test_disabled_cache_bypasses_cache_operations(self) -> None:
        """Verify that disabled cache bypasses cache operations."""
        client = self._client(None)
        self.assertEqual(
            client.match("NA1_1", "NA1"), {"info": {"gameEndTimestamp": 1}}
        )
        client._get.assert_called_once()

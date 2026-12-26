"""Shared network-free test helpers."""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import DEFAULT, patch

_STATE_MODULES = ("state_files", "store_accounts", "store_tracker", "store_live", "store")
_RENDER_MODULES = ("render_text", "render_details", "render_lookups", "render")


class patch_all:
    """Patch one name in every module that looks it up, with one shared mock."""

    def __init__(self, name, modules, new=DEFAULT, **options):
        """Prepare the patch without applying it."""
        self._targets = [f"bot_app.{module}.{name}" for module in modules]
        self._new, self._options, self._stack = new, options, None
        self.new, self.attribute_name = new, None  # Read by ``patch`` decorators.

    def __call__(self, function):
        """Decorate a test the way ``patch`` does, keeping its argument order."""
        decorated = patch(self._targets[0], self._new, **self._options)(function)
        decorated.patchings[-1] = self
        return decorated

    def __enter__(self):
        """Apply every patch and return the shared replacement."""
        with ExitStack() as stack:
            shared = stack.enter_context(patch(self._targets[0], self._new, **self._options))
            for target in self._targets[1:]:
                stack.enter_context(patch(target, shared))
            self._stack = stack.pop_all()
        return shared

    def __exit__(self, *error):
        """Undo every patch."""
        return self._stack.__exit__(*error)

    def start(self):
        """Apply the patches until ``stop``."""
        return self.__enter__()

    def stop(self):
        """Undo patches applied by ``start``."""
        self.__exit__(None, None, None)


def patch_render(name, **options):
    """Patch a name wherever the embed-column modules look it up."""
    root = name.split(".")[0]
    users = [m for m in _RENDER_MODULES if hasattr(import_module(f"bot_app.{m}"), root)]
    if root != name:
        return patch(f"bot_app.{users[0]}.{name}", **options)
    return patch_all(name, users, **options)


@contextmanager
def temporary_state():
    """Handle state."""
    with TemporaryDirectory() as directory, ExitStack() as stack:
        root = Path(directory)
        for name, filename in {
            "DATA_PATH": "data.json",
            "TFT_DATA_PATH": "tft_data.json",
            "PARTYMATE_DATA_PATH": "partymates.json",
            "TEAMMATE_DATA_PATH": "teammates.json",
            "TRACKER_STATE_PATH": "tracker.json",
            "PROCESSED_MATCH_IDS_PATH": "processed_matches.json",
            "TFT_TRACKER_STATE_PATH": "tft_tracker.json",
            "LIVE_GAME_STATE_PATH": "live.json",
            "LIVE_GAME_MESSAGE_PATH": "live_messages.json",
            "LIVE_GAME_SNAPSHOT_PATH": "live_snapshots.json",
            "TFT_LIVE_GAME_STATE_PATH": "tft_live.json",
            "GUILD_STATE_PATH": "guilds.json",
        }.items():
            users = [m for m in _STATE_MODULES if hasattr(import_module(f"bot_app.{m}"), name)]
            stack.enter_context(patch_all(name, users, root / filename))
        stack.enter_context(patch("bot_app.deliveries.PATH", root / "deliveries.sqlite"))
        stack.enter_context(patch("bot_app.catch_up.PATH", root / "quiet_catch_up.json"))
        stack.enter_context(patch("bot_app.catch_up.MISSED_PATH", root / "missed_games.json"))
        stack.enter_context(patch("bot_app.daily_summary.STATE_PATH", root / "daily_summary.json"))
        stack.enter_context(patch("bot_app.channel_preferences.STATE_PATH", root / "announcement_preferences.json"))
        stack.enter_context(patch("bot_app.worlds_routing.STATE_PATH", root / "worlds_channels.json"))
        yield root

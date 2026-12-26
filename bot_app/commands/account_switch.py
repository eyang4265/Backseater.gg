"""The dropdown that redraws a player post for another of the same person's accounts.

Each command registers a renderer that builds its reply for any target. The
dropdown appears only when the person has more than one account, and calls that
renderer again with the settings the command was run with. A command may also
register a combined renderer, which adds an "All Accounts" entry.

``/match`` and ``/live-game`` share their posts with the automatic announcements, whose
views in ``announce_views`` have their own copy of the control and their own saved
record. Their renderers return such a post with a ``remember`` entry, an async function
that saves it. Only their "no game" replies use the dropdown here.

A command can add its own menus with ``renders(menus=…)``; see ``SettingMenu``.

A view with controls that are saved under their own kind sets ``saved_kind`` and
``account_switch``; its record then holds what these dropdowns need too.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import asdict, dataclass
from typing import Any

import discord

from ..account_labels import COMBINED_LABEL, account_options
from ..announcement_models import AccountSwitch
from ..post_records import PostView
from ..render import make_embed
from ..riot import RiotAPIError
from ..store import Account, accounts_of, load_accounts, load_embed_button_state
from .shared import Target, account_target, is_discord_mention, remember_view_state

LOGGER = logging.getLogger(__name__)

VIEW_KIND = "account_switch"
CONTROL_ID = "account:switch"
SETTING_PREFIX = "account:set:"
# The "All Accounts" entry's value is this plus the PUUID of one of the accounts.
COMBINED_PREFIX = "all:"

Reply = dict[str, Any]
_RENDERERS: dict[str, Callable[..., Awaitable[Reply]]] = {}
_COMBINED: dict[str, Callable[..., Awaitable[Reply]]] = {}
_MENUS: dict[str, Sequence["SettingMenu"]] = {}
_PREPARE: dict[str, Callable[..., Awaitable["dict[str, Any] | None"]]] = {}


@dataclass(frozen=True)
class SettingMenu:
    """A dropdown that changes one saved setting and redraws the same account.

    ``choices`` maps up to 25 labels to JSON values of ``setting``, which must be one of
    the command's settings. The label is what a post stores, so a renamed label stops
    working on older posts.
    """

    setting: str
    placeholder: str
    choices: dict[str, Any]


def renders(
    command: str, *, combined: Callable[..., Awaitable[Reply]] | None = None,
    prepare: Callable[..., Awaitable["dict[str, Any] | None"]] | None = None,
    menus: Sequence[SettingMenu] = (),
) -> Callable:
    """Register ``async render(target, **settings)`` as what draws ``command``.

    ``combined`` is ``async render(targets, **settings)``, which draws all of one
    person's accounts together, main first. It adds the "All Accounts" entry.
    ``prepare`` is ``async prepare(interaction, target, settings)``, which runs before
    a post changes to ``target``. It returns the settings to draw with, or None after
    telling the reader privately why the post stays as it is.
    ``menus`` appear above the account dropdown on every reply, also for a person with
    one account, unless the renderer returns ``"menus": False``.
    """
    if menus:
        _MENUS[command] = menus
    if prepare is not None:
        _PREPARE[command] = prepare
    if combined is not None:
        _COMBINED[command] = combined

    def register(function: Callable[..., Awaitable[Reply]]) -> Callable[..., Awaitable[Reply]]:
        _RENDERERS[command] = function
        return function
    return register


def switch_choices(puuid: str) -> list[Account]:
    """The accounts a post about this one can switch to; empty unless there are several."""
    accounts = load_accounts()
    current = next((item for item in accounts.values() if item.puuid == puuid), None)
    linked = accounts_of(accounts, current.owner) if current else []
    return linked if len(linked) > 1 else []


def announcement_switch(puuid: str, recent_game: int = 0) -> AccountSwitch | None:
    """Name the accounts for an announcement's own dropdown; None unless there are several."""
    accounts = switch_choices(puuid)
    if not accounts:
        return None
    return AccountSwitch(
        puuid, recent_game, tuple((item.puuid, item.riot_id, item.main) for item in accounts)
    )


def switch_target(puuid: str) -> Target | None:
    """The account picked in a dropdown, while it is still tracked."""
    account = next((item for item in load_accounts().values() if item.puuid == puuid), None)
    return account_target(account) if account else None


def linked_targets(puuid: str) -> list[Target]:
    """Every account of this one's owner, main first; empty unless there are several.

    Only the main has its icon, since a combined post shows one.
    """
    return [
        account_target(account, include_icon=index == 0)
        for index, account in enumerate(switch_choices(puuid))
    ]


async def targets_to_show(
    target: Target, *, username: str | None
) -> list[Target]:
    """What a command with a combined renderer opens on.

    That is all of a person's accounts, unless a Riot ID picked the one in
    ``target``.
    """
    if username and not is_discord_mention(username):
        return [target]
    return await asyncio.to_thread(linked_targets, target.puuid) or [target]


def _chosen_targets(choice: str) -> list[Target]:
    """What a dropdown value stands for: one account, all of them, or nothing any more."""
    if choice.startswith(COMBINED_PREFIX):
        choice = choice[len(COMBINED_PREFIX):]
        targets = linked_targets(choice)
        if targets:
            return targets
    target = switch_target(choice)
    return [target] if target else []


def _accepted(render: Callable[..., Any], settings: dict[str, Any]) -> dict[str, Any]:
    """Drop saved settings whose option was removed after the post was made."""
    parameters = inspect.signature(render).parameters
    if any(item.kind is inspect.Parameter.VAR_KEYWORD for item in parameters.values()):
        return settings
    return {name: value for name, value in settings.items() if name in parameters}


async def draw_reply(command: str, targets: list[Target], settings: dict[str, Any]) -> Reply:
    """Draw a command for one account, or for several added together."""
    several = len(targets) > 1
    render = _COMBINED[command] if several else _RENDERERS[command]
    return await render(targets if several else targets[0], **_accepted(render, settings))


async def send_player_reply(
    ctx: Any, command: str, target: Target, reply: Reply, settings: dict[str, Any],
    *, combined: bool = False, message: Any = None,
) -> None:
    """Send a command's reply, with the dropdown when the player has other accounts.

    ``combined`` says that the reply shows all of them. ``settings`` must be plain
    JSON values; the dropdown still works after a restart because they are saved
    with the post. ``message`` is a progress post to turn into the reply.
    """
    remember = reply.pop("remember", None)
    if remember is None:
        await _add_controls(reply, command, settings, target, combined)
    if message is None:
        message = await ctx.respond(**reply)
    else:
        await message.edit(**reply)
    _attach(reply, message)
    if remember is None:
        await _remember(message, reply, command, settings, target, combined)
    elif message is not None:
        await remember(message)


def _record(command: str, settings: dict[str, Any], target: Target, combined: bool) -> dict[str, Any]:
    """What the dropdowns need to draw the post again."""
    return {"command": command, "settings": settings, "target": asdict(target), "combined": combined}


async def _controls(record: dict[str, Any]) -> list[discord.ui.Select]:
    """The command's menus, then the account dropdown if the person has several accounts."""
    target = Target(**record["target"])
    items: list[discord.ui.Select] = [
        SettingSelect(menu, record) for menu in _MENUS.get(record["command"], ())
    ]
    accounts = await asyncio.to_thread(switch_choices, target.puuid)
    if accounts:
        items.append(AccountSelect(
            record["command"], record["settings"], accounts,
            None if record["combined"] else target.puuid,
        ))
    return items


async def _add_controls(
    reply: Reply, command: str, settings: dict[str, Any], target: Target, combined: bool
) -> None:
    """Put the dropdowns below the reply's own controls."""
    menus = reply.pop("menus", True)
    record = _record(command, settings, target, combined)
    items = [item for item in await _controls(record) if menus or not isinstance(item, SettingSelect)]
    if not items:
        return
    view = reply.setdefault("view", PostView(timeout=None))
    for item in items:
        view.add_item(item)
    if hasattr(view, "saved_kind"):
        view.account_switch = record


async def _remember(
    message: Any, reply: Reply, command: str, settings: dict[str, Any], target: Target, combined: bool
) -> None:
    """Save what the post's controls need after a restart."""
    view = reply.get("view")
    if hasattr(view, "saved_kind"):
        await remember_view_state(message, view.saved_kind, view.state())
    elif view is not None and any(_is_ours(item) for item in view.children):
        await remember_view_state(message, VIEW_KIND, _record(command, settings, target, combined))


def _is_ours(item: Any) -> bool:
    """Whether a control is one of the dropdowns added here."""
    return isinstance(item, (AccountSelect, SettingSelect))


async def refresh_switch(view: Any) -> None:
    """Put up-to-date dropdowns on a view with its own saved record, before a redraw.

    Its other controls call this, since a restored or rebuilt view has none.
    """
    if not view.account_switch:
        return
    for item in [item for item in view.children if _is_ours(item)]:
        view.remove_item(item)
    for item in await _controls(view.account_switch):
        view.add_item(item)


def _attach(reply: Reply, message: Any) -> None:
    """Tell a paginator which post to update when it times out."""
    if reply.get("view") is not None:
        reply["view"].message = message


async def _switch(
    interaction: discord.Interaction, command: str, settings: dict[str, Any], choice: str,
    old_view: Any = None,
) -> None:
    """Redraw the post for another account entry after the click was acknowledged."""
    targets = await asyncio.to_thread(_chosen_targets, choice)
    if not targets:
        await interaction.followup.send("That account is no longer linked.", ephemeral=True)
        return
    await _redraw(interaction, command, settings, targets, old_view)


async def _change_setting(
    interaction: discord.Interaction, record: dict[str, Any], setting: str, label: str,
    old_view: Any = None,
) -> None:
    """Redraw the post for the same account with one setting changed, after acknowledging."""
    menu = next((m for m in _MENUS.get(record["command"], ()) if m.setting == setting), None)
    if menu is None or label not in menu.choices:
        await interaction.followup.send("That choice is no longer offered.", ephemeral=True)
        return
    target = Target(**record["target"])
    targets = await asyncio.to_thread(linked_targets, target.puuid) if record["combined"] else []
    settings = {**record["settings"], setting: menu.choices[label]}
    await _redraw(interaction, record["command"], settings, targets or [target], old_view)


async def _redraw(
    interaction: discord.Interaction, command: str, settings: dict[str, Any],
    targets: list[Target], old_view: Any,
) -> None:
    """Draw the post again, or say privately why it stays as it is."""
    prepare = _PREPARE.get(command)
    if prepare is not None:
        settings = await prepare(interaction, targets[0], settings)
        if settings is None:
            return
    try:
        reply = await draw_reply(command, targets, settings)
    except RiotAPIError as error:
        LOGGER.info("Could not switch a /%s post: %s", command, error)
        await interaction.followup.send(
            embed=make_embed(f"Could not load that account: {error}"), ephemeral=True
        )
        return
    remember = reply.pop("remember", None)
    combined = len(targets) > 1
    if remember is None:
        await _add_controls(reply, command, settings, targets[0], combined)
    if old_view is not None:
        old_view.stop()  # Its timeout must not redraw the previous account's pages.
    reply.setdefault("view", None)
    # Pycord drops an empty ``attachments`` list here, but not from a message edit. Without
    # a new file, the post's old one, such as a chart, would otherwise show as a loose
    # attachment.
    has_file = reply.get("file") or reply.get("files")
    # A command that prepares may take longer than the 15 minutes a click's own reply lasts.
    by_click = has_file and prepare is None
    edit = interaction.edit_original_response if by_click else interaction.message.edit
    await edit(**reply, attachments=[])
    _attach(reply, interaction.message)
    if remember is None:
        await _remember(interaction.message, reply, command, settings, targets[0], combined)
    else:
        await remember(interaction.message)


class AccountSelect(discord.ui.Select):
    """Choose which of one person's accounts a post shows."""

    def __init__(
        self, command: str, settings: dict[str, Any], accounts: list[Account],
        shown: str | None,
    ) -> None:
        """Remember what to draw again."""
        rows = [(account.puuid, account.riot_id, account.main) for account in accounts]
        options = account_options(rows, shown or "")
        if command in _COMBINED:
            options.insert(0, discord.SelectOption(
                label=COMBINED_LABEL, value=f"{COMBINED_PREFIX}{accounts[0].puuid}",
                default=shown is None,
            ))
        super().__init__(placeholder="Account", custom_id=CONTROL_ID, options=options)
        self._command = command
        self._settings = settings

    async def callback(self, interaction: discord.Interaction) -> None:
        """Acknowledge first, then redraw."""
        choice = self.values[0]
        await interaction.response.defer()
        await _switch(interaction, self._command, self._settings, choice, self.view)


class SettingSelect(discord.ui.Select):
    """Change one setting of a post and keep its account."""

    def __init__(self, menu: SettingMenu, record: dict[str, Any]) -> None:
        """Offer the menu's choices, with the current one selected."""
        current = record["settings"].get(menu.setting)
        super().__init__(
            placeholder=menu.placeholder, custom_id=f"{SETTING_PREFIX}{menu.setting}",
            options=[discord.SelectOption(label=label, value=label, default=value == current)
                     for label, value in menu.choices.items()],
        )
        self._setting = menu.setting
        self._record = record

    async def callback(self, interaction: discord.Interaction) -> None:
        """Acknowledge first, then redraw."""
        choice = self.values[0]
        await interaction.response.defer()
        await _change_setting(interaction, self._record, self._setting, choice, self.view)


class _SavedSelect(discord.ui.Select):
    """Answer one dropdown on posts whose own view is gone, from their saved record."""

    def __init__(self, custom_id: str) -> None:
        """Discord shows the options stored on the post, so these are unused."""
        super().__init__(custom_id=custom_id, options=[discord.SelectOption(label="Account")])

    async def callback(self, interaction: discord.Interaction) -> None:
        """Acknowledge first, then load the record and redraw."""
        # This object is shared by all posts, so another click may replace self.values.
        choice = interaction.data["values"][0]
        await interaction.response.defer()
        state = await asyncio.to_thread(load_embed_button_state, interaction.message.id)
        record = state.get("payload", {}) if state else {}
        if state and state.get("kind") != VIEW_KIND:
            record = record.get("account_switch") or {}
        if record.get("command") not in _RENDERERS:
            await interaction.followup.send("This post's saved data is unavailable.", ephemeral=True)
        elif self.custom_id == CONTROL_ID:
            await _switch(interaction, record["command"], record.get("settings", {}), choice)
        else:
            await _change_setting(
                interaction, record, self.custom_id[len(SETTING_PREFIX):], choice)


def register_account_switch(bot: Any) -> int:
    """Keep the dropdowns working on posts from before a restart."""
    settings = {menu.setting for menus in _MENUS.values() for menu in menus}
    for custom_id in (CONTROL_ID, *(f"{SETTING_PREFIX}{name}" for name in sorted(settings))):
        view = PostView(timeout=None)
        view.add_item(_SavedSelect(custom_id))
        bot.add_view(view)
    return 1 + len(settings)

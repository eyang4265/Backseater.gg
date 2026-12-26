"""Everything ``/help`` and ``/commands`` do: the two are one command under two names."""

from __future__ import annotations

import logging

import discord

from ..post_records import PostView
from ..render import make_embed
from .command_directory import _chunks, build_game_command_directory
from .info.commands import _COMMAND_LOOKUP, _entry_details
from .shared import GUILD_IDS

LOGGER = logging.getLogger(__name__)


class HelpView(PostView):
    """League and TFT buttons that work on any ``/help`` post under 24 hours old.

    The button IDs alone say what to show, so no per-post record is saved.
    """

    def __init__(self, bot: discord.Bot, *, tft: bool = False) -> None:
        """Highlight the button of the game being shown."""
        super().__init__(timeout=None)
        self.bot = bot
        for label, is_tft in (("League", False), ("TFT", True)):
            button = discord.ui.Button(
                label=label,
                style=(
                    discord.ButtonStyle.primary if is_tft is tft
                    else discord.ButtonStyle.secondary
                ),
                custom_id=f"help:{label.lower()}",
            )

            async def switch(interaction: discord.Interaction, chosen: bool = is_tft) -> None:
                """Answer the click with the chosen directory, built from memory."""
                await interaction.response.edit_message(
                    embed=build_game_command_directory(self.bot, tft=chosen),
                    view=HelpView(self.bot, tft=chosen),
                )

            button.callback = switch
            self.add_item(button)


def register_help_view(bot: discord.Bot) -> int:
    """Handle the buttons of ``/help`` posts sent before this start."""
    bot.add_view(HelpView(bot))
    return 1


async def _autocomplete_command(ctx: discord.AutocompleteContext) -> list[str]:
    """Suggest known command names for the ``command`` option."""
    typed = ctx.value.lstrip("/").lower() if ctx.value else ""
    return [name for name in _COMMAND_LOOKUP if name.startswith(typed)][:25]


def _find_slash_command(
    bot: discord.Bot, name: str
) -> discord.SlashCommand | discord.SlashCommandGroup | None:
    """Look up the live registered command, so option details can never drift."""
    for application_command in bot.application_commands:
        if (
            isinstance(
                application_command, (discord.SlashCommand, discord.SlashCommandGroup)
            )
            and application_command.qualified_name == name
        ):
            return application_command
    return None


def _options_text(
    command: discord.SlashCommand | discord.SlashCommandGroup
) -> str | None:
    """Describe each option's purpose and whether it is required, per subcommand."""
    if isinstance(command, discord.SlashCommandGroup):
        return "\n".join(
            f"**`/{subcommand.qualified_name}`**\n{_options_text(subcommand) or 'No options.'}"
            for subcommand in command.subcommands
        )
    lines = []
    for option in command.options:
        if "(owner only)" in option.description:
            continue  # It still works for the owner; the public guide leaves it out.
        requirement = "required" if option.required else "optional"
        lines.append(f"`{option.name}` ({requirement}) — {option.description}")
    return "\n".join(lines) if lines else None


def _add_lines(embed: discord.Embed, name: str, text: str) -> None:
    """Add text as one field, or more when a command group's guide is too long for one."""
    for index, chunk in enumerate(_chunks(text.split("\n"))):
        embed.add_field(name=name if index == 0 else f"{name} (continued)", value=chunk, inline=False)


async def send_help(
    bot: discord.Bot, ctx: discord.ApplicationContext, command: str | None
) -> None:
    """Open the League directory with game buttons, or one command's guide."""
    if not command:
        await ctx.respond(
            embed=build_game_command_directory(bot, tft=False),
            view=HelpView(bot),
        )
        return
    # A subcommand such as "channel set" is explained by its parent's guide.
    name = command.lstrip("/").lower().partition(" ")[0]
    entry = _COMMAND_LOOKUP.get(name)
    if entry is None:
        LOGGER.debug("Help requested for unknown command %s", name)
        await ctx.respond(
            f"Unknown command `/{name}`. Use `/help` to see everything available.",
            ephemeral=True,
        )
        return
    purpose, usage = _entry_details(entry)
    embed = make_embed(purpose, title=f"/{name}")
    if usage:
        _add_lines(embed, "Usage", usage)
    slash_command = _find_slash_command(bot, name)
    options_text = _options_text(slash_command) if slash_command else None
    if options_text:
        _add_lines(embed, "Options", options_text)
    LOGGER.info("Sent focused help for /%s", name)
    await ctx.respond(embed=embed)


def help_command(name: str):
    """Declare a slash command called ``name`` with the shared option and permissions."""
    def declare(callback):
        """Apply the registration both names use."""
        callback = discord.option(
            "command",
            str,
            description="Command to explain (leave blank to browse all commands)",
            required=False,
            autocomplete=_autocomplete_command,
        )(callback)
        return discord.slash_command(
            name=name, guild_ids=GUILD_IDS, description="Browse commands or get help with one"
        )(callback)

    return declare

# `/help` and `/commands`

`/commands` is the same command under another name: same option, output, and buttons.

Lists the bot's public slash commands by topic, or explains one command.

Usage: `/help [command]` or `/commands [command]`

- With no options it opens on the League and general commands. The **League** and
  **TFT** buttons switch lists, and the current one is highlighted. Anyone can use
  them, and they work for 24 hours, including after a bot restart.
- `command` shows one command's purpose, usage, and options. Names are suggested
  as you type.

Owner-only and disabled commands are left out.

Descriptions come from registered commands. New commands appear under Other until categorized.

Player lookups accept a Riot ID pasted with the tag on a new line. For example,
pasting `The Honored One` followed by `#NA11` resolves as `The Honored One#NA11`.

League lookups also accept a name without a tag. `blytea` finds the tracked account
`BlyTea#Tea`; if several share the name, a main comes before alts. A name with no
tracked account is tried as `Name#NA1`.

Results and status messages are concise; explanations remain in command help.

# `/channel`

Choose where this server's automatic announcements go, or turn them off. Both
subcommands require **Manage Server** and reply privately. The bot's owner can use
them in any server without that permission.

## `/channel set`

Set or re-enable an announcement destination.

**Usage:** `/channel set [channel] [type]`

- `channel`: defaults to the channel where you invoke the command.
- `type`: **Tracked Players**, the default and only choice.

Tracked Players includes automatic League/TFT player match/live-game posts and
player daily recaps.

## `/channel remove`

Disable automatic announcements in this server.

**Usage:** `/channel remove [type]`

- `type`: **Tracked Players**, the default and only choice.

This disables automatic player match/live-game posts and daily recaps, and also
blocks default fallback posts. It persists across restarts and leaves other
servers unaffected. Existing messages and manual commands remain available.

Re-enable with `/channel set [channel]`.

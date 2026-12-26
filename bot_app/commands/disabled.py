"""The one list of slash commands that are switched off.

Registration, the public help, and the owner's ``/owner disabled`` all read it. Delete
a line to turn that command back on; its code, saved data, and guide are all still in place.
The groups are the headings of ``/owner disabled``.
"""

# The one place that names the command grouping the champion reports. Each report is
# a subcommand of it and is switched on by deleting its own line below.
PLAYER_GROUP = "player"

DISABLED_GROUPS = {
    # The automatic Worlds posts are switched off separately, in main.py.
    "Worlds": frozenset({
        "worlds",
        "stats",
        "bracket",
        "set-worlds-channel",
    }),
    # Match and champion statistics
    "Other": frozenset({
        "match-stats",
        "lane-compare",
        "jungle-lanes",
        "group-champs",
    }),
}

DISABLED_COMMANDS = frozenset().union(*DISABLED_GROUPS.values())

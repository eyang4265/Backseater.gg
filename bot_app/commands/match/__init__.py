"""Match-analysis command group."""

from .match import MatchStatsCommands, setup as setup_match
from .jungle_lanes import JungleProximityCommands, setup as setup_jungle_lanes
from .lane_compare import LaningCommands, setup as setup_lane_compare
from .match_stats import MatchCommands, setup as setup_match_stats

__all__ = [
    "JungleProximityCommands",
    "LaningCommands",
    "MatchCommands",
    "MatchStatsCommands",
    "setup_jungle_lanes",
    "setup_lane_compare",
    "setup_match",
    "setup_match_stats",
]

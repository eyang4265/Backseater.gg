"""Shared chart colours, map geometry, and the optional matplotlib import."""

from __future__ import annotations

import logging
import io
import threading

from . import ddragon

LOGGER = logging.getLogger(__name__)

try:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.patheffects as path_effects
    import matplotlib.pyplot as plt
    import matplotlib.dates as mdates
    from matplotlib.colors import PowerNorm
    from matplotlib.lines import Line2D
    from matplotlib.ticker import MaxNLocator

    MATPLOTLIB_AVAILABLE = True
except ImportError:
    MATPLOTLIB_AVAILABLE = False
    LOGGER.warning("matplotlib is unavailable; chart rendering is disabled")

_chart_lock = threading.RLock()


def _draw_map_background(axes, map_id: int, bounds: tuple[int, int, int, int]) -> None:
    """Lay the minimap art under the plot, or leave a flat panel if it's missing."""
    art = ddragon.map_image(map_id)
    if art is None:
        return
    left, bottom, right, top = bounds
    try:
        image = plt.imread(io.BytesIO(art), format="png")
    except (ValueError, OSError) as error:
        LOGGER.warning("Could not decode map %s art: %s", map_id, error)
        return

    axes.imshow(image, extent=(left, right, bottom, top), origin="upper", zorder=1)

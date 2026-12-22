"""MCP tool for Polarization Index — zone time distribution analysis."""

from data.polarization_service import get_polarization_multi_window
from mcp_server.app import mcp
from mcp_server.context import get_current_user_id
from tasks.dto import local_today


@mcp.tool()
async def get_polarization_index(
    sport: str = "run",
    days: int = 28,
) -> dict:
    """Returns Polarization Index across multiple windows (7d, 14d, 28d, 56d).

    Each window shows Low/Mid/High zone distribution and pattern classification.
    Trend signals detect gray-zone drift, taper, deload, and a high share of intense work.

    Each window also carries `polarization_index` (Treff 2019, PI>2 = polarized),
    `target` (three independent limits by sport + race phase: easy ~low_pct_target with
    5 points tolerance, Z2 ≤ mid_pct_max, hard ≤ high_pct_max; never add them up), and
    `delta` with a `verdict` (on_target or the main broken limit) for a PROACTIVE nudge.

    Args:
        sport: "run" or "ride" (swim excluded — zone mapping unreliable without power)
        days: primary window to highlight (7, 14, 28, or 56). All windows are returned.

    Patterns: polarized (optimal), pyramidal (acceptable), threshold (gray zone risk),
    too_easy (not enough stimulus), too_hard (high share of intense work).
    """
    user_id = get_current_user_id()
    windows, signals = await get_polarization_multi_window(user_id, sport, local_today())

    primary = windows.get(days, windows[28])

    return {
        "sport": sport,
        "primary_window": days,
        **primary,
        "windows": {str(d): w for d, w in windows.items()},
        "signals": signals,
    }

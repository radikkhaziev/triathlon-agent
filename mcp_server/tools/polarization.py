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
    Trend signals detect gray-zone drift, taper, deload, and overtraining risk.

    Each window also carries `polarization_index` (Treff 2019, PI>2 = polarized),
    a `target` band (easy/Z2/hard goal, auto-calibrated to sport + race-phase), and
    `delta` (gaps vs target with a `verdict`: on_target / too_much_z2 / too_little_easy
    / too_much_hard). Use target+delta for a PROACTIVE nudge, signals for reactive drift.

    Args:
        sport: "run" or "ride" (swim excluded — zone mapping unreliable without power)
        days: primary window to highlight (7, 14, 28, or 56). All windows are returned.

    Patterns: polarized (optimal), pyramidal (acceptable), threshold (gray zone risk),
    too_easy (not enough stimulus), too_hard (overtraining risk).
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

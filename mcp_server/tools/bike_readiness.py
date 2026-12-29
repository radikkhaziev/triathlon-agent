"""MCP tool — `get_bike_readiness`. Shares `data/bike_readiness_service.py` with `GET /api/bike-readiness`."""

from data.bike_readiness import BIKE_TARGETS, DEFAULT_DISTANCE
from data.bike_readiness_service import load_bike_readiness, to_tool_payload
from mcp_server.app import mcp
from mcp_server.context import get_current_user_id
from mcp_server.sentry import sentry_tool
from tasks.dto import local_today


@mcp.tool()
@sentry_tool
async def get_bike_readiness(distance: str = DEFAULT_DISTANCE) -> dict:
    """Readiness for the bike leg of a TRIATHLON: bike CTL, longest ride, durability, verdict.

    `distance` is `Olympic`, `70.3` (default) or `IM`. Do not use it for pure bike races.
    Targets are table values for a solid age-group athlete; the athlete's own CTL target
    is in `get_goal_progress`. `ef_trend_pct` is context and does not change the verdict.
    """
    if distance not in BIKE_TARGETS:
        return {"error": f"Unknown distance {distance!r}. Use one of: {', '.join(BIKE_TARGETS)}"}
    snapshot = await load_bike_readiness(get_current_user_id(), today=local_today(), weeks=1)
    return to_tool_payload(snapshot, distance)

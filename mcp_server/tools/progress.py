"""MCP tool for the aerobic efficiency trend. The calculation is in `data/progress_service.py`."""

from data.progress_service import compute_efficiency_trend
from mcp_server.app import mcp
from mcp_server.context import get_current_user_id


@mcp.tool()
async def get_efficiency_trend(
    sport: str = "",
    days_back: int = 90,
    group_by: str = "week",
    strict_filter: bool = False,
) -> dict:
    """Get aerobic efficiency trend: EF (bike/run) or pace+SWOLF (swim) over time.

    Args:
        strict_filter: Apply strict decoupling filter (VI, zone adherence, min duration).
    """
    user_id = get_current_user_id()
    return await compute_efficiency_trend(
        user_id=user_id,
        sport=sport,
        days_back=days_back,
        group_by=group_by,
        strict_filter=strict_filter,
    )

"""MCP tool for detailed activity statistics (Phase 2)."""

from data.db import Activity, ActivityDetail, ActivityHrv, AthleteSettings, get_session
from data.utils import (
    format_duration,
    hrv_analysis_status,
    serialize_activity_details,
    serialize_activity_hrv,
    training_load_source,
)
from mcp_server.app import mcp
from mcp_server.context import get_current_user_id
from mcp_server.sentry import sentry_tool


@mcp.tool()
@sentry_tool
async def get_activity_details(activity_id: str) -> dict:
    """Get detailed activity stats: power, HR, pace, zones, intervals, and DFA a1.

    `training_load_source` is what the TSS is based on: power, hr, pace or unknown (edited by hand or no data).
    """
    user_id = get_current_user_id()
    async with get_session() as session:
        activity = await session.get(Activity, activity_id)
        if activity is None or activity.user_id != user_id:
            return {"error": f"Activity {activity_id} not found."}

        detail = await session.get(ActivityDetail, activity_id)
        hrv = await session.get(ActivityHrv, activity_id)

    settings = await AthleteSettings.get(user_id, activity.type) if activity.type else None

    return {
        "activity_id": activity.id,
        "type": activity.type,
        "date": activity.start_date_local,
        "moving_time": activity.moving_time,
        "duration": format_duration(activity.moving_time),
        "icu_training_load": round(activity.icu_training_load, 1) if activity.icu_training_load is not None else None,
        "training_load_source": training_load_source(activity, settings.load_order if settings else None),
        **{name: getattr(activity, name) for name in Activity.LOAD_SOURCE_FIELDS},
        "average_hr": round(activity.average_hr) if activity.average_hr is not None else None,
        "rpe": activity.rpe,
        "details": serialize_activity_details(detail) if detail else None,
        "hrv_status": hrv_analysis_status(activity, hrv),
        "hrv": serialize_activity_hrv(hrv) if hrv and hrv.processing_status == "processed" else None,
    }

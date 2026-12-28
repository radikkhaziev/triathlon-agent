"""MCP tools for completed activities from Intervals.icu."""

from datetime import date, timedelta

from sqlalchemy import select

from data.db import Activity, ActivityHrv, AthleteSettings, get_session
from data.utils import hrv_analysis_status, training_load_source
from mcp_server.app import mcp
from mcp_server.context import get_current_user_id
from tasks.dto import local_today


@mcp.tool()
async def get_activities(target_date: str = "", days_back: int = 7) -> dict:
    """Get completed activities with sport type, training load, duration, and DFA a1 availability.

    No HR, power, pace or intervals here: call `get_activity_details(id)` for each activity you analyze.

    `hrv_status` says why DFA a1 is missing: no_rr_data (no RR intervals in the recording; needs a chest strap
    with HRV recording on), low_quality, too_short (too little RR data), no_fit_file, error (unreadable FIT),
    activity_too_short (< 15 min), unsupported_type (not Ride/Run), not_processed (no result stored).
    `training_load_source` is what the TSS is based on: power, hr, pace or unknown (edited by hand or no data).
    """
    end = date.fromisoformat(target_date) if target_date else local_today()
    start = end - timedelta(days=days_back)

    user_id = get_current_user_id()
    async with get_session() as session:
        query = (
            select(Activity)
            .where(
                Activity.user_id == user_id,
                Activity.start_date_local >= str(start),
                Activity.start_date_local <= str(end),
            )
            .order_by(Activity.start_date_local.desc())
        )
        rows = (await session.execute(query)).scalars().all()

        # Fetch HRV analysis for these activities
        if rows:
            activity_ids = [r.id for r in rows]
            hrv_rows = (
                (await session.execute(select(ActivityHrv).where(ActivityHrv.activity_id.in_(activity_ids))))
                .scalars()
                .all()
            )
            hrv_map = {h.activity_id: h for h in hrv_rows}
        else:
            hrv_map = {}

    if not rows:
        return {"count": 0, "from": str(start), "to": str(end), "activities": []}

    load_orders = {s.sport: s.load_order for s in await AthleteSettings.get_all(user_id)}

    activities = []
    for r in rows:
        duration = None
        if r.moving_time:
            h, m = divmod(r.moving_time // 60, 60)
            duration = f"{h}h {m}m" if h else f"{m}m"

        entry = {
            "id": r.id,
            "date": r.start_date_local,
            "type": r.type,
            "training_load": r.icu_training_load,
            "training_load_source": training_load_source(r, load_orders.get(r.type)),
            "duration": duration,
            "duration_secs": r.moving_time,
            "is_race": bool(r.is_race),
            "sub_type": r.sub_type,
        }

        hrv = hrv_map.get(r.id)
        entry["hrv_status"] = hrv_analysis_status(r, hrv)
        if hrv and hrv.processing_status == "processed":
            entry["has_hrv_analysis"] = True
            entry["dfa_a1_mean"] = hrv.dfa_a1_mean
        else:
            entry["has_hrv_analysis"] = False

        activities.append(entry)

    total_load = sum(a["training_load"] or 0 for a in activities)

    return {
        "count": len(activities),
        "from": str(start),
        "to": str(end),
        "total_training_load": round(total_load, 1),
        "activities": activities,
    }

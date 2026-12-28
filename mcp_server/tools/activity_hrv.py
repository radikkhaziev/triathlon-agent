"""MCP tools for post-activity HRV analysis (DFA alpha 1) — Level 2 pipeline."""

from datetime import timedelta

from sqlalchemy import select

from data.db import Activity, ActivityHrv, get_session
from data.utils import hrv_analysis_status
from mcp_server.app import mcp
from mcp_server.context import get_current_user_id
from tasks.dto import local_today

_SPORT_FILTER = {"bike": "Ride", "run": "Run"}


@mcp.tool()
async def get_activity_hrv(activity_id: str) -> dict:
    """Get DFA a1 analysis: quality, thresholds (HRVT1/HRVT2), Readiness (Ra), Durability (Da)."""
    user_id = get_current_user_id()
    async with get_session() as session:
        activity = await session.get(Activity, activity_id)
        if not activity or activity.user_id != user_id:
            return {"error": f"Activity {activity_id} not found."}
        row = await session.get(ActivityHrv, activity_id)

    if not row:
        return {
            "activity_id": activity_id,
            "date": activity.start_date_local,
            "activity_type": activity.type,
            "hrv_status": hrv_analysis_status(activity, None),
        }

    result = {
        "activity_id": activity_id,
        "date": activity.start_date_local if activity else None,
        "activity_type": row.activity_type,
        "hrv_status": hrv_analysis_status(activity, row),
    }

    if row.processing_status != "processed":
        return result

    result["quality"] = {
        "hrv_quality": row.hrv_quality,
        "artifact_pct": row.artifact_pct,
        "rr_count": row.rr_count,
    }
    result["dfa_a1"] = {
        "mean": row.dfa_a1_mean,
        "warmup": row.dfa_a1_warmup,
    }

    if row.hrvt1_hr:
        result["thresholds"] = {
            "hrvt1_hr": row.hrvt1_hr,
            "hrvt1_power": row.hrvt1_power,
            "hrvt1_pace": row.hrvt1_pace,
            "hrvt2_hr": row.hrvt2_hr,
            "hrvt2_pace": row.hrvt2_pace,
            "hrvt2_power": row.hrvt2_power,
            "r_squared": row.threshold_r_squared,
            "confidence": row.threshold_confidence,
            "hrvt1_confidence": row.hrvt1_confidence,
            "hrvt2_confidence": row.hrvt2_confidence,
        }

    if row.ra_pct is not None:
        result["readiness_ra"] = {
            "ra_pct": row.ra_pct,
            "pa_today": row.pa_today,
            "status": "excellent" if row.ra_pct > 5 else "normal" if row.ra_pct > -5 else "under_recovered",
        }

    if row.da_pct is not None:
        result["durability_da"] = {
            "da_pct": row.da_pct,
            "status": (
                "excellent"
                if row.da_pct > 0
                else "normal" if row.da_pct > -5 else "fatigued" if row.da_pct > -15 else "overreached"
            ),
        }

    return result


@mcp.tool()
async def get_thresholds_history(sport: str = "", days_back: int = 90) -> dict:
    """Get HRVT1/HRVT2 threshold trend over time. Tracks aerobic/anaerobic threshold progression."""
    cutoff = str(local_today() - timedelta(days=days_back))

    user_id = get_current_user_id()
    async with get_session() as session:
        query = (
            select(ActivityHrv, Activity.start_date_local)
            .join(Activity, Activity.id == ActivityHrv.activity_id)
            .where(
                Activity.user_id == user_id,
                Activity.start_date_local >= cutoff,
                ActivityHrv.hrvt1_hr.isnot(None),
            )
            .order_by(Activity.start_date_local.asc())
        )
        if sport.lower() in _SPORT_FILTER:
            query = query.where(ActivityHrv.activity_type == _SPORT_FILTER[sport.lower()])

        result = await session.execute(query)
        rows = result.all()

    if not rows:
        return {
            "count": 0,
            "thresholds": [],
            "message": "No threshold data found. Thresholds require activities with progressive intensity increase.",
        }

    thresholds = []
    for r, activity_date in rows:
        entry = {
            "date": activity_date,
            "activity_id": r.activity_id,
            "activity_type": r.activity_type,
            "hrvt1_hr": r.hrvt1_hr,
            "hrvt2_hr": r.hrvt2_hr,
            "confidence": r.threshold_confidence,
        }
        if r.hrvt1_power:
            entry["hrvt1_power"] = r.hrvt1_power
        if r.hrvt1_pace:
            entry["hrvt1_pace"] = r.hrvt1_pace
        if r.hrvt2_pace:
            entry["hrvt2_pace"] = r.hrvt2_pace
        if r.hrvt2_power:
            entry["hrvt2_power"] = r.hrvt2_power
        thresholds.append(entry)

    return {
        "count": len(thresholds),
        "days_back": days_back,
        "thresholds": thresholds,
    }


@mcp.tool()
async def get_readiness_history(sport: str = "", days_back: int = 30) -> dict:
    """Get Readiness (Ra %) trend over recent activities. Pre-workout fatigue indicator."""
    cutoff = str(local_today() - timedelta(days=days_back))

    user_id = get_current_user_id()
    async with get_session() as session:
        query = (
            select(ActivityHrv, Activity.start_date_local)
            .join(Activity, Activity.id == ActivityHrv.activity_id)
            .where(
                Activity.user_id == user_id,
                Activity.start_date_local >= cutoff,
                ActivityHrv.ra_pct.isnot(None),
            )
            .order_by(Activity.start_date_local.asc())
        )
        if sport.lower() in _SPORT_FILTER:
            query = query.where(ActivityHrv.activity_type == _SPORT_FILTER[sport.lower()])

        result = await session.execute(query)
        rows = result.all()

    if not rows:
        return {
            "count": 0,
            "readiness": [],
            "message": "No readiness data yet. Needs at least 2 weeks of activity data to establish baseline.",
        }

    readiness = []
    for r, activity_date in rows:
        status = "excellent" if r.ra_pct > 5 else "normal" if r.ra_pct > -5 else "under_recovered"
        readiness.append(
            {
                "date": activity_date,
                "activity_id": r.activity_id,
                "activity_type": r.activity_type,
                "ra_pct": r.ra_pct,
                "pa_today": r.pa_today,
                "status": status,
            }
        )

    return {
        "count": len(readiness),
        "days_back": days_back,
        "readiness": readiness,
    }

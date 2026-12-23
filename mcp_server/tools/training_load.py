"""MCP tools for training load data (CTL/ATL/TSB + Training Strain)."""

from datetime import date as date_type

from sqlalchemy import select

from data.db import Wellness, get_session
from data.metrics import recompute_today_loads, recompute_today_ramp
from data.training_strain_service import load_training_strain, to_compact_block
from data.utils import extract_sport_ctl
from data.utils import tsb_zone as _tsb_zone
from mcp_server.app import mcp
from mcp_server.context import get_current_user_id
from mcp_server.sentry import sentry_tool
from tasks.dto import local_today


@mcp.tool()
@sentry_tool
async def get_training_load(date: str) -> dict:
    """Get CTL/ATL/TSB, ramp rate, per-sport CTL and the 7-day `strain` block.

    CTL/ATL come from Intervals.icu. `sport_ctl` is our own EMA over the stored Swim/Ride/Run activities:
    other sports and activities we cannot read (Strava) are not in it, so its sum can be below `ctl`.

    strain = weekly load x monotony; monotony = mean / stdev of daily TSS over 7 days, capped at 2.5.
    `zone` (calm / building / overload) is relative to the athlete's own past year, or to monotony
    1.5 / 2.0 when `zone_source` is `monotony_fallback`. Compare with `previous_week`: more load at the same
    monotony means volume, more monotony at the same load means too few easy days (`daily_load_7d`, oldest first).
    Today counts completed work only, so in the morning read `through_yesterday`.
    """
    user_id = get_current_user_id()
    async with get_session() as session:
        result = await session.execute(select(Wellness).where(Wellness.user_id == user_id, Wellness.date == date))
        row = result.scalar_one_or_none()

    if not row:
        return {"error": f"No data for {date}"}

    ctl, atl = row.ctl, row.atl
    ramp_rate = row.ramp_rate
    # Intervals.icu bakes today's planned workouts into ctl/atl/rampRate, so
    # morning reads look as if today's session is already done. Recompute from
    # yesterday + actually-completed activities; de-plan ramp to match. sport_ctl
    # untouched.
    if date == local_today().isoformat():
        recomputed = await recompute_today_loads(user_id)
        if recomputed is not None:
            ctl, atl, _ = recomputed
            projected_ramp = await recompute_today_ramp(user_id, ctl)
            if projected_ramp is not None:
                ramp_rate = projected_ramp

    tsb = round(ctl - atl, 1) if ctl is not None and atl is not None else None
    sport_ctl = extract_sport_ctl(row.sport_info)
    # 8 days: today, yesterday and the same weekday a week ago.
    snapshot = await load_training_strain(user_id, today=date_type.fromisoformat(date), trend_days=8, loads=(ctl, atl))

    return {
        "date": date,
        "ctl": ctl,
        "atl": atl,
        "tsb": tsb,
        "ramp_rate": ramp_rate,
        "sport_ctl": sport_ctl,
        "interpretation": {
            "tsb_zone": _tsb_zone(tsb),
            "ramp_safe": ramp_rate <= 7 if ramp_rate is not None else None,
        },
        "strain": to_compact_block(snapshot),
    }

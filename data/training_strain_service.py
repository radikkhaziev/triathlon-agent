"""Training Strain service — data fetch + payloads around `compute_training_strain`.

Shared by `GET /api/training-strain` and the `strain` block of the
`get_training_load` MCP tool, so the chat and the webapp card use one
calculation. Formulas and thresholds live in `data/training_strain.py`.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

from sqlalchemy import select

from data.db import Activity, ScheduledWorkout, Wellness, get_session
from data.metrics import recompute_today_loads
from data.training_strain import (
    ACUTE_WINDOW_DAYS,
    STRAIN_HISTORY_DAYS,
    StrainBands,
    TrainingStrainPoint,
    TrainingStrainResult,
    acwr,
    acwr_status,
    classify_strain,
    compute_training_strain,
    strain_series,
)


@dataclass(frozen=True)
class TrainingStrainSnapshot:
    """Computed strain plus the inputs the payload builders need."""

    today: date
    result: TrainingStrainResult
    daily_tss: dict[date, float]  # completed activities only, never the plan
    ctl: float | None
    atl: float | None
    forecast: tuple[TrainingStrainPoint, ...] = ()


async def _resolve_loads(user_id: int, today: date) -> tuple[float | None, float | None]:
    """Today's (CTL, ATL) without planned workouts, else the latest wellness row."""
    loads = await recompute_today_loads(user_id, today)
    if loads is not None:
        return loads[0], loads[1]
    async with get_session() as session:
        row = (
            await session.execute(
                select(Wellness.ctl, Wellness.atl)
                .where(
                    Wellness.user_id == user_id,
                    Wellness.date <= today.isoformat(),
                    Wellness.ctl.isnot(None),
                    Wellness.atl.isnot(None),
                )
                .order_by(Wellness.date.desc())
                .limit(1)
            )
        ).first()
    return (float(row.ctl), float(row.atl)) if row else (None, None)


async def _load_forecast(user_id: int, today: date, daily_tss: dict[date, float]) -> tuple[TrainingStrainPoint, ...]:
    """Strain from tomorrow to the last planned workout with a TSS; empty without a plan.

    Today counts only what is done: a planned session of today is not included.
    """
    planned = await ScheduledWorkout.get_planned_tss_after(user_id, today)
    if not planned:
        return ()
    # The plan starts after today, so its days never overlap the completed ones.
    combined = dict(daily_tss)
    for day, _, tss in planned:
        combined[day] = combined.get(day, 0.0) + tss
    series = strain_series(combined, start=today + timedelta(days=1), end=planned[-1][0])
    return tuple(TrainingStrainPoint(dt=d, strain=s, monotony=mono, weekly_load=wl) for d, s, mono, wl in series)


async def load_training_strain(
    user_id: int,
    *,
    today: date,
    trend_days: int,
    loads: tuple[float | None, float | None] | None = None,
    with_forecast: bool = False,
) -> TrainingStrainSnapshot:
    """Fetch daily TSS and compute strain as of `today`.

    `trend_days` sets only the visible trend: the zone always uses a full year.
    Pass `loads` (CTL, ATL) when the caller already has them. `with_forecast` adds
    the points of the planned days; they change neither `result` nor the zone bands.
    """
    ctl, atl = loads if loads is not None else await _resolve_loads(user_id, today)

    history_start = today - timedelta(days=STRAIN_HISTORY_DAYS - 1)
    # The oldest history point needs a full acute window before it.
    fetch_start = history_start - timedelta(days=ACUTE_WINDOW_DAYS)
    async with get_session() as session:
        rows = (
            await session.execute(
                select(Activity.start_date_local, Activity.icu_training_load).where(
                    Activity.user_id == user_id,
                    Activity.start_date_local >= fetch_start.isoformat(),
                    Activity.start_date_local <= today.isoformat(),
                    Activity.icu_training_load.isnot(None),
                )
            )
        ).all()

    # Rest days never appear here — the pure module fills them with 0.
    daily_tss: dict[date, float] = {}
    for start_date_local, load in rows:
        day = date.fromisoformat(start_date_local[:10])
        daily_tss[day] = daily_tss.get(day, 0.0) + float(load)

    result = compute_training_strain(
        ref_date=today,
        daily_tss_by_date=daily_tss,
        atl=atl,
        ctl=ctl,
        trend_start=today - timedelta(days=trend_days - 1),
        history_start=history_start,
    )
    return TrainingStrainSnapshot(
        today=today,
        result=result,
        daily_tss=daily_tss,
        ctl=ctl,
        atl=atl,
        forecast=await _load_forecast(user_id, today, daily_tss) if with_forecast else (),
    )


def _week_delta(result: TrainingStrainResult) -> float:
    return round(result.weekly_load - result.weekly_load_prev, 1)


def _daily_load_7d(snapshot: TrainingStrainSnapshot) -> list[tuple[date, float]]:
    """(date, TSS) of the last 7 days, oldest first, rest days as 0."""
    days = [snapshot.today - timedelta(days=i) for i in range(ACUTE_WINDOW_DAYS - 1, -1, -1)]
    return [(day, round(snapshot.daily_tss.get(day, 0.0), 1)) for day in days]


def _point_payload(point: TrainingStrainPoint, bands: StrainBands) -> dict:
    return {
        "date": point.dt.isoformat(),
        "strain": round(point.strain, 1),
        "monotony": round(point.monotony, 2),
        "weekly_load": round(point.weekly_load, 1),
        # From the UNrounded values, for the same reason as acwr_status:
        # monotony 1.996 is shown as 2.00 but is still "building".
        "zone": classify_strain(point.strain, point.monotony, bands),
    }


def to_card_payload(snapshot: TrainingStrainSnapshot) -> dict:
    """Body of `GET /api/training-strain` (the endpoint adds `period`)."""
    res = snapshot.result
    return {
        "current": {
            "strain": res.strain,
            "monotony": res.monotony,
            "weekly_load": res.weekly_load,
            "weekly_load_delta": _week_delta(res),
            "acwr": res.acwr,
            # Status from the UNrounded ratio — res.acwr is rounded to 2dp,
            # which would misclassify values just past a band edge (1.304 →
            # 1.30 → sweet, but it's actually caution).
            "acwr_status": acwr_status(acwr(snapshot.atl, snapshot.ctl)),
            "zone": res.zone_id,
            "bands": {
                "calm_max": round(res.bands.calm_max, 1),
                "hard_min": round(res.bands.hard_min, 1),
                "source": res.bands.source,
            },
            "insufficient_data": res.insufficient_data,
        },
        "daily_load_7d": [{"date": day.isoformat(), "tss": tss} for day, tss in _daily_load_7d(snapshot)],
        "trend": [_point_payload(p, res.bands) for p in res.trend],
        # Separate from `trend`: its readers take the last item as today.
        "forecast": [_point_payload(p, res.bands) for p in snapshot.forecast],
    }


def to_compact_block(snapshot: TrainingStrainSnapshot) -> dict | None:
    """`strain` block of `get_training_load`, or None without load in the last 7 days.

    Needs a snapshot with a trend of at least 8 days (today and the day a week ago).
    `acwr_status` is left out on purpose: it flips too often to be advice.
    """
    res = snapshot.result
    if res.insufficient_data:
        return None
    yesterday, week_ago = res.trend[-2], res.trend[-1 - ACUTE_WINDOW_DAYS]
    return {
        "strain": res.strain,
        "monotony": res.monotony,
        "weekly_load": res.weekly_load,
        "weekly_load_delta": _week_delta(res),
        "zone": res.zone_id,
        "zone_source": res.bands.source,
        "acwr": res.acwr,
        "daily_load_7d": [tss for _, tss in _daily_load_7d(snapshot)],
        "previous_week": {
            "strain": round(week_ago.strain, 1),
            "monotony": round(week_ago.monotony, 2),
            "weekly_load": round(week_ago.weekly_load, 1),
        },
        # In the morning today is still 0 TSS and looks like a rest day.
        "through_yesterday": {
            "monotony": round(yesterday.monotony, 2),
            "weekly_load": round(yesterday.weekly_load, 1),
            "zone": classify_strain(yesterday.strain, yesterday.monotony, res.bands),
        },
    }

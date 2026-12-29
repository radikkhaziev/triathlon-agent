"""Bike Readiness service — data fetch + payloads.

Shared by `GET /api/bike-readiness` and the `get_bike_readiness` MCP tool, so the
chat and the webapp card use the same numbers. Targets and verdict live in
`data/bike_readiness.py`.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

from sqlalchemy import select

from data.bike_readiness import assess_bike_readiness
from data.db import Activity, Wellness, get_session
from data.progress_service import compute_efficiency_trend
from data.utils import extract_sport_ctl

# A Sunday without `sport_info` takes the most recent earlier day with a value
# (spec §7): CTL drifts slowly (τ=42d), so a value of 7 days ago is safe.
_CTL_BACK_WALK_DAYS = 7
_LONG_RIDE_WINDOW_DAYS = 28
_DURABILITY_WINDOW_DAYS = 84


@dataclass(frozen=True)
class WeekCtl:
    week_start: date
    week_end: date
    ctl_bike: float | None
    ctl_dt: date | None  # the day of the value, up to 7 days before `week_end`


@dataclass(frozen=True)
class BikeReadinessSnapshot:
    weeks: tuple[WeekCtl, ...]  # newest first, never empty
    longest_ride_hours: float | None
    longest_ride_date: str | None
    decoupling_median_pct: float | None
    decoupling_status: str | None
    decoupling_n: int
    ef_trend_pct: float | None


def _week_ctl(week_start: date, ctl_by_date: dict[str, float | None]) -> WeekCtl:
    week_end = week_start + timedelta(days=6)
    for back in range(_CTL_BACK_WALK_DAYS + 1):
        dt = week_end - timedelta(days=back)
        ctl = ctl_by_date.get(dt.isoformat())
        if ctl is not None:
            return WeekCtl(week_start, week_end, ctl, dt)
    return WeekCtl(week_start, week_end, None, None)


async def load_bike_readiness(user_id: int, *, today: date, weeks: int) -> BikeReadinessSnapshot:
    """Bike CTL of the last `weeks` Mon-Sun weeks and the current three signals.

    The newest week ends on the most recent Sunday ≤ `today`.
    """
    days_since_sunday = (today.weekday() + 1) % 7
    window_end = today - timedelta(days=days_since_sunday)
    window_start = window_end - timedelta(weeks=weeks - 1, days=6)
    wellness_start = window_start - timedelta(days=_CTL_BACK_WALK_DAYS)
    longest_window_start = today - timedelta(days=_LONG_RIDE_WINDOW_DAYS)

    async with get_session() as session:
        wellness_result = await session.execute(
            select(Wellness.date, Wellness.sport_info).where(
                Wellness.user_id == user_id,
                Wellness.date >= wellness_start.isoformat(),
                Wellness.date <= window_end.isoformat(),
            )
        )
        wellness_rows = wellness_result.all()

        # Longest training ride: race-effort excluded (spec §3.2, §7) —
        # `is_race=True` is peak load, not training base. Activity.type is
        # canonical post-normalisation (data/intervals/dto.py:_normalize_type
        # maps VirtualRide / GravelRide / etc → "Ride"), so a single
        # `type == "Ride"` filter covers all bike variants. `start_date_local`
        # is a String column ("YYYY-MM-DD"), iso compare is correct.
        longest_result = await session.execute(
            select(Activity.start_date_local, Activity.moving_time)
            .where(
                Activity.user_id == user_id,
                Activity.type == "Ride",
                Activity.is_race.is_(False),
                Activity.start_date_local >= longest_window_start.isoformat(),
            )
            .order_by(Activity.moving_time.desc())
            .limit(1)
        )
        longest_row = longest_result.first()

    ctl_by_date = {dt_str: extract_sport_ctl(sport_info).get("ride") for dt_str, sport_info in wellness_rows}
    week_rows = [_week_ctl(window_start + timedelta(weeks=i), ctl_by_date) for i in range(weeks)]

    longest_ride_hours: float | None = None
    longest_ride_date: str | None = None
    if longest_row is not None:
        dt_str, mt = longest_row
        if mt is not None and mt > 0:
            longest_ride_hours = round(mt / 3600.0, 2)
            longest_ride_date = dt_str

    # Single helper call gives both Durability median and supplementary EF
    # trend (spec §5). `strict_filter=True` applies `is_valid_for_decoupling`
    # (VI ≤ 1.10, >70% Z1+Z2, ride ≥ 60 min) — no duplicate pipeline here.
    eff = await compute_efficiency_trend(
        user_id=user_id,
        sport="bike",
        days_back=_DURABILITY_WINDOW_DAYS,
        group_by="week",
        strict_filter=True,
    )
    # `decoupling_trend` is absent when no valid rides cleared the filter, and
    # `trend` is `insufficient_data` when there's < 2 weekly EF samples.
    decoup_trend = eff.get("decoupling_trend") or {}
    trend = eff.get("trend") or {}

    return BikeReadinessSnapshot(
        weeks=tuple(reversed(week_rows)),
        longest_ride_hours=longest_ride_hours,
        longest_ride_date=longest_ride_date,
        decoupling_median_pct=decoup_trend.get("median"),
        decoupling_status=decoup_trend.get("status"),
        decoupling_n=decoup_trend.get("last_n", 0),
        ef_trend_pct=trend.get("pct") if trend.get("direction") != "insufficient_data" else None,
    )


def to_card_payload(snapshot: BikeReadinessSnapshot) -> dict:
    """Body of `GET /api/bike-readiness`: absolute values only, the webapp adds targets and verdict."""
    return {
        "weeks": [
            {"week_start": w.week_start.isoformat(), "week_end": w.week_end.isoformat(), "ctl_bike": w.ctl_bike}
            for w in snapshot.weeks
        ],
        "current_components": {
            "ctl_bike": snapshot.weeks[0].ctl_bike,
            "longest_ride_hours": snapshot.longest_ride_hours,
            "longest_ride_date": snapshot.longest_ride_date,
            "decoupling_median_pct": snapshot.decoupling_median_pct,
            "decoupling_status": snapshot.decoupling_status,
            "decoupling_n": snapshot.decoupling_n,
            "ef_trend_pct": snapshot.ef_trend_pct,
        },
    }


def _pct(ratio: float | None) -> int | None:
    # Half up, as `Math.round` on the card; Python's round() turns 62.5 into 62.
    return int(ratio * 100 + 0.5) if ratio is not None else None


def to_tool_payload(snapshot: BikeReadinessSnapshot, distance: str) -> dict:
    """Body of `get_bike_readiness`: the current numbers with targets, signals and verdict."""
    newest = snapshot.weeks[0]
    res = assess_bike_readiness(
        distance,
        ctl_bike=newest.ctl_bike,
        longest_ride_hours=snapshot.longest_ride_hours,
        decoupling_status=snapshot.decoupling_status,
        decoupling_n=snapshot.decoupling_n,
    )
    return {
        "distance": distance,
        "verdict": res.verdict,
        "signals_on_track": res.signals_on_track,
        "signals_available": res.signals_available,
        "volume": {
            "signal": res.volume,
            "ctl_bike": newest.ctl_bike,
            "target_ctl": res.targets.ctl,
            "pct_of_target": _pct(res.volume_ratio),
            # The last Sunday, so it can differ from `sport_ctl.ride` of today.
            "ctl_date": newest.ctl_dt.isoformat() if newest.ctl_dt else None,
        },
        "long_ride": {
            "signal": res.long_ride,
            "longest_ride_hours": snapshot.longest_ride_hours,
            "target_hours": res.targets.long_ride_hours,
            "pct_of_target": _pct(res.long_ride_ratio),
            "longest_ride_date": snapshot.longest_ride_date,
            "window_days": _LONG_RIDE_WINDOW_DAYS,
        },
        "durability": {
            "signal": res.durability,
            "decoupling_median_pct": snapshot.decoupling_median_pct,
            "decoupling_n": snapshot.decoupling_n,
            "window_days": _DURABILITY_WINDOW_DAYS,
        },
        "ef_trend_pct": snapshot.ef_trend_pct,
    }

"""Payload of `GET /widget.json` — the owner's training load for the iPhone widget.

The widget only displays: the choice of Sunday, the TSS per day and the forecast
are computed here, from the EndurAI database and without calls to Intervals.icu.
Weekly CTL targets come from a hand-edited file on the `static_data` volume.
The route is public: shares of time per intensity zone are allowed, heart rate is not.
"""

import json
import logging
import math
from datetime import date, datetime, timedelta
from pathlib import Path

from sqlalchemy import func, select

from data.db import Activity, ActivityDetail, ScheduledWorkout, Wellness, get_session
from data.metrics import project_sport_load_forward, recompute_today_loads, recompute_today_ramp
from data.polarization_service import get_polarization_multi_window, resolve_training_phase
from data.training_strain import (
    ACUTE_WINDOW_DAYS,
    MONOTONY_CAP,
    MONOTONY_CAUTION,
    MONOTONY_DANGER,
    STRAIN_HISTORY_DAYS,
    acwr,
    acwr_status,
    compute_training_strain,
)
from data.utils import extract_sport_ctl, normalize_sport

logger = logging.getLogger(__name__)

PLAN_PATH = Path(__file__).resolve().parent.parent / "static" / "widget" / "plan.json"

_TAU_CTL = 42
_TAU_ATL = 7
_WINDOW_DAYS = 7
# From this local hour on Sunday the week is over: the widget shows the next Sunday.
_SUNDAY_CUTOFF_HOUR = 19
_SPORTS = ("swim", "ride", "run")
# Swim is left out: its HR zones are not reliable.
_POLARIZATION_SPORTS = ("run", "ride")
_POLARIZATION_DAYS = 28
# No real CTL is near this; a larger target is a typo in the plan.
_MAX_CTL_TARGET = 1000


def pick_sunday(now: datetime) -> tuple[date, int]:
    """Target Sunday and the number of days to it (0 on Sunday before the cutoff)."""
    days = 6 - now.weekday()
    if days == 0 and now.hour >= _SUNDAY_CUTOFF_HOUR:
        days = 7
    return now.date() + timedelta(days=days), days


def tss_per_day(target: float, ctl: float, days: int) -> int:
    """Daily TSS that brings `ctl` to `target` in `days` days; negative when ahead of plan.

    With `days == 0` this is what remains for today. Today's decay is already in
    `ctl`, so the gap is divided by the weight of one day and not decayed again.
    """
    if days == 0:
        return round((target - ctl) / (1 - math.exp(-1 / _TAU_CTL)))
    decay = math.exp(-days / _TAU_CTL)
    return round((target - ctl * decay) / (1 - decay))


def add_today_load(ctl: float, atl: float, tss: float) -> tuple[float, float]:
    """Add `tss` to today's loads, which already include today's decay.

    A per-sport CTL taken from yesterday lacks that decay. The error is about 2%
    and lasts until the first sync of the day, so it is accepted.
    """
    return ctl + tss * (1 - math.exp(-1 / _TAU_CTL)), atl + tss * (1 - math.exp(-1 / _TAU_ATL))


def forecast_loads(
    ctl: float, atl: float, planned: dict[date, float], today: date, sunday: date
) -> tuple[float, float]:
    """(CTL, ATL) at the end of `sunday` if every planned workout is done.

    `planned` maps a date to TSS; the entry for `today` is the part not done yet.
    """
    ctl, atl = add_today_load(ctl, atl, planned.get(today, 0.0))
    ctl_series, atl_series = project_sport_load_forward(ctl, atl, planned, horizon=sunday, today=today)
    if not ctl_series:  # the target Sunday is today
        return round(ctl, 1), round(atl, 1)
    return ctl_series[-1][1], atl_series[-1][1]


def read_plan() -> dict | None:
    """Contents of `plan.json`, or None if the file is missing or broken."""
    try:
        plan = json.loads(PLAN_PATH.read_text(encoding="utf-8"))
        # `json.loads` accepts NaN, Infinity and 1e999, but the response encoder
        # fails on them: encode here in the same way to find that out now.
        json.dumps(plan, allow_nan=False, ensure_ascii=False).encode("utf-8")
    except (OSError, ValueError) as exc:
        logger.warning("Widget plan is not available: %s", exc)
        return None
    if not isinstance(plan, dict):
        logger.warning("Widget plan is not a JSON object: %s", PLAN_PATH)
        return None
    return plan


def plan_target(plan: dict | None, sunday: date) -> float | None:
    """CTL target of `sunday` from `plan.weeks`, or None if there is no usable row."""
    weeks = plan.get("weeks") if plan else None
    if not isinstance(weeks, list):
        return None
    for row in weeks:
        if isinstance(row, dict) and row.get("sunday") == sunday.isoformat():
            target = row.get("ctl")
            is_number = isinstance(target, (int, float)) and not isinstance(target, bool)
            if is_number and 0 <= target <= _MAX_CTL_TARGET:
                return float(target)
            logger.warning("Widget plan has no valid ctl for %s", sunday)
            return None
    return None


def _sport_key(raw_type: str | None) -> str | None:
    """`swim` / `ride` / `run`, or None for any other sport."""
    key = (normalize_sport(raw_type) or "").lower()
    return key if key in _SPORTS else None


def _latest_sport_ctl(sport_infos: list[list[dict] | None]) -> dict[str, float | None]:
    """First non-null CTL per sport; `sport_infos` is ordered from the newest day."""
    result: dict[str, float | None] = dict.fromkeys(_SPORTS)
    for sport_info in sport_infos:
        for sport, ctl in extract_sport_ctl(sport_info).items():
            if result[sport] is None:
                result[sport] = ctl
    return result


def _recap(activities: list, ramp: float | None) -> dict:
    """Totals over all activities; `sports` lists only swim, ride and run that took place."""
    sports = []
    for sport in _SPORTS:
        rows = [a for a in activities if _sport_key(a.type) == sport]
        if rows:
            sports.append(
                {
                    "sport": sport,
                    "seconds": sum(a.moving_time or 0 for a in rows),
                    "km": round(sum(a.distance or 0.0 for a in rows) / 1000, 1),
                    "tss": round(sum(a.icu_training_load or 0.0 for a in rows)),
                }
            )
    return {
        "seconds": sum(a.moving_time or 0 for a in activities),
        "tss": round(sum(a.icu_training_load or 0.0 for a in activities)),
        "ramp": ramp,
        "sports": sports,
    }


def strain_block(daily_tss: dict[date, float], today: date, ctl: float, atl: float) -> dict | None:
    """Training Strain card of the webapp, or None without load in the last 7 days.

    `gauge` repeats the bands of `TrainingStrain.tsx`: personal strain percentiles,
    or the monotony thresholds while the history is short. ACWR uses the widget's
    own loads, so today's planned workout is not in it.
    """
    result = compute_training_strain(
        ref_date=today,
        daily_tss_by_date=daily_tss,
        atl=atl,
        ctl=ctl,
        trend_start=today - timedelta(days=ACUTE_WINDOW_DAYS),
        history_start=today - timedelta(days=STRAIN_HISTORY_DAYS - 1),
    )
    if result.insufficient_data:
        return None

    if result.bands.source == "percentile":
        hi = result.bands.hard_min
        gauge = {
            "source": "strain",
            "value": result.strain,
            "lo": round(result.bands.calm_max, 1),
            "hi": round(hi, 1),
            "max": round(max(hi * 1.25, result.strain * 1.1, 1), 1),
        }
    else:
        gauge = {
            "source": "monotony",
            "value": result.monotony,
            "lo": MONOTONY_CAUTION,
            "hi": MONOTONY_DANGER,
            "max": MONOTONY_CAP,
        }

    # The trend runs from a week ago to today and is not rounded, unlike the totals
    # of `result`: rounding twice could shift the integers by one.
    week_tss, previous_tss = result.trend[-1].weekly_load, result.trend[0].weekly_load
    return {
        "zone": result.zone_id,
        "gauge": gauge,
        "week_tss": round(week_tss),
        "week_delta": round(week_tss - previous_tss),
        "monotony": result.monotony,
        "acwr": result.acwr,
        # From the unrounded ratio: 1.304 is `caution`, although it is shown as 1.3.
        "acwr_status": acwr_status(acwr(atl, ctl)),
    }


def _polarization_sport(window: dict) -> dict | None:
    """One sport of the block, or None without HR zone data in the window.

    The route is public, so the fields are listed: a new key of
    `compute_polarization` must not get into the response by itself.
    """
    if window["pattern"] == "insufficient_data":
        return None
    target = window["target"]
    return {
        "low_pct": window["low_pct"],
        "mid_pct": window["mid_pct"],
        "high_pct": window["high_pct"],
        "total_hours": window["total_hours"],
        "n_activities": window["n_activities"],
        "pattern": window["pattern"],
        "polarization_index": window["polarization_index"],
        "verdict": window["delta"]["verdict"],
        "target": {
            "model": target["model"],
            "low_pct_target": target["low_pct_target"],
            "mid_pct_max": target["mid_pct_max"],
            "high_pct_target": target["high_pct_target"],
            "high_pct_max": target["high_pct_max"],
            "pi_target_min": target["pi_target_min"],
        },
    }


def polarization_block(windows_by_sport: dict[str, dict[int, dict]], phase: str) -> dict:
    """HR Zone Distribution card of the webapp (28 days) for run and ride."""
    return {
        "days": _POLARIZATION_DAYS,
        "phase": phase,
        **{sport: _polarization_sport(windows_by_sport[sport][_POLARIZATION_DAYS]) for sport in _POLARIZATION_SPORTS},
    }


async def build_widget_payload(user_id: int, now: datetime) -> dict | None:
    """Full widget response at `now` (local, timezone-aware).

    Returns None if yesterday's CTL/ATL are missing: the widget then keeps its
    last data instead of showing empty fields.
    """
    today = now.date()
    loads = await recompute_today_loads(user_id, today)
    if loads is None:
        return None
    ctl, atl, tsb = loads
    ramp = await recompute_today_ramp(user_id, ctl, today)

    sunday, days = pick_sunday(now)
    # After the Sunday cutoff today is closed: a workout not done by then is missed.
    plan_start = today + timedelta(days=1) if days == 7 else today
    window_start = (today - timedelta(days=_WINDOW_DAYS - 1)).isoformat()
    # The oldest strain value needs a full acute window before it.
    strain_start = (today - timedelta(days=STRAIN_HISTORY_DAYS - 1 + ACUTE_WINDOW_DAYS)).isoformat()

    async with get_session() as session:
        sport_infos = (
            await session.scalars(
                select(Wellness.sport_info)
                .where(
                    Wellness.user_id == user_id,
                    Wellness.date >= window_start,
                    Wellness.date <= today.isoformat(),
                )
                .order_by(Wellness.date.desc())
            )
        ).all()
        activities = (
            await session.execute(
                select(
                    Activity.type,
                    Activity.moving_time,
                    Activity.icu_training_load,
                    Activity.paired_event_id,
                    ActivityDetail.distance,
                )
                .outerjoin(ActivityDetail, ActivityDetail.activity_id == Activity.id)
                .where(
                    Activity.user_id == user_id,
                    Activity.start_date_local >= window_start,
                    Activity.start_date_local <= today.isoformat(),
                )
            )
        ).all()
        daily_rows = (
            await session.execute(
                select(Activity.start_date_local, func.sum(Activity.icu_training_load))
                .where(
                    Activity.user_id == user_id,
                    Activity.start_date_local >= strain_start,
                    Activity.start_date_local <= today.isoformat(),
                    Activity.icu_training_load.isnot(None),
                )
                .group_by(Activity.start_date_local)
            )
        ).all()
        workouts = (
            await session.execute(
                select(
                    ScheduledWorkout.id,
                    ScheduledWorkout.start_date_local,
                    ScheduledWorkout.type,
                    ScheduledWorkout.icu_training_load,
                ).where(
                    ScheduledWorkout.user_id == user_id,
                    ScheduledWorkout.start_date_local >= plan_start.isoformat(),
                    ScheduledWorkout.start_date_local <= sunday.isoformat(),
                    ScheduledWorkout.icu_training_load.isnot(None),
                )
            )
        ).all()

    # A workout paired with an activity is done: its load is already in the actuals.
    done_ids = {a.paired_event_id for a in activities}
    planned: dict[date, float] = {}
    planned_by_sport: dict[str, dict[date, float]] = {sport: {} for sport in _SPORTS}
    for workout in workouts:
        if workout.id in done_ids:
            continue
        dt = date.fromisoformat(workout.start_date_local)
        planned[dt] = planned.get(dt, 0.0) + workout.icu_training_load
        sport = _sport_key(workout.type)
        if sport is not None:
            by_date = planned_by_sport[sport]
            by_date[dt] = by_date.get(dt, 0.0) + workout.icu_training_load

    sports = _latest_sport_ctl(sport_infos)
    forecast_ctl, forecast_atl = forecast_loads(ctl, atl, planned, today, sunday)
    forecast_sports = {
        sport: None if value is None else forecast_loads(value, 0.0, planned_by_sport[sport], today, sunday)[0]
        for sport, value in sports.items()
    }

    phase = await resolve_training_phase(user_id, today)
    polarization_windows = {
        sport: (await get_polarization_multi_window(user_id, sport, today, phase))[0] for sport in _POLARIZATION_SPORTS
    }

    plan = read_plan()
    target = plan_target(plan, sunday)
    # On the target Sunday only completed work counts; on other days today's
    # remaining workout is treated as done.
    base_ctl = ctl if days == 0 else add_today_load(ctl, atl, planned.get(today, 0.0))[0]

    return {
        "at": now.isoformat(timespec="seconds"),
        "load": {"ctl": ctl, "atl": atl, "tsb": tsb},
        "sports": sports,
        "week": {
            "sunday": sunday.isoformat(),
            "days": days,
            "tss_per_day": None if target is None else tss_per_day(target, base_ctl, days),
            "forecast": {
                "ctl": forecast_ctl,
                "atl": forecast_atl,
                "tsb": round(forecast_ctl - forecast_atl, 1),
                "sports": forecast_sports,
            },
        },
        "recap7d": _recap(activities, ramp),
        "strain": strain_block({date.fromisoformat(dt): tss for dt, tss in daily_rows}, today, ctl, atl),
        "polarization": polarization_block(polarization_windows, phase),
        "plan": plan,
    }

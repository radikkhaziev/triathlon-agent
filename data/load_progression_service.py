"""Load progression service — data fetch + payload around `compute_load_progression`.

Builds the `progression` block of the `get_weekly_summary` MCP tool. Axes and
thresholds live in `data/load_progression.py`.
"""

from __future__ import annotations

from datetime import date, timedelta

from sqlalchemy import func, select

from data.db import Activity, AthleteGoal, ScheduledWorkout, get_session
from data.load_progression import BACKGROUND_WEEKS, LoadProgression, SessionLoad, compute_load_progression
from data.utils import normalize_sport


def _sport(raw_type: str | None) -> str:
    return normalize_sport(raw_type) or "Other"


def _payload(week_start: date, res: LoadProgression) -> dict:
    return {
        "week": f"{week_start} to {week_start + timedelta(days=6)}",
        "vs_avg_4w_pct": {"hours": res.hours_vs_avg_pct, "tss": res.tss_vs_avg_pct},
        "grew_together": None if res.grown_axes is None else res.flags,  # None — the week is not judged
    }


async def get_load_progression(user_id: int, week_start: date, today: date) -> dict:
    """Progression of the week of `week_start` (Monday) and of the plan after it.

    An unfinished week is not compared: it would look like a drop in load. The
    plan is compared only on the last day of the week: earlier its background
    would hold a half-done week, later the plan is already history.
    """
    next_start = week_start + timedelta(days=7)
    last_day = next_start - timedelta(days=1)
    if today < last_day:
        return {"past_week": None, "planned_week": None}
    with_plan = today == last_day
    plan_end = next_start + timedelta(days=6)
    background_start = week_start - timedelta(weeks=BACKGROUND_WEEKS)

    async with get_session() as session:
        history_start = (
            await session.execute(select(func.min(Activity.start_date_local)).where(Activity.user_id == user_id))
        ).scalar_one_or_none()
        activities = (
            await session.execute(
                select(
                    Activity.start_date_local,
                    Activity.type,
                    Activity.moving_time,
                    Activity.icu_training_load,
                    Activity.is_race,
                ).where(
                    Activity.user_id == user_id,
                    Activity.start_date_local >= str(background_start),
                    Activity.start_date_local < str(next_start),
                )
            )
        ).all()
        # Races are goals: the calendar sync stores WORKOUT events only, and most
        # race activities are never tagged with `is_race`.
        goals = (
            await session.execute(
                select(AthleteGoal.event_date, AthleteGoal.event_name).where(
                    AthleteGoal.user_id == user_id,
                    AthleteGoal.is_active.is_(True),
                    AthleteGoal.event_date.between(background_start, plan_end),
                )
            )
        ).all()
        planned = []
        if with_plan:
            planned = (
                await session.execute(
                    select(
                        ScheduledWorkout.start_date_local,
                        ScheduledWorkout.type,
                        ScheduledWorkout.moving_time,
                        ScheduledWorkout.icu_training_load,
                    ).where(
                        ScheduledWorkout.user_id == user_id,
                        ScheduledWorkout.start_date_local >= str(next_start),
                        ScheduledWorkout.start_date_local <= str(plan_end),
                        ScheduledWorkout.category == "WORKOUT",
                    )
                )
            ).all()

    race_days = {g.event_date for g in goals}
    races = [g.event_name for g in goals if g.event_date >= next_start] if with_plan else []
    first_day = date.fromisoformat(history_start[:10]) if history_start else None
    done = [
        SessionLoad(day := date.fromisoformat(dt[:10]), _sport(raw), secs, tss, is_race or day in race_days)
        for dt, raw, secs, tss, is_race in activities
    ]
    past = compute_load_progression(week_start, [s for s in done if s.day >= week_start], done, first_day)

    planned_week = None
    if planned or races:
        plan = [SessionLoad(date.fromisoformat(dt[:10]), _sport(raw), secs, tss) for dt, raw, secs, tss in planned]
        res = compute_load_progression(next_start, plan, done, first_day, race_week=bool(races))
        planned_week = {
            **_payload(next_start, res),
            "hours": res.hours,
            "tss": res.tss,
            "hours_by_sport": res.hours_by_sport,
            "races": races,
        }
        if not planned:  # only a race: its load is unknown, zeros would read as a rest week
            planned_week |= {"hours": None, "tss": None, "vs_avg_4w_pct": {"hours": None, "tss": None}}

    return {"past_week": _payload(week_start, past), "planned_week": planned_week}

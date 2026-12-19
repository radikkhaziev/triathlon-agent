"""Tests for the `progression` block of get_weekly_summary."""

from datetime import date, timedelta
from unittest.mock import patch

import pytest

from data.db import Activity, AthleteGoal, ScheduledWorkout, User, get_session
from mcp_server.tools.weekly_summary import get_weekly_summary

WEEK = date(2026, 6, 1)  # Monday
SUNDAY = WEEK + timedelta(days=6)
NEXT = WEEK + timedelta(days=7)


@pytest.fixture
async def user_id(test_session) -> int:
    async with get_session() as session:
        user = User(id=9001, chat_id="progression-user", role="athlete")
        session.add(user)
        await session.commit()
        return user.id


async def _add(*rows) -> None:
    async with get_session() as session:
        session.add_all(rows)
        await session.commit()


def _run(user_id: int, day: date, minutes: int = 60, n: int = 0) -> Activity:
    return Activity(
        id=f"i{user_id}-{day}-{n}",
        user_id=user_id,
        start_date_local=str(day),
        type="Run",
        moving_time=minutes * 60,
        icu_training_load=minutes,
    )


def _history(user_id: int) -> list[Activity]:
    return [_run(user_id, WEEK - timedelta(weeks=w) + timedelta(days=d)) for w in range(1, 6) for d in range(2)]


def _planned(id_: int, user_id: int, day: date, category="WORKOUT", minutes: int | None = 60, tss: int | None = 60):
    return ScheduledWorkout(
        id=id_,
        user_id=user_id,
        start_date_local=str(day),
        name=f"event {id_}",
        category=category,
        type="Run",
        moving_time=None if minutes is None else minutes * 60,
        icu_training_load=tss,
    )


def _goal(user_id: int, day: date, is_active: bool = True) -> AthleteGoal:
    return AthleteGoal(
        user_id=user_id,
        category="RACE_A",
        event_name="Test race",
        event_date=day,
        sport_type="run",
        is_active=is_active,
    )


async def _progression(user_id: int, today: date = SUNDAY) -> dict:
    with (
        patch("mcp_server.tools.weekly_summary.get_current_user_id", return_value=user_id),
        patch("mcp_server.tools.weekly_summary.local_today", return_value=today),
    ):
        return (await get_weekly_summary(str(WEEK)))["progression"]


async def test_past_week_flag_and_no_plan(user_id):
    week = [_run(user_id, WEEK), _run(user_id, WEEK + timedelta(days=2)), _run(user_id, SUNDAY, minutes=90)]
    await _add(*_history(user_id), *week)
    res = await _progression(user_id)
    assert res["past_week"] == {
        "week": "2026-06-01 to 2026-06-07",
        "vs_avg_4w_pct": {"hours": 75, "tss": 75},
        "grew_together": {"Run": ["frequency", "duration"]},
    }
    assert res["planned_week"] is None


async def test_planned_week_background_includes_the_week_just_done(user_id):
    await _add(*_history(user_id), _run(user_id, WEEK), _run(user_id, SUNDAY, minutes=90))
    await _add(
        _planned(1, user_id, NEXT),
        _planned(2, user_id, NEXT + timedelta(days=2)),
        _planned(3, user_id, NEXT + timedelta(days=6), minutes=95, tss=95),
        _planned(4, user_id, NEXT, category="NOTE", minutes=None, tss=None),
        _planned(5, user_id, NEXT + timedelta(days=7)),
    )
    plan = (await _progression(user_id))["planned_week"]
    assert plan["week"] == "2026-06-08 to 2026-06-14"
    assert (plan["hours"], plan["tss"], plan["hours_by_sport"]) == (3.6, 215.0, {"Run": 3.6})
    assert plan["grew_together"] == {}  # 95 min is not growth after 90
    assert plan["races"] == []


async def test_planned_race_is_named_and_not_judged(user_id):
    await _add(*_history(user_id))
    await _add(*[_planned(i, user_id, NEXT, minutes=100, tss=200) for i in range(1, 5)])
    assert (await _progression(user_id))["planned_week"]["grew_together"] == {
        "Run": ["frequency", "duration", "intensity"]
    }
    await _add(_goal(user_id, NEXT + timedelta(days=6)))
    plan = (await _progression(user_id))["planned_week"]
    assert plan["races"] == ["Test race"]
    assert plan["grew_together"] is None
    assert plan["hours"] == 6.7


async def test_race_without_planned_workouts(user_id):
    await _add(*_history(user_id), _goal(user_id, NEXT))
    plan = (await _progression(user_id))["planned_week"]
    assert plan["races"] == ["Test race"]
    assert (plan["hours"], plan["tss"]) == (None, None)
    assert plan["vs_avg_4w_pct"] == {"hours": None, "tss": None}


async def test_untagged_race_on_goal_day(user_id):
    week = [_run(user_id, WEEK), _run(user_id, WEEK + timedelta(days=2)), _run(user_id, SUNDAY, minutes=90)]
    await _add(*_history(user_id), *week)
    assert (await _progression(user_id))["past_week"]["grew_together"]
    await _add(_goal(user_id, SUNDAY))
    assert (await _progression(user_id))["past_week"]["grew_together"] is None


async def test_untagged_race_in_background_does_not_mute_growth(user_id):
    race_day = WEEK - timedelta(days=1)
    week = [_run(user_id, WEEK + timedelta(days=d)) for d in range(3)] + [_run(user_id, SUNDAY, minutes=90)]
    await _add(*_history(user_id), _run(user_id, race_day, minutes=120), *week)
    assert (await _progression(user_id))["past_week"]["grew_together"] == {}
    await _add(_goal(user_id, race_day))
    assert (await _progression(user_id))["past_week"]["grew_together"] == {"Run": ["frequency", "duration"]}


async def test_unfinished_week_is_not_compared(user_id):
    await _add(*_history(user_id), _run(user_id, WEEK), _planned(1, user_id, NEXT))
    res = await _progression(user_id, SUNDAY - timedelta(days=1))
    assert res == {"past_week": None, "planned_week": None}


async def test_default_week_uses_local_today(user_id):
    await _add(*_history(user_id))
    with (
        patch("mcp_server.tools.weekly_summary.get_current_user_id", return_value=user_id),
        patch("mcp_server.tools.weekly_summary.local_today", return_value=SUNDAY),
    ):
        assert (await get_weekly_summary())["week"] == "2026-06-01 to 2026-06-07"


async def test_races_outside_the_week_or_inactive_are_ignored(user_id):
    await _add(*_history(user_id), _planned(1, user_id, NEXT))
    await _add(_goal(user_id, SUNDAY), _goal(user_id, NEXT + timedelta(days=7)), _goal(user_id, NEXT, is_active=False))
    assert (await _progression(user_id))["planned_week"]["races"] == []


@pytest.mark.parametrize("today", [SUNDAY - timedelta(days=1), NEXT])
async def test_plan_is_compared_only_on_the_last_day(user_id, today):
    await _add(*_history(user_id), _planned(1, user_id, NEXT))
    assert (await _progression(user_id, today))["planned_week"] is None


async def test_other_athletes_are_not_counted(user_id):
    async with get_session() as session:
        other = User(id=9002, chat_id="progression-other", role="athlete")
        session.add(other)
        await session.commit()
    await _add(*_history(user_id), _run(user_id, WEEK), _run(user_id, SUNDAY))
    await _add(*[_run(other.id, WEEK, minutes=200, n=i) for i in range(5)])
    await _add(_planned(1, other.id, NEXT), _goal(other.id, NEXT))
    res = await _progression(user_id)
    assert res["past_week"]["grew_together"] == {}
    assert res["past_week"]["vs_avg_4w_pct"] == {"hours": 0, "tss": 0}
    assert res["planned_week"] is None

"""DB-level tests for ``AthleteGoal``.

The load-bearing invariant of ``upsert_from_intervals``: **on the update branch, an existing
row's `sport_type` MUST NOT be overwritten by the supplied value**. The user
may have fixed the sport via Settings (#323 Strand B); a re-sync from
Intervals must not stomp the user-edit. See ``athlete.py`` docstring of
``upsert_from_intervals`` for the trade-off rationale.
"""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from data.db import AthleteGoal, AthleteGoalDTO, User, focus_goal
from data.db.common import get_session, get_sync_session


class TestUpsertFromIntervalsSportType:
    @pytest.mark.asyncio
    async def test_insert_uses_supplied_sport_type(self, _test_db):
        """First write of a new event_id stores `sport_type` as-supplied."""
        goal = await AthleteGoal.upsert_from_intervals(
            user_id=1,
            category="RACE_A",
            event_name="Spring 10K",
            event_date=date(2026, 9, 1),
            intervals_event_id=42,
            sport_type="run",
        )
        assert goal.sport_type == "run"
        assert goal.event_name == "Spring 10K"

    @pytest.mark.asyncio
    async def test_update_does_not_stomp_sport_type(self, _test_db):
        """Re-sync of the same event_id with a different `sport_type` keeps
        the original. Mirrors the «user fixed via Settings» case."""
        # Initial insert as "run"
        await AthleteGoal.upsert_from_intervals(
            user_id=1,
            category="RACE_A",
            event_name="Spring 10K",
            event_date=date(2026, 9, 1),
            intervals_event_id=42,
            sport_type="run",
        )
        # Re-sync as "fitness" (e.g. Intervals re-fetch where event.type → Other)
        goal = await AthleteGoal.upsert_from_intervals(
            user_id=1,
            category="RACE_A",
            event_name="Spring 10K Renamed",
            event_date=date(2026, 9, 1),
            intervals_event_id=42,
            sport_type="fitness",
        )
        # event_name was updated by re-sync, but sport_type retained
        assert goal.event_name == "Spring 10K Renamed"
        assert goal.sport_type == "run"

    @pytest.mark.asyncio
    async def test_update_no_stomp_even_when_supplied_matches(self, _test_db):
        """Re-sync with the SAME sport_type is a no-op on that field — verifies
        we don't accidentally branch on equality and stomp anyway."""
        await AthleteGoal.upsert_from_intervals(
            user_id=1,
            category="RACE_A",
            event_name="Tri 70.3",
            event_date=date(2026, 9, 1),
            intervals_event_id=43,
            sport_type="triathlon",
        )
        goal = await AthleteGoal.upsert_from_intervals(
            user_id=1,
            category="RACE_A",
            event_name="Tri 70.3",
            event_date=date(2026, 9, 1),
            intervals_event_id=43,
            sport_type="triathlon",
        )
        assert goal.sport_type == "triathlon"


def _goal(name: str, category: str, dt: date) -> AthleteGoalDTO:
    return AthleteGoalDTO(event_name=name, category=category, event_date=dt, sport_type="triathlon")


class TestFocusGoal:
    """`focus_goal`: nearest RACE_A, else nearest RACE_B, else nearest RACE_C (#537)."""

    def test_empty(self):
        assert focus_goal([]) is None

    @pytest.mark.parametrize(
        "goals, expected",
        [
            ([("A late", "RACE_A", 10), ("A near", "RACE_A", 9)], "A near"),
            ([("B near", "RACE_B", 6), ("A", "RACE_A", 9)], "A"),
            ([("C near", "RACE_C", 5), ("B near", "RACE_B", 6), ("B late", "RACE_B", 9)], "B near"),
            ([("C late", "RACE_C", 9), ("C near", "RACE_C", 5)], "C near"),
        ],
        ids=["two_race_a", "race_b_before_race_a", "no_race_a", "only_race_c"],
    )
    def test_picks(self, goals, expected):
        dtos = [_goal(name, category, date(2026, month, 1)) for name, category, month in goals]
        assert focus_goal(dtos).event_name == expected

    @pytest.mark.asyncio
    async def test_same_goal_as_get_goal_dto(self, _test_db):
        """The two implementations of the rule must not drift apart."""
        today = date.today()
        for i, (category, days) in enumerate([("RACE_B", 10), ("RACE_A", 60), ("RACE_A", 30), ("RACE_C", 5)]):
            await AthleteGoal.upsert_from_intervals(
                user_id=1,
                category=category,
                event_name=f"{category} +{days}",
                event_date=today + timedelta(days=days),
                intervals_event_id=100 + i,
                sport_type="triathlon",
            )
        goals = await AthleteGoal.get_goals_for_settings(user_id=1, today=today)
        anchor = await AthleteGoal.get_goal_dto(1)
        assert focus_goal(goals) == anchor
        assert anchor.event_name == "RACE_A +30"


class TestGetGoalsForSettings:
    """`AthleteGoal.get_goals_for_settings` returns ALL active future goals
    (#323 Strand C); the prompts and `athlete://goal` use it too (#537)."""

    @pytest.mark.asyncio
    async def test_no_goals_returns_empty(self, _test_db):
        out = await AthleteGoal.get_goals_for_settings(user_id=1, today=date(2026, 5, 9))
        assert out == []

    @pytest.mark.asyncio
    async def test_returns_all_active_future_goals(self, _test_db):
        """All RACE_A/B/C present (no cap)."""
        await AthleteGoal.upsert_from_intervals(
            user_id=1,
            category="RACE_A",
            event_name="A Race",
            event_date=date(2026, 9, 15),
            intervals_event_id=10,
            sport_type="triathlon",
        )
        await AthleteGoal.upsert_from_intervals(
            user_id=1,
            category="RACE_B",
            event_name="B Race",
            event_date=date(2026, 6, 1),
            intervals_event_id=11,
            sport_type="run",
        )
        await AthleteGoal.upsert_from_intervals(
            user_id=1,
            category="RACE_C",
            event_name="C Race",
            event_date=date(2026, 7, 15),
            intervals_event_id=12,
            sport_type="ride",
        )
        out = await AthleteGoal.get_goals_for_settings(user_id=1, today=date(2026, 5, 9))
        assert len(out) == 3

    @pytest.mark.asyncio
    async def test_sorted_by_event_date_asc(self, _test_db):
        """Nearest race first — Settings list shows the immediate target on top."""
        await AthleteGoal.upsert_from_intervals(
            user_id=1,
            category="RACE_A",
            event_name="Far",
            event_date=date(2026, 12, 1),
            intervals_event_id=20,
            sport_type="triathlon",
        )
        await AthleteGoal.upsert_from_intervals(
            user_id=1,
            category="RACE_B",
            event_name="Near",
            event_date=date(2026, 6, 1),
            intervals_event_id=21,
            sport_type="run",
        )
        out = await AthleteGoal.get_goals_for_settings(user_id=1, today=date(2026, 5, 9))
        assert [g.event_name for g in out] == ["Near", "Far"]

    @pytest.mark.asyncio
    async def test_past_goals_filtered_out(self, _test_db):
        """Past races excluded — the Settings list view only edits future races."""
        await AthleteGoal.upsert_from_intervals(
            user_id=1,
            category="RACE_A",
            event_name="Old",
            event_date=date(2026, 1, 15),
            intervals_event_id=30,
            sport_type="run",
        )
        await AthleteGoal.upsert_from_intervals(
            user_id=1,
            category="RACE_B",
            event_name="Future",
            event_date=date(2026, 9, 1),
            intervals_event_id=31,
            sport_type="run",
        )
        out = await AthleteGoal.get_goals_for_settings(user_id=1, today=date(2026, 5, 9))
        assert [g.event_name for g in out] == ["Future"]

    @pytest.mark.asyncio
    async def test_dto_carries_category(self, _test_db):
        """DTO must expose `category` so the Settings list view can show
        the RACE_A/B/C badge on each card."""
        await AthleteGoal.upsert_from_intervals(
            user_id=1,
            category="RACE_B",
            event_name="Olympic",
            event_date=date(2026, 6, 1),
            intervals_event_id=40,
            sport_type="triathlon",
        )
        out = await AthleteGoal.get_goals_for_settings(user_id=1, today=date(2026, 5, 9))
        assert len(out) == 1
        assert out[0].category == "RACE_B"

    @pytest.mark.asyncio
    async def test_per_user_scoping(self, _test_db):
        async with get_session() as session:
            session.add(User(id=2, chat_id="test_user_2", role="athlete"))
            await session.commit()

        await AthleteGoal.upsert_from_intervals(
            user_id=1,
            category="RACE_A",
            event_name="User1",
            event_date=date(2026, 9, 1),
            intervals_event_id=50,
            sport_type="run",
        )
        out1 = await AthleteGoal.get_goals_for_settings(user_id=1, today=date(2026, 5, 9))
        out2 = await AthleteGoal.get_goals_for_settings(user_id=2, today=date(2026, 5, 9))
        assert len(out1) == 1
        assert out2 == []


class TestDeactivateMissing:
    """`AthleteGoal.deactivate_missing` turns off the goals that Intervals.icu
    no longer returns (#544)."""

    OLDEST = date(2026, 5, 9)
    NEWEST = date(2028, 5, 8)
    STARTED_AT = datetime(2026, 5, 9, 12, 0, tzinfo=timezone.utc)

    async def _add(self, **kwargs) -> int:
        """Insert a goal of user 1 inside the period, synced before the start."""
        values = {
            "user_id": 1,
            "category": "RACE_A",
            "event_name": "Race",
            "event_date": date(2026, 9, 1),
            "sport_type": "run",
            "intervals_event_id": 10,
            "is_active": True,
            "synced_at": self.STARTED_AT - timedelta(days=1),
        }
        goal = AthleteGoal(**(values | kwargs))
        async with get_session() as session:
            session.add(goal)
            await session.commit()
        return goal.id

    async def _deactivate(self, event_ids: set[int]) -> list[int]:
        return await AthleteGoal.deactivate_missing(
            1, event_ids, oldest=self.OLDEST, newest=self.NEWEST, synced_at=self.STARTED_AT
        )

    async def _active_ids(self, user_id: int = 1) -> set[int]:
        return {g.id for g in await AthleteGoal.get_all(user_id) if g.is_active}

    async def test_only_missing_goal_is_deactivated(self, _test_db):
        kept = await self._add(intervals_event_id=10)
        missing = await self._add(intervals_event_id=11)

        assert await self._deactivate({10}) == [missing]
        assert await self._active_ids() == {kept}

    async def test_empty_answer_deactivates_the_whole_period(self, _test_db):
        """Both borders of the period belong to it; a row without `synced_at` counts."""
        ids = {
            await self._add(intervals_event_id=10, event_date=self.OLDEST),
            await self._add(intervals_event_id=11, event_date=self.NEWEST),
            await self._add(intervals_event_id=12, synced_at=None),
        }

        assert set(await self._deactivate(set())) == ids
        assert await self._active_ids() == set()

    @pytest.mark.parametrize(
        "kwargs",
        [
            pytest.param({"event_date": OLDEST - timedelta(days=1)}, id="past"),
            pytest.param({"event_date": NEWEST + timedelta(days=1)}, id="after-newest"),
            pytest.param({"intervals_event_id": None}, id="no-event-id"),
            pytest.param({"synced_at": STARTED_AT + timedelta(seconds=1)}, id="written-during-sync"),
        ],
    )
    async def test_goal_is_kept(self, _test_db, kwargs):
        goal_id = await self._add(**kwargs)

        assert await self._deactivate(set()) == []
        assert await self._active_ids() == {goal_id}

    async def test_other_user_is_kept(self, _test_db):
        async with get_session() as session:
            session.add(User(id=2, chat_id="test_user_2", role="athlete"))
            await session.commit()
        goal_id = await self._add(user_id=2)

        assert await self._deactivate(set()) == []
        assert await self._active_ids(user_id=2) == {goal_id}

    async def test_returned_race_keeps_ctl_targets(self, _test_db):
        targets = {"swim": 15, "ride": 35, "run": 25}
        goal_id = await self._add(ctl_target=75, per_sport_targets=targets)

        await self._deactivate(set())
        [goal] = await AthleteGoal.get_all(1)
        assert (goal.is_active, goal.ctl_target, goal.per_sport_targets) == (False, 75, targets)

        await AthleteGoal.upsert_from_intervals(
            user_id=1,
            category="RACE_A",
            event_name="Race",
            event_date=date(2026, 9, 1),
            intervals_event_id=10,
            sport_type="run",
        )
        [goal] = await AthleteGoal.get_all(1)
        assert goal.id == goal_id
        assert (goal.is_active, goal.ctl_target, goal.per_sport_targets) == (True, 75, targets)

    async def test_older_sync_does_not_reactivate(self, _test_db):
        """Both ways to deactivate a goal protect it from a sync that started earlier."""
        by_sync = await self._add(intervals_event_id=10)
        by_user = await self._add(intervals_event_id=11)
        await self._deactivate({11})
        await AthleteGoal.deactivate_by_id(by_user, 1)

        for event_id in (10, 11):
            goal = await AthleteGoal.upsert_from_intervals(
                user_id=1,
                category="RACE_B",
                event_name="Old answer",
                event_date=date(2026, 9, 1),
                intervals_event_id=event_id,
                sport_type="run",
                synced_at=self.STARTED_AT - timedelta(seconds=1),
            )
            assert goal.id in (by_sync, by_user)
            assert (goal.is_active, goal.category, goal.event_name) == (False, "RACE_A", "Race")

    async def test_inactive_goal_is_not_reported_again(self, _test_db):
        """It still gets the new `synced_at`, which protects it from an older sync."""
        await self._add(is_active=False)

        assert await self._deactivate(set()) == []
        [goal] = await AthleteGoal.get_all(1)
        assert (goal.is_active, goal.synced_at) == (False, self.STARTED_AT)


def test_upsert_waits_for_a_parallel_write(_test_db):
    """The older sync reads the row while the newer one has not committed yet: it
    must see the new `synced_at`, not the one before the commit."""
    started_at = datetime(2026, 5, 9, 12, 0, tzinfo=timezone.utc)

    def upsert(event_name: str, synced_at: datetime) -> None:
        AthleteGoal.upsert_from_intervals(
            user_id=1,
            category="RACE_A",
            event_name=event_name,
            event_date=date(2026, 9, 1),
            intervals_event_id=10,
            sport_type="run",
            synced_at=synced_at,
        )

    upsert("Race", started_at - timedelta(days=1))

    with ThreadPoolExecutor(max_workers=1) as pool, get_sync_session() as newer:
        goal = newer.query(AthleteGoal).one()
        goal.event_name = "Newer"
        goal.synced_at = started_at
        newer.flush()

        older = pool.submit(upsert, "Older", started_at - timedelta(hours=1))
        waiting = text(
            "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND wait_event_type = 'Lock'"
        )
        deadline = time.monotonic() + 10
        with get_sync_session() as monitor:
            while not monitor.scalar(waiting) and time.monotonic() < deadline:
                monitor.rollback()
                time.sleep(0.02)
        newer.commit()
        older.result(timeout=10)

    [goal] = AthleteGoal.get_all(1)
    assert (goal.event_name, goal.synced_at) == ("Newer", started_at)

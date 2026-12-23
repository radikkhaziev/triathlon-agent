"""Per-sport load is recalculated from the changed activity's day up to today (issue #486)."""

import threading
from datetime import date, timedelta
from unittest.mock import patch

import pytest
from sqlalchemy import func, select

import cli
from data.db import Activity, User, UserDTO, Wellness, get_sync_session
from data.metrics import calculate_sport_atl, calculate_sport_ctl
from tasks.actors.common import _SPORT_LOAD_LOCK_NAMESPACE, actor_after_activity_update, actor_recalc_sport_load
from tasks.dto import local_today


def _user() -> UserDTO:
    return UserDTO(id=1, chat_id="111", username="tester", athlete_id="i001")


def _add(*rows) -> None:
    with get_sync_session() as session:
        for row in rows:
            session.add(row)
            session.flush()
        session.commit()


def _activity(activity_id: str, dt: date, *, sport: str = "Ride", load: float = 100.0, user_id: int = 1) -> Activity:
    return Activity(
        id=activity_id, user_id=user_id, start_date_local=dt.isoformat(), type=sport, icu_training_load=load
    )


def _sport_info(sport: str = "Ride") -> dict[date, dict]:
    with get_sync_session() as session:
        rows = session.query(Wellness).filter_by(user_id=1).order_by(Wellness.date).all()
    return {date.fromisoformat(r.date): next((e for e in r.sport_info or [] if e["type"] == sport), {}) for r in rows}


class TestActorRecalcSportLoad:
    def test_backdated_activity_updates_each_later_day(self):
        today = local_today()
        days = [today - timedelta(days=i) for i in range(5, -1, -1)]
        _add(*[Wellness(user_id=1, date=d.isoformat(), sport_info=[{"type": "Ride", "eftp": 207.0}]) for d in days])
        old = _activity("old", days[0] - timedelta(days=30), load=80.0)
        _add(old)
        actor_recalc_sport_load(_user(), days[0])
        before = _sport_info()

        late = _activity("late", days[2])
        _add(late)
        actor_recalc_sport_load(_user(), days[2])

        after = _sport_info()
        assert [after[d] == before[d] for d in days] == [True, True, False, False, False, False]
        for d in days[2:]:
            assert after[d] == {
                "type": "Ride",
                "eftp": 207.0,
                "ctl": calculate_sport_ctl([old, late], as_of=d)["ride"],
                "atl": calculate_sport_atl([old, late], as_of=d)["ride"],
            }

    def test_range_start_uses_the_full_window(self):
        """The history before ``from_dt`` is loaded too, up to 200 days for the first day."""
        from_dt, to_dt = date(2026, 8, 1), date(2026, 8, 3)
        _add(*[Wellness(user_id=1, date=d.isoformat()) for d in (from_dt, to_dt)])
        edge = _activity("edge", from_dt - timedelta(days=200), load=5000.0)
        _add(edge)

        actor_recalc_sport_load(_user(), from_dt, to_dt)

        info = _sport_info()
        assert info[from_dt]["ctl"] == calculate_sport_ctl([edge], as_of=from_dt)["ride"] > 0
        assert info[to_dt]["ctl"] == 0.0

    def test_activity_dated_after_our_today(self):
        """An athlete east of Belgrade can already be in the next day."""
        tomorrow = local_today() + timedelta(days=1)
        _add(Wellness(user_id=1, date=tomorrow.isoformat()), _activity("ahead", tomorrow))

        actor_recalc_sport_load(_user(), tomorrow)

        assert _sport_info()[tomorrow]["ctl"] > 0

    def test_waits_for_another_run_before_reading_activities(self):
        """An activity saved while another run holds the lock is in the result."""
        dt = date(2026, 8, 1)
        _add(Wellness(user_id=1, date=dt.isoformat()))
        run = threading.Thread(target=actor_recalc_sport_load, args=(_user(), dt, dt))

        with get_sync_session() as holder:
            holder.execute(select(func.pg_advisory_xact_lock(_SPORT_LOAD_LOCK_NAMESPACE, 1)))
            run.start()
            run.join(timeout=1)
            assert run.is_alive()
            _add(_activity("late", dt))
            holder.commit()
        run.join(timeout=10)

        assert _sport_info()[dt]["ctl"] > 0

    def test_day_update_recalculates_one_day(self):
        with patch("tasks.actors.common.group") as group:
            actor_after_activity_update(_user(), date(2026, 8, 1))

        message = next(m for m in group.call_args.args[0] if m.actor_name == "actor_recalc_sport_load")
        assert message.kwargs["from_dt"] == message.kwargs["to_dt"] == date(2026, 8, 1)


class TestRecalcCommand:
    @pytest.fixture(autouse=True)
    def _users(self):
        """User 1 and the inactive user 2 have activities, user 3 has none."""
        _add(*[User(id=i, chat_id=f"u{i}", role="athlete", is_active=i != 2) for i in (2, 3)])
        _add(
            _activity("a1", date(2024, 5, 1)),
            _activity("a2", date(2026, 5, 1)),
            _activity("b1", date(2025, 2, 3), user_id=2),
        )

    def _run(self, *, user_id: int | None = None, days: int | None = None, dry_run: bool = False) -> dict[int, str]:
        with patch("cli.actor_recalc_sport_load") as actor:
            cli._recalc_sport_load(user_id=user_id, days=days, dry_run=dry_run)
        return {c.kwargs["user"].id: c.kwargs["from_dt"] for c in actor.send.call_args_list}

    def test_starts_at_the_first_activity_of_each_user(self):
        assert self._run() == {1: "2024-05-01", 2: "2025-02-03"}

    def test_user_and_days_narrow_the_range(self):
        assert self._run(user_id=2, days=10) == {2: (local_today() - timedelta(days=9)).isoformat()}

    def test_dry_run_sends_nothing(self, capsys):
        assert self._run(dry_run=True) == {}
        assert "user_id=2 2025-02-03" in capsys.readouterr().out

"""Tests for ATP Phase 3: Training Log."""

from datetime import date, timedelta

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError

from data.db import Activity, Race, TrainingLog, get_session, get_sync_session


async def _add_log(**fields) -> TrainingLog:
    row = TrainingLog(**fields)
    async with get_session() as session:
        session.add(row)
        await session.commit()
    return row


class TestTrainingLogCRUD:
    async def test_create_and_get(self, _test_db):
        row = await _add_log(
            user_id=1,
            date="2026-04-01",
            sport="Ride",
            source="humango",
            original_name="Z2 Endurance",
            original_duration_sec=3600,
            pre_recovery_score=78.0,
            pre_recovery_category="good",
            pre_hrv_status="green",
            pre_tsb=5.0,
        )
        assert row.id is not None
        assert row.source == "humango"
        assert row.pre_recovery_score == 78.0

        fetched = await TrainingLog.get_for_date(1, "2026-04-01")
        assert len(fetched) >= 1
        assert any(r.original_name == "Z2 Endurance" for r in fetched)

    async def test_get_range(self, _test_db):
        await _add_log(
            user_id=1,
            date=str(date.today()),
            source="none",
            pre_recovery_score=60.0,
            pre_recovery_category="moderate",
        )

        rows = await TrainingLog.get_range(user_id=1, days_back=7)
        assert len(rows) >= 1

    async def test_get_range_days_back_is_inclusive(self, _test_db):
        today = date.today()
        in_range_date = today - timedelta(days=6)
        out_of_range_date = today - timedelta(days=7)

        await _add_log(
            user_id=1,
            date=str(today),
            source="none",
            pre_recovery_score=60.0,
            pre_recovery_category="moderate",
        )
        await _add_log(
            user_id=1,
            date=str(in_range_date),
            source="none",
            pre_recovery_score=61.0,
            pre_recovery_category="moderate",
        )
        await _add_log(
            user_id=1,
            date=str(out_of_range_date),
            source="none",
            pre_recovery_score=62.0,
            pre_recovery_category="moderate",
        )

        rows = await TrainingLog.get_range(user_id=1, days_back=7)
        dates = {r.date for r in rows}
        assert str(today) in dates
        assert str(in_range_date) in dates
        assert str(out_of_range_date) not in dates

    async def test_update_actual(self, _test_db):
        row = await _add_log(
            user_id=1,
            date="2026-03-21",
            sport="Ride",
            source="humango",
            pre_recovery_score=80.0,
            pre_recovery_category="good",
        )

        updated = await TrainingLog.update(
            1,
            row.id,
            actual_activity_id="i12345",
            actual_sport="Ride",
            actual_duration_sec=3600,
            actual_avg_hr=142.0,
            actual_tss=65.0,
            compliance="followed_original",
        )
        assert updated.compliance == "followed_original"
        assert updated.actual_activity_id == "i12345"

    async def test_activity_has_one_row(self, _test_db):
        await _add_log(user_id=1, date="2026-03-21", source="humango", actual_activity_id="i1")
        with pytest.raises(IntegrityError):
            await _add_log(user_id=1, date="2026-03-22", source="none", actual_activity_id="i1")

    async def test_get_by_activity_ignores_the_date(self, _test_db):
        """The activity was moved to another day, the row was not."""
        row = await _add_log(user_id=1, date="2026-03-21", source="none", actual_activity_id="i1")
        assert (await TrainingLog.get_by_activity(1, "i1")).id == row.id
        assert await TrainingLog.get_by_activity(2, "i1") is None

    async def test_rows_without_an_activity_are_not_limited(self, _test_db):
        for _ in range(2):
            await _add_log(user_id=1, date="2026-03-21", source="none")
        assert len(await TrainingLog.get_for_date(1, "2026-03-21")) == 2

    async def test_unfilled_post(self, _test_db):
        past_date = str(date.today() - timedelta(days=2))
        row = await _add_log(
            user_id=1,
            date=past_date,
            sport="Run",
            source="adapted",
            pre_recovery_score=55.0,
            pre_recovery_category="moderate",
        )
        await TrainingLog.update(1, row.id, compliance="followed_adapted")

        unfilled = await TrainingLog.get_unfilled_post(user_id=1, dt=past_date)
        assert any(r.id == row.id for r in unfilled)

    async def test_update_post(self, _test_db):
        row = await _add_log(
            user_id=1,
            date="2026-03-23",
            sport="Swim",
            source="humango",
            pre_recovery_score=70.0,
            pre_recovery_category="good",
        )
        await TrainingLog.update(1, row.id, compliance="followed_original")

        updated = await TrainingLog.update(
            1,
            row.id,
            post_recovery_score=75.0,
            post_hrv_delta_pct=3.2,
            post_sleep_score=82.0,
            recovery_delta=5.0,
        )
        assert updated.post_recovery_score == 75.0
        assert updated.recovery_delta == 5.0


class TestComplianceDetection:
    def test_followed_original(self):
        from types import SimpleNamespace

        from tasks.utils import detect_compliance

        log = SimpleNamespace(
            source="humango",
            original_duration_sec=3600,
            adapted_duration_sec=None,
        )
        activity = SimpleNamespace(
            moving_time=3400,
            icu_training_load=65,
            average_hr=142,
        )
        assert detect_compliance(log, activity) == "followed_original"

    def test_followed_adapted(self):
        from types import SimpleNamespace

        from tasks.utils import detect_compliance

        log = SimpleNamespace(
            source="adapted",
            original_duration_sec=3600,
            adapted_duration_sec=2400,
        )
        activity = SimpleNamespace(
            moving_time=2500,
            icu_training_load=45,
            average_hr=135,
        )
        assert detect_compliance(log, activity) == "followed_adapted"

    def test_followed_ai(self):
        from types import SimpleNamespace

        from tasks.utils import detect_compliance

        log = SimpleNamespace(
            source="ai",
            original_duration_sec=2700,
            adapted_duration_sec=None,
        )
        activity = SimpleNamespace(
            moving_time=2800,
            icu_training_load=50,
            average_hr=138,
        )
        assert detect_compliance(log, activity) == "followed_ai"

    def test_modified(self):
        from types import SimpleNamespace

        from tasks.utils import detect_compliance

        log = SimpleNamespace(
            source="humango",
            original_duration_sec=3600,
            adapted_duration_sec=None,
        )
        activity = SimpleNamespace(
            moving_time=1200,  # way shorter
            icu_training_load=20,
            average_hr=120,
        )
        assert detect_compliance(log, activity) == "modified"


class TestUniqueActivityMigration:
    def test_one_row_per_activity_stays(self):
        """The test database has the index, so the test drops it in a transaction that is rolled back."""
        migration = ScriptDirectory.from_config(Config("alembic.ini")).get_revision("f3a4b5c6d7e8").module
        with get_sync_session() as session:
            session.add(Activity(id="race", user_id=1, start_date_local="2026-04-01"))
            session.flush()
            race = Race(user_id=1, activity_id="race", name="HM")
            session.add(race)
            session.flush()
            session.execute(text("DROP INDEX uq_training_log_user_activity"))
            # activity, source, race link, POST score, stays
            rows = [
                ("plan", "none", None, 50.0, False),
                ("plan", "humango", None, None, True),
                ("plan", "humango", None, None, False),
                ("post", "none", None, None, True),  # gets the POST score of the next row
                ("post", "none", None, 50.0, False),
                ("race", "humango", None, None, True),
                ("race", "none", race.id, None, False),
                ("single", "none", None, None, True),
                (None, "none", None, None, True),
                (None, "none", None, None, True),
            ]
            logs = [
                TrainingLog(
                    user_id=1,
                    date="2026-04-01",
                    actual_activity_id=activity_id,
                    source=source,
                    race_id=race_id,
                    pre_recovery_score=40.0,
                    post_recovery_score=score,
                )
                for activity_id, source, race_id, score, _ in rows
            ]
            session.add_all(logs)
            session.flush()

            other_day = TrainingLog(
                user_id=1, date="2026-04-02", actual_activity_id="race", source="none", post_recovery_score=60.0
            )
            session.add(other_day)
            session.flush()

            session.execute(text(migration._COPY_RACE_LINKS))
            session.execute(text(migration._COPY_POST_DATA))
            session.execute(text(migration._DELETE_EXTRA_ROWS))

            session.expire_all()
            left = {log.id: log for log in session.scalars(select(TrainingLog))}
            assert set(left) == {log.id for log, row in zip(logs, rows, strict=True) if row[-1]}
            assert (logs[5].race_id, logs[5].is_race) == (race.id, True)
            assert (logs[1].post_recovery_score, logs[1].recovery_delta) == (50.0, 10.0)
            assert logs[5].post_recovery_score is None  # the POST data of another day
            session.rollback()

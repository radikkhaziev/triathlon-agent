"""Tests for training log actors: actor_fill_training_log, actor_fill_training_log_post."""

import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import event, select

import data.db.common as db_common
from data.account_deletion import erase_user_data
from data.db import (
    Activity,
    ActivityDetail,
    AiWorkout,
    Race,
    ScheduledWorkout,
    TrainingLog,
    User,
    UserDTO,
    Wellness,
    get_sync_session,
)
from tasks.actors.training_log import actor_fill_training_log, actor_fill_training_log_post

_DT = date(2026, 4, 5)
_DT_STR = "2026-04-05"
_MODULE = "tasks.actors.training_log"


def _user(*, id: int = 1) -> UserDTO:
    return UserDTO(id=id, chat_id="111", username="tester", athlete_id="i001")


def _wellness_row(**overrides):
    row = MagicMock()
    row.hrv = overrides.get("hrv", 65.0)
    row.ctl = overrides.get("ctl", 55.0)
    row.atl = overrides.get("atl", 50.0)
    row.recovery_score = overrides.get("recovery_score", 75.0)
    row.recovery_category = overrides.get("recovery_category", "good")
    row.sleep_score = overrides.get("sleep_score", 72.0)
    return row


def _add(*rows) -> None:
    with get_sync_session() as session:
        session.add_all(rows)
        session.commit()


def _wellness() -> Wellness:
    return Wellness(user_id=1, date=_DT_STR, ctl=55.0, atl=50.0, recovery_score=75.0, recovery_category="good")


def _activity(activity_id: str, *, type: str = "Run", moving_time: int = 3600, **kw) -> Activity:
    return Activity(id=activity_id, user_id=1, start_date_local=_DT_STR, type=type, moving_time=moving_time, **kw)


def _event(event_id: int, *, type: str = "Run", name: str = "Easy Run", moving_time: int = 3600) -> ScheduledWorkout:
    return ScheduledWorkout(
        id=event_id,
        user_id=1,
        start_date_local=_DT_STR,
        category="WORKOUT",
        type=type,
        name=name,
        description="Zone 2",
        moving_time=moving_time,
    )


def _ai_workout(name: str, *, intervals_id: int | None = None, **kw) -> AiWorkout:
    return AiWorkout(
        user_id=1,
        date=_DT_STR,
        sport="Run",
        external_id=name,
        intervals_id=intervals_id,
        name=name,
        duration_minutes=60,
        **kw,
    )


def _logs() -> dict[str, TrainingLog]:
    """Log rows by activity. Fails if an activity has more than one row."""
    with get_sync_session() as session:
        rows = session.query(TrainingLog).all()
    logs = {row.actual_activity_id: row for row in rows}
    assert len(logs) == len(rows)
    return logs


def _plans() -> dict[str, tuple[str, str | None]]:
    return {aid: (row.source, row.original_name) for aid, row in _logs().items()}


def _run() -> None:
    actor_fill_training_log(_user(), _DT)


# ---------------------------------------------------------------------------
# actor_fill_training_log
# ---------------------------------------------------------------------------


class TestActorFillTrainingLog:
    """One row per activity with PRE and ACTUAL."""

    def test_no_activities(self):
        _add(_wellness(), _event(1))
        _run()
        assert _logs() == {}

    def test_no_wellness(self):
        _add(_activity("a1"))
        _run()
        assert _logs() == {}

    def test_second_run_adds_nothing(self):
        _add(_wellness(), _event(1), _activity("a1"))
        _run()
        _run()
        assert _plans() == {"a1": ("humango", "Easy Run")}

    def test_moved_activity_keeps_its_row(self):
        _add(_wellness(), _event(1), _activity("a1"))
        _add(TrainingLog(user_id=1, date="2026-04-04", sport="Run", source="none", actual_activity_id="a1"))
        _run()
        assert _logs()["a1"].date == "2026-04-04"

    def test_long_description_is_cut(self):
        workout = _event(1)
        workout.description = "x" * (TrainingLog.ORIGINAL_DESCRIPTION_MAX_LEN + 1)
        _add(_wellness(), workout, _activity("a1"))
        _run()
        assert len(_logs()["a1"].original_description) == TrainingLog.ORIGINAL_DESCRIPTION_MAX_LEN

    def test_day_is_locked_until_all_rows_are_written(self):
        """A commit between the rows would release the lock, and a parallel run would add its own rows."""
        locked = []

        def check_lock(*_):
            with get_sync_session() as session:
                free_row = session.execute(select(Wellness).with_for_update(skip_locked=True)).scalar_one_or_none()
            locked.append(free_row is None)

        _add(_wellness(), _activity("a1"), _activity("a2"))
        with patch(f"{_MODULE}._zone_label", side_effect=check_lock):
            _run()
        assert locked == [True, True]

    def test_fills_pre_and_actual(self):
        _add(_wellness(), _event(1, type="Ride", name="Z2", moving_time=5400))
        _add(_activity("a1", type="Ride", moving_time=5000, average_hr=145.0, icu_training_load=80.0))
        with patch(f"{_MODULE}._zone_label", return_value="Z2"):
            _run()

        row = _logs()["a1"]
        assert (row.source, row.original_name, row.original_duration_sec) == ("humango", "Z2", 5400)
        assert (row.pre_recovery_score, row.pre_tsb) == (75.0, 5.0)
        assert (row.actual_sport, row.actual_duration_sec, row.actual_max_zone_time) == ("Ride", 5000, "Z2")
        assert (row.actual_avg_hr, row.actual_tss) == (145.0, 80.0)
        assert row.compliance == "followed_original"

    def test_unplanned(self):
        _add(_wellness(), _event(1, type="Ride"), _activity("a1"))
        _run()
        row = _logs()["a1"]
        assert (row.source, row.original_name, row.compliance) == ("none", None, "unplanned")

    def test_race_row_is_linked(self):
        _add(_wellness(), _activity("a1", is_race=True))
        _run()
        with get_sync_session() as session:
            race = session.query(Race).one()
        assert race.activity_id == "a1"
        assert _logs()["a1"].race_id == race.id


class TestZoneLabel:
    """`actual_max_zone_time` follows the zone times that come after the row (issue #559)."""

    Z2 = [60, 1800, 600, 120, 30]
    Z4 = [60, 300, 600, 1800, 30]

    @staticmethod
    def _set_zone_times(zone_times: list | None) -> None:
        with get_sync_session() as session:
            session.merge(ActivityDetail(activity_id="a1", hr_zone_times=zone_times))
            session.commit()

    @staticmethod
    def _row() -> dict:
        log = _logs()["a1"]
        return {c.key: getattr(log, c.key) for c in TrainingLog.__mapper__.column_attrs}

    def test_new_row_gets_the_label(self):
        _add(_wellness(), _activity("a1"))
        self._set_zone_times(self.Z2)
        _run()
        assert self._row()["actual_max_zone_time"] == "Z2"

    @pytest.mark.parametrize("sport, column", [("Ride", "power_zone_times"), ("Swim", "pace_zone_times")])
    def test_label_uses_the_zones_of_the_sport(self, sport, column):
        _add(_wellness(), _activity("a1", type=sport))
        _add(ActivityDetail(activity_id="a1", hr_zone_times=self.Z2, **{column: self.Z4}))
        _run()
        assert self._row()["actual_max_zone_time"] == "Z4"

    def test_only_the_label_changes_when_the_zone_times_come_later(self):
        _add(_wellness(), _event(1), _activity("a1", average_hr=145.0, icu_training_load=80.0))
        _run()
        with get_sync_session() as session:
            log = session.query(TrainingLog).one()
            log.post_recovery_score, log.recovery_delta = 80.0, 5.0
            # A new run for these values would give another plan, compliance and PRE.
            session.get(ScheduledWorkout, 1).name = "Renamed"
            session.get(Activity, "a1").moving_time = 600
            session.query(Wellness).one().recovery_score = 10.0
            session.commit()
        before = self._row()
        assert before["actual_max_zone_time"] is None
        assert (before["source"], before["compliance"]) == ("humango", "followed_original")

        self._set_zone_times(self.Z2)
        _run()

        after = self._row()
        assert {key for key in after if after[key] != before[key]} - {"updated_at"} == {"actual_max_zone_time"}
        assert after["actual_max_zone_time"] == "Z2"

    def test_label_follows_changed_zone_times(self):
        _add(_wellness(), _activity("a1"))
        self._set_zone_times(self.Z2)
        _run()
        self._set_zone_times(self.Z4)
        _run()
        assert self._row()["actual_max_zone_time"] == "Z4"

    def test_label_is_updated_in_a_run_that_adds_a_row(self):
        _add(_wellness(), _activity("a1"))
        _run()
        self._set_zone_times(self.Z2)
        _add(_activity("a2"))
        _run()
        assert {aid: log.actual_max_zone_time for aid, log in _logs().items()} == {"a1": "Z2", "a2": None}

    @pytest.mark.parametrize("zone_times", [None, [], [0] * 5])
    def test_no_usable_zone_times(self, zone_times):
        _add(_wellness(), _activity("a1"))
        _run()
        self._set_zone_times(zone_times)
        _run()
        assert self._row()["actual_max_zone_time"] is None

    @pytest.mark.parametrize("zone_times", [None, [], [0] * 5])
    def test_label_stays_when_the_zone_times_disappear(self, zone_times):
        _add(_wellness(), _activity("a1"))
        self._set_zone_times(self.Z2)
        _run()
        self._set_zone_times(zone_times)
        _run()
        assert self._row()["actual_max_zone_time"] == "Z2"


class TestRaceDistance:
    """A race record gets the distance from details that come after it (issue #579)."""

    @staticmethod
    def _set_distance(distance: float | None) -> None:
        with get_sync_session() as session:
            session.merge(ActivityDetail(activity_id="a1", distance=distance))
            session.commit()

    @staticmethod
    def _race() -> Race:
        with get_sync_session() as session:
            return session.query(Race).one()

    def _values(self) -> tuple[float | None, float | None]:
        race = self._race()
        return race.distance_m, race.avg_pace_sec_km

    def test_details_before_the_record(self):
        _add(_wellness(), _activity("a1", moving_time=5400, is_race=True))
        self._set_distance(21230.0)
        _run()
        assert self._values() == (21230.0, 254.4)

    def test_details_after_the_record(self):
        _add(_wellness(), _activity("a1", moving_time=5400, is_race=True))
        _run()
        assert self._values() == (None, None)
        self._set_distance(21230.0)
        _run()
        assert self._values() == (21230.0, 254.4)

    def test_distance_of_the_athlete_stays(self):
        _add(_wellness(), _activity("a1", moving_time=5400, is_race=True))
        _add(Race(user_id=1, activity_id="a1", name="Half", distance_m=21097.0, avg_pace_sec_km=256.0))
        self._set_distance(21230.0)
        _run()
        _run()
        assert self._values() == (21097.0, 256.0)

    @pytest.mark.parametrize("distance", [None, 0.0])
    def test_details_without_a_distance(self, distance):
        _add(_wellness(), _activity("a1", is_race=True))
        _run()
        self._set_distance(distance)
        _run()
        assert self._values() == (None, None)

    def test_record_without_a_link_to_the_row(self):
        """`tag_race` creates the record after the row and does not link them."""
        _add(_wellness(), _activity("a1", moving_time=5400))
        _run()
        _add(Race(user_id=1, activity_id="a1", name="Half"))
        self._set_distance(21230.0)
        _run()
        assert _logs()["a1"].race_id is None
        assert self._values() == (21230.0, 254.4)

    def test_record_before_the_row(self):
        _add(_wellness(), _activity("a1", moving_time=5400, is_race=True))
        _add(Race(user_id=1, activity_id="a1", name="Half"))
        self._set_distance(21230.0)
        _run()
        assert _logs()["a1"].race_id == self._race().id
        assert self._values() == (21230.0, 254.4)

    def test_day_without_wellness(self):
        _add(_activity("a1", moving_time=5400, is_race=True))
        _add(Race(user_id=1, activity_id="a1", name="Half"))
        self._set_distance(21230.0)
        _run()
        assert _logs() == {}
        assert self._values() == (21230.0, 254.4)

    def test_distance_that_the_athlete_sets_during_the_run_stays(self):
        _add(_wellness(), _activity("a1", moving_time=5400, is_race=True))
        _add(Race(user_id=1, activity_id="a1", name="Half"))
        self._set_distance(21230.0)
        with ThreadPoolExecutor(1) as pool, get_sync_session() as session:
            race = session.query(Race).one()
            race.distance_m, race.avg_pace_sec_km = 21097.0, 256.0
            session.flush()
            run = pool.submit(_run)
            time.sleep(0.5)  # time to reach the lock
            assert not run.done()
            session.commit()
            run.result(timeout=10)
        assert self._values() == (21097.0, 256.0)


class TestParallelDeletion:
    """The other operation starts in the middle of a run and must wait for its end."""

    @pytest.fixture(autouse=True)
    def _lock_timeout(self):
        """A hang must fail the test, not stop the test run."""

        def set_timeout(connection, _):
            with connection.cursor() as cursor:
                cursor.execute("SET lock_timeout = '10s'")
            connection.commit()

        event.listen(db_common._sync_engine, "connect", set_timeout)

    def _run_with(self, other) -> None:
        with ThreadPoolExecutor(1) as pool:
            started = []

            def start_other(*_):
                if not started:
                    started.append(pool.submit(other))
                    time.sleep(0.5)  # time to reach the lock

            with patch(f"{_MODULE}._zone_label", side_effect=start_other):
                _run()
            started[0].result(timeout=10)

    def test_erasure_of_the_user_data(self):
        _add(_wellness(), _activity("a1", is_race=True))
        with get_sync_session() as session:
            session.get(User, 1).data_erasure_requested_at = datetime.now(timezone.utc)
            session.commit()

        self._run_with(lambda: erase_user_data(1))

        with get_sync_session() as session:
            assert [session.query(model).count() for model in (TrainingLog, Race, Activity, Wellness)] == [0] * 4

    def test_deletion_of_the_activity_with_the_plan(self):
        _add(_wellness(), _event(1), _activity("a1"), _activity("a2", moving_time=1200))

        self._run_with(lambda: Activity.delete_for_user(1, "a1"))
        assert _logs() == {}

        _run()
        assert _plans() == {"a2": ("humango", "Easy Run")}


class TestPlanMatching:
    """One planned workout gets at most one row (issue #536)."""

    def test_second_activity_in_a_later_run_is_unplanned(self):
        _add(_wellness(), _event(1), _activity("a1", moving_time=1200))
        _run()
        _add(_activity("a2", paired_event_id=1))
        _run()

        logs = _logs()
        assert _plans() == {"a1": ("humango", "Easy Run"), "a2": ("none", None)}
        assert logs["a2"].compliance == "unplanned"

    def test_paired_activity_gets_the_plan(self):
        _add(_wellness(), _event(1), _activity("a1"), _activity("a2", moving_time=1200, paired_event_id=1))
        _run()
        assert _plans() == {"a1": ("none", None), "a2": ("humango", "Easy Run")}

    @pytest.mark.parametrize("paired_event_id", [None, 1])
    def test_longest_activity_gets_the_plan(self, paired_event_id):
        _add(_wellness(), _event(1))
        _add(*(_activity(f"a{i}", moving_time=i * 1000, paired_event_id=paired_event_id) for i in (1, 3, 2)))
        _run()
        assert _plans() == {"a1": ("none", None), "a2": ("none", None), "a3": ("humango", "Easy Run")}

    def test_paired_activity_takes_its_own_event(self):
        _add(_wellness(), _event(1, name="Easy"), _event(2, name="Tempo"))
        _add(_activity("a1", paired_event_id=2), _activity("a2", moving_time=1200))
        _run()
        assert _plans() == {"a1": ("humango", "Tempo"), "a2": ("humango", "Easy")}

    @pytest.mark.parametrize("runs", [1, 2])
    def test_second_part_does_not_take_another_plan(self, runs):
        _add(_wellness(), _event(1, name="Easy"), _event(2, name="Tempo"), _activity("a1", paired_event_id=1))
        if runs == 2:
            _run()
        _add(_activity("a2", moving_time=1200, paired_event_id=1))
        _run()
        assert _plans() == {"a1": ("humango", "Easy"), "a2": ("none", None)}

    def test_pairing_with_an_event_of_another_day_is_ignored(self):
        _add(_wellness(), _event(1), _activity("a1", paired_event_id=999))
        _run()
        assert _plans() == {"a1": ("humango", "Easy Run")}

    def test_two_workouts_with_one_name_in_two_runs(self):
        _add(_wellness(), _event(1), _event(2), _activity("a1", paired_event_id=2))
        _run()
        _add(_activity("a2", paired_event_id=1))
        _run()
        assert _plans() == {"a1": ("humango", "Easy Run"), "a2": ("humango", "Easy Run")}

    def test_unpaired_row_leaves_the_workout_to_its_paired_activity(self):
        _add(_wellness(), _event(1), _event(2), _activity("a1"))
        _run()
        _add(_activity("a2", paired_event_id=1))
        _run()
        assert _plans() == {"a1": ("humango", "Easy Run"), "a2": ("humango", "Easy Run")}

    def test_renamed_workout_stays_taken(self):
        _add(_wellness(), _event(1), _activity("a1"))
        _run()
        with get_sync_session() as session:
            session.get(ScheduledWorkout, 1).name = "Renamed"
            session.commit()
        _add(_activity("a2"))
        _run()
        assert _plans() == {"a1": ("humango", "Easy Run"), "a2": ("none", None)}

    def test_row_of_a_deleted_workout_holds_no_other_plan(self):
        _add(_wellness(), _event(1, name="Easy"), _event(2, name="Tempo"), _activity("a1", paired_event_id=1))
        _run()
        with get_sync_session() as session:
            session.delete(session.get(ScheduledWorkout, 1))
            session.commit()
        _add(_activity("a2", paired_event_id=2))
        _run()
        assert _plans() == {"a1": ("humango", "Easy"), "a2": ("humango", "Tempo")}

    def test_old_duplicate_rows_hold_one_plan(self):
        _add(_wellness(), _event(1, name="Easy"), _event(2, name="Tempo"))
        for aid in ("a1", "a2"):
            _add(_activity(aid))
            _add(
                TrainingLog(
                    user_id=1, date=_DT_STR, sport="Run", source="humango", original_name="Easy", actual_activity_id=aid
                )
            )
        _add(_activity("a3"))
        _run()
        assert _plans()["a3"] == ("humango", "Tempo")

    def test_ai_workout_moved_to_another_day_is_not_a_plan_of_the_old_day(self):
        moved = _event(1, name="AI: Tempo")
        moved.start_date_local = "2026-04-06"
        _add(_wellness(), moved, _ai_workout("Tempo", intervals_id=1), _activity("a1"))
        _run()
        assert _plans() == {"a1": ("none", None)}

    def test_ai_workout_of_a_removed_event_is_not_a_plan(self):
        """The athlete deleted the event or moved it out of the synced dates."""
        _add(_wellness(), _event(1, name="AI: Tempo"), _ai_workout("Tempo", intervals_id=1), _activity("a1"))
        ScheduledWorkout.save_bulk(1, [], oldest=_DT, newest=_DT)
        _run()
        assert _plans() == {"a1": ("none", None)}

    @pytest.mark.parametrize("runs", [1, 2])
    def test_ai_workout_shares_the_plan_of_its_event(self, runs):
        _add(_wellness(), _event(1, name="Event name"), _ai_workout("AI name", intervals_id=1), _activity("a1"))
        if runs == 2:
            _run()
        _add(_activity("a2", moving_time=1200))
        _run()
        assert _plans() == {"a1": ("humango", "Event name"), "a2": ("none", None)}

    @pytest.mark.parametrize("intervals_id", [None, 5])
    def test_ai_workout_without_an_event(self, intervals_id):
        """5: the event is not in our calendar yet."""
        _add(
            _wellness(),
            _ai_workout("AI name", intervals_id=intervals_id),
            _activity("a1"),
            _activity("a2", moving_time=1200),
        )
        _run()
        assert _plans() == {"a1": ("ai", "AI name"), "a2": ("none", None)}
        assert _logs()["a1"].compliance == "followed_ai"

    def test_pairing_with_an_event_that_is_not_synced_yet(self):
        _add(_wellness(), _event(1, name="Easy"), _ai_workout("Tempo", intervals_id=5))
        _add(_activity("a1", paired_event_id=5))
        _run()
        assert _plans() == {"a1": ("ai", "Tempo")}

    def test_pairing_with_an_adaptation_that_is_not_synced_yet(self):
        _add(_wellness(), _event(1, name="AI: Strides"), _event(10, name="Long"))
        _add(_ai_workout("Strides", intervals_id=1), _ai_workout("Short", intervals_id=20, rationale="adapted"))
        _add(_activity("a1", paired_event_id=20))
        _run()
        assert _plans() == {"a1": ("adapted", "Long")}

    @pytest.mark.parametrize("runs", [1, 2])
    @pytest.mark.parametrize("paired_event_id", [None, 10, 20])
    def test_adaptation_is_an_event_next_to_the_original(self, paired_event_id, runs):
        """`suggest_workout` pushes a new event, so the day has two events and one plan."""
        _add(_wellness(), _event(10, name="Long", moving_time=7200), _event(20, name="AI: Z2 short"))
        _add(_ai_workout("Z2 short", intervals_id=20, rationale="Adapted: low recovery"))
        _add(_activity("a1", paired_event_id=paired_event_id))
        if runs == 2:
            _run()
        _add(_activity("a2", moving_time=1200))
        _run()

        assert _plans() == {"a1": ("adapted", "Long"), "a2": ("none", None)}
        row = _logs()["a1"]
        assert (row.original_duration_sec, row.adapted_name, row.compliance) == (7200, "Z2 short", "followed_adapted")

    def test_adaptation_leaves_the_plan_of_another_ai_workout(self):
        _add(_wellness(), _event(1, name="AI: Strides"), _event(10, name="Long"), _event(20, name="AI: Short"))
        _add(_ai_workout("Strides", intervals_id=1), _ai_workout("Short", intervals_id=20, rationale="adapted"))
        _add(_activity("a1", paired_event_id=1), _activity("a2", paired_event_id=20))
        _run()
        assert _plans() == {"a1": ("humango", "AI: Strides"), "a2": ("adapted", "Long")}

    def test_adapted_workout_without_an_original(self):
        _add(_wellness(), _event(1, moving_time=7200), _activity("a1"), _activity("a2", moving_time=1200))
        _add(_ai_workout("Shorter", intervals_id=1, rationale="Adapted: low recovery"))
        _run()
        assert _plans() == {"a1": ("adapted", "Easy Run"), "a2": ("none", None)}
        row = _logs()["a1"]
        assert (row.adapted_name, row.adapted_duration_sec, row.compliance) == ("Shorter", 3600, "followed_adapted")


# ---------------------------------------------------------------------------
# actor_fill_training_log_post
# ---------------------------------------------------------------------------


class TestActorFillTrainingLogPost:
    """actor_fill_training_log_post fills POST outcome from next day's wellness."""

    def test_returns_early_when_no_wellness(self):
        user = _user()
        with patch(f"{_MODULE}.Wellness.get", return_value=None):
            actor_fill_training_log_post(user.model_dump(), _DT)

    def test_returns_early_when_no_unfilled(self):
        user = _user()
        with (
            patch(f"{_MODULE}.Wellness.get", return_value=_wellness_row()),
            patch(f"{_MODULE}.TrainingLog.get_unfilled_post", return_value=[]),
        ):
            actor_fill_training_log_post(user.model_dump(), _DT)

    def test_fills_post_recovery_delta(self):
        user = _user()
        wellness = _wellness_row(recovery_score=80.0, hrv=70.0)

        yesterday_log = MagicMock()
        yesterday_log.id = 42
        yesterday_log.pre_recovery_score = 70.0

        hrv_mock = MagicMock(rmssd_7d=60.0)
        rhr_mock = MagicMock(rhr_today=65.0)

        with (
            patch(f"{_MODULE}.Wellness.get", return_value=wellness),
            patch(f"{_MODULE}.TrainingLog.get_unfilled_post", return_value=[yesterday_log]),
            patch(f"{_MODULE}.HrvAnalysis.get", return_value=hrv_mock),
            patch(f"{_MODULE}.RhrAnalysis.get", return_value=rhr_mock),
            patch(f"{_MODULE}.ActivityHrv.get_for_date", return_value=[]),
            patch(f"{_MODULE}.TrainingLog.update") as mock_update,
        ):
            actor_fill_training_log_post(user.model_dump(), _DT)

        mock_update.assert_called_once()
        kwargs = mock_update.call_args[1]
        assert kwargs["post_recovery_score"] == 80.0
        assert kwargs["recovery_delta"] == 10.0

    def test_fills_post_sleep_score(self):
        user = _user()
        wellness = _wellness_row(sleep_score=85.0)

        log = MagicMock()
        log.id = 1
        log.pre_recovery_score = 60.0

        hrv_mock = MagicMock(rmssd_7d=50.0)
        rhr_mock = MagicMock(rhr_today=68.0)

        with (
            patch(f"{_MODULE}.Wellness.get", return_value=wellness),
            patch(f"{_MODULE}.TrainingLog.get_unfilled_post", return_value=[log]),
            patch(f"{_MODULE}.HrvAnalysis.get", return_value=hrv_mock),
            patch(f"{_MODULE}.RhrAnalysis.get", return_value=rhr_mock),
            patch(f"{_MODULE}.ActivityHrv.get_for_date", return_value=[]),
            patch(f"{_MODULE}.TrainingLog.update") as mock_update,
        ):
            actor_fill_training_log_post(user.model_dump(), _DT)

        kwargs = mock_update.call_args[1]
        assert kwargs["post_sleep_score"] == 85.0

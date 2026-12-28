"""Data deletion on request: what goes, what stays, whose data is touched."""

import threading
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import event

import data.account_deletion as account_deletion
import data.db.common as db_common
from data.account_deletion import ERASED_BY_ACTIVITY, ERASED_BY_USER, KEPT, erase_user_data
from data.db import (
    Activity,
    ActivityAchievement,
    ActivityDetail,
    ActivityHrv,
    ActivityWeather,
    ApiUsageDaily,
    ChatTurn,
    MoodCheckin,
    Race,
    RacePlan,
    RacePlanCompliance,
    StarTransaction,
    TrainingLog,
    User,
    UserFact,
    Wellness,
    WellnessLog,
    WorkoutCard,
    get_sync_session,
)
from data.db.common import Base
from data.workout_pages import workout_page_name

_DT = "2026-11-18"
_NOW = datetime(2026, 12, 19, tzinfo=timezone.utc)


def _add(*rows) -> None:
    with get_sync_session() as session:
        for row in rows:
            session.add(row)
            session.flush()
        session.commit()


def _count(model, user_id: int) -> int:
    with get_sync_session() as session:
        if model in ERASED_BY_ACTIVITY:
            return session.query(model).filter(model.activity_id.like(f"u{user_id}-%")).count()
        return session.query(model).filter(model.user_id == user_id).count()


def _seed(user_id: int, fit_dir: Path) -> Path:
    """A user with every foreign-key chain that dictates the deletion order."""
    aid = f"u{user_id}-a1"
    fit = fit_dir / f"{aid}.fit"
    fit.write_bytes(b"fit")
    race = Race(user_id=user_id, activity_id=aid, name="HM")
    _add(Activity(id=aid, user_id=user_id, start_date_local=_DT, type="Run", fit_file_path=str(fit)), race)
    plan = RacePlan(user_id=user_id, payload={}, model_version="test", generated_at=_NOW)
    _add(plan)
    _add(
        RacePlanCompliance(race_plan_id=plan.id, race_id=race.id, user_id=user_id, leg_name="run"),
        TrainingLog(user_id=user_id, date=_DT, sport="Run", source="none", actual_activity_id=aid, race_id=race.id),
        ActivityDetail(activity_id=aid),
        ActivityHrv(activity_id=aid, activity_type="Run", processing_status="processed"),
        ActivityWeather(activity_id=aid),
        ActivityAchievement(user_id=user_id, activity_id=aid, achievement_id="p1", type="BEST_POWER"),
        Wellness(user_id=user_id, date=_DT),
        WellnessLog(user_id=user_id, date=_DT, event="update"),
        MoodCheckin(user_id=user_id, energy=3),
        ChatTurn(
            user_id=user_id,
            source="text",
            has_image=False,
            tool_calls=[],
            tool_groups=[],
            model="m",
            prompt_hash="h",
            latency_ms=1,
        ),
        StarTransaction(user_id=user_id, amount=50, charge_id=f"c{user_id}", payload="donate"),
        ApiUsageDaily(user_id=user_id, date=_DT),
    )
    return fit


_SEEDED = (
    Activity,
    Race,
    RacePlan,
    RacePlanCompliance,
    TrainingLog,
    ActivityDetail,
    ActivityHrv,
    ActivityWeather,
    ActivityAchievement,
    Wellness,
    WellnessLog,
    MoodCheckin,
    ChatTurn,
)


@pytest.fixture()
def avatar_dir(tmp_path, monkeypatch) -> Path:
    monkeypatch.setattr(account_deletion, "avatar_path", lambda chat_id: str(tmp_path / f"{chat_id}.png"))
    return tmp_path


def _request_erasure(user_id: int) -> None:
    with get_sync_session() as session:
        session.get(User, user_id).data_erasure_requested_at = _NOW
        session.commit()


def test_erases_one_user_and_leaves_the_other(avatar_dir):
    _add(User(id=2, chat_id="222", role="athlete"), User(id=22, chat_id="2222", role="athlete"))
    fit_2, fit_22 = _seed(2, avatar_dir), _seed(22, avatar_dir)
    avatar_2, avatar_22 = avatar_dir / "222.png", avatar_dir / "2222.png"
    avatar_2.write_bytes(b"png")
    avatar_22.write_bytes(b"png")
    _request_erasure(2)

    assert erase_user_data(2) is True

    assert {m.__tablename__: _count(m, 2) for m in _SEEDED} == {m.__tablename__: 0 for m in _SEEDED}
    assert {m.__tablename__: _count(m, 22) for m in _SEEDED} == {m.__tablename__: 1 for m in _SEEDED}
    assert [_count(m, 2) for m in KEPT] == [1, 1]
    assert not fit_2.exists() and not avatar_2.exists()
    assert fit_22.exists() and avatar_22.exists()


def test_repeated_run_does_not_touch_the_new_account(avatar_dir):
    _add(User(id=2, chat_id="222", role="athlete"))
    _request_erasure(2)
    assert erase_user_data(2) is True

    _add(Wellness(user_id=2, date=_DT))

    assert erase_user_data(2) is False
    assert _count(Wellness, 2) == 1


def test_nothing_is_erased_without_a_request(avatar_dir):
    _add(User(id=2, chat_id="222", role="athlete"), Wellness(user_id=2, date=_DT))

    assert erase_user_data(2) is False
    assert _count(Wellness, 2) == 1


def test_missing_files_do_not_stop_the_erasure(avatar_dir):
    _add(User(id=2, chat_id="222", role="athlete"))
    _seed(2, avatar_dir).unlink()
    _request_erasure(2)

    assert erase_user_data(2) is True
    assert _count(Activity, 2) == 0


def test_workout_pages_go_unless_another_athlete_shares_them(avatar_dir, monkeypatch):
    monkeypatch.setattr(account_deletion, "WORKOUT_PAGES_DIR", avatar_dir)
    own, shared = (avatar_dir / workout_page_name(_DT, name) for name in ("Own", "Shared"))
    own.write_text("page")
    shared.write_text("page")
    _add(
        User(id=2, chat_id="222", role="athlete"),
        User(id=22, chat_id="2222", role="athlete"),
        WorkoutCard(user_id=2, date=_DT, name="Own", exercises=[]),
        WorkoutCard(user_id=2, date=_DT, name="Shared", exercises=[]),
        WorkoutCard(user_id=22, date=_DT, name="Shared", exercises=[]),
    )
    _request_erasure(2)

    assert erase_user_data(2) is True

    assert not own.exists()
    assert shared.exists()


@pytest.fixture()
def lock_timeout() -> None:
    """A hang must fail the test, not stop the test run."""

    def set_timeout(connection):
        connection.exec_driver_sql("SET LOCAL lock_timeout = '10s'")

    event.listen(db_common._sync_engine, "begin", set_timeout)


@contextmanager
def _paused_before(statement: str) -> Iterator[tuple[threading.Event, Callable[[], None]]]:
    """Stop the first query that starts with ``statement`` until ``release`` is called."""
    reached, released = threading.Event(), threading.Event()

    def pause(conn, cursor, sql, *_):
        if sql.startswith(statement) and not reached.is_set():
            reached.set()
            released.wait(10)

    event.listen(db_common._sync_engine, "before_cursor_execute", pause)
    try:
        yield reached, released.set
    finally:
        released.set()


def _is_request_open(user_id: int) -> bool:
    with get_sync_session() as session:
        return session.get(User, user_id).data_erasure_requested_at is not None


class TestParallelFactSave:
    """``save_with_cap`` and ``erase_user_data`` lock ``users`` first, so they cannot deadlock (#548)."""

    @pytest.fixture(autouse=True)
    def _user_with_a_fact(self, avatar_dir, lock_timeout):
        """Without an active fact in the topic the save locks no row of ``user_facts``."""
        _add(User(id=2, chat_id="222", role="athlete"))
        self._save("old fact")

    @staticmethod
    def _save(fact: str = "new fact") -> None:
        UserFact.save_with_cap(2, "job", fact)

    def test_erasure_starts_during_a_save(self):
        with ThreadPoolExecutor(2) as pool, _paused_before("INSERT INTO user_facts") as (reached, release):
            save = pool.submit(self._save)
            assert reached.wait(5)
            _request_erasure(2)
            erasure = pool.submit(erase_user_data, 2)
            wait([erasure], timeout=0.5)  # time to reach the lock
            release()
            save.result(timeout=15)
            assert erasure.result(timeout=15) is True

        assert _count(UserFact, 2) == 0
        assert not _is_request_open(2)

    def test_save_starts_during_an_erasure(self):
        User.erase_personal_data(2)
        with ThreadPoolExecutor(2) as pool, _paused_before("DELETE FROM user_facts") as (reached, release):
            erasure = pool.submit(erase_user_data, 2)
            assert reached.wait(5)
            save = pool.submit(self._save)
            wait([save], timeout=0.5)  # time to reach the lock
            release()
            assert erasure.result(timeout=15) is True
            with pytest.raises(ValueError, match="user is not active"):
                save.result(timeout=15)

        assert _count(UserFact, 2) == 0
        assert not _is_request_open(2)


class TestParallelActivityDeletion:
    """``delete_for_user`` and ``erase_user_data`` lock ``users`` first, so they cannot deadlock (#568)."""

    _AID = "u2-a1"
    _ERASED = (Activity, TrainingLog, ActivityDetail, ActivityHrv)

    @pytest.fixture(autouse=True)
    def _activity_with_derived_rows(self, avatar_dir, lock_timeout):
        """Without the derived rows the deletion waits for nothing. A race would stop it before them."""
        _add(
            User(id=2, chat_id="222", role="athlete"),
            Activity(id=self._AID, user_id=2, start_date_local=_DT, type="Run"),
            TrainingLog(user_id=2, date=_DT, sport="Run", source="none", actual_activity_id=self._AID),
            ActivityDetail(activity_id=self._AID),
            ActivityHrv(activity_id=self._AID, activity_type="Run", processing_status="processed"),
        )

    def _delete(self) -> date | None:
        return Activity.delete_for_user(2, self._AID)

    def _assert_all_erased(self) -> None:
        assert [_count(model, 2) for model in self._ERASED] == [0] * len(self._ERASED)
        assert not _is_request_open(2)

    def test_erasure_starts_during_a_deletion(self):
        with ThreadPoolExecutor(2) as pool, _paused_before("DELETE FROM training_log") as (reached, release):
            deletion = pool.submit(self._delete)
            assert reached.wait(5)
            _request_erasure(2)
            erasure = pool.submit(erase_user_data, 2)
            assert not wait([erasure], timeout=0.5).done  # it waits for the user row
            release()
            assert deletion.result(timeout=15) == date.fromisoformat(_DT)
            assert erasure.result(timeout=15) is True

        self._assert_all_erased()

    def test_deletion_starts_during_an_erasure(self):
        User.erase_personal_data(2)
        with ThreadPoolExecutor(2) as pool, _paused_before("DELETE FROM training_log") as (reached, release):
            erasure = pool.submit(erase_user_data, 2)
            assert reached.wait(5)
            deletion = pool.submit(self._delete)
            assert not wait([deletion], timeout=0.5).done  # it waits for the user row
            release()
            assert erasure.result(timeout=15) is True
            assert deletion.result(timeout=15) is None

        self._assert_all_erased()


async def test_only_old_open_requests_are_overdue():
    now = datetime.now(timezone.utc)
    _add(
        User(id=2, chat_id="222", role="athlete", data_erasure_requested_at=now - timedelta(minutes=11)),
        User(id=3, chat_id="333", role="athlete", data_erasure_requested_at=now - timedelta(minutes=2)),
        User(id=4, chat_id="444", role="athlete"),
    )

    assert [u.id for u in await User.list_overdue_erasures(10)] == [2]


def test_every_table_with_athlete_data_has_a_decision():
    """A new table must be added to ERASED_BY_USER, ERASED_BY_ACTIVITY or KEPT."""
    decided = {m.__tablename__ for m in (*ERASED_BY_USER, *ERASED_BY_ACTIVITY, *KEPT)}
    owned = {
        table.name
        for table in Base.metadata.sorted_tables
        if "user_id" in table.columns
        or any(fk.column.table.name in ("users", "activities") for fk in table.foreign_keys)
    }
    assert owned == decided


async def test_personal_fields_are_cleared_and_the_row_stays():
    _add(
        User(
            id=2,
            chat_id="222",
            role="athlete",
            language="en",
            username="nick",
            display_name="Name",
            age=40,
            sports=["run"],
            timezone="Asia/Tokyo",
            athlete_id="i2",
            mcp_token="token",
            intervals_access_token_encrypted="secret",
            intervals_oauth_scope="ACTIVITY:WRITE",
            bot_chat_initialized=True,
        )
    )

    await User.erase_personal_data(2)

    user = await User.get_by_id(2)
    cleared = ("username", "display_name", "age", "sports", "timezone", "athlete_id", "mcp_token")
    assert [getattr(user, name) for name in cleared] == [None] * len(cleared)
    assert user.intervals_access_token_encrypted is None and user.intervals_oauth_scope is None
    assert (user.is_active, user.bot_chat_initialized) == (False, False)
    assert user.data_erasure_requested_at is not None
    assert (user.chat_id, user.role, user.language) == ("222", "athlete", "en")


async def test_settings_sync_that_was_running_does_not_bring_the_time_zone_back():
    _add(User(id=2, chat_id="222", role="athlete", athlete_id="i2"))
    await User.set_timezone(2, "Asia/Tokyo")
    assert await User.get_timezone(2) == "Asia/Tokyo"
    await User.erase_personal_data(2)

    await User.set_timezone(2, "Asia/Tokyo")

    assert await User.get_timezone(2) is None


async def test_mini_app_request_does_not_bring_the_name_back():
    _add(User(id=2, chat_id="222", role="athlete", username="nick", display_name="Name"))
    await User.erase_personal_data(2)

    user = await User.get_or_create_from_telegram(chat_id="222", username="nick", display_name="Name")

    assert (user.username, user.display_name) == (None, None)

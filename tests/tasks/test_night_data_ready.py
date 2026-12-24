"""Tests for the conditions of the morning report: ``night_data_ready`` (#553) and ``today_vitals_missing`` (#564)."""

from datetime import date, timedelta

import pytest

from data.db import User, Wellness, get_sync_session
from tasks.actors._constants import NIGHT_DATA_LOOKBACK_DAYS
from tasks.actors.common import night_data_ready, today_vitals_missing

_TODAY = date(2026, 12, 24)


def _ready(*, score_days_ago: int | None = None, score_user_id: int = 1, **today) -> bool:
    """Save today's row and, if asked, an earlier row with a sleep score, then check today's row."""
    row = Wellness(user_id=1, date=_TODAY.isoformat(), **{"recovery_score": 57.0, **today})
    with get_sync_session() as session:
        session.add(row)
        if score_days_ago is not None:
            dt = _TODAY - timedelta(days=score_days_ago)
            session.add(Wellness(user_id=score_user_id, date=dt.isoformat(), sleep_score=70.0))
        session.commit()
        return night_data_ready(row, session=session)


def test_sleep_score_is_enough():
    assert _ready(sleep_score=68.0) is True


def test_duration_is_enough_without_score_history():
    """COROS: the watch sends the duration, but no score."""
    assert _ready(sleep_secs=28000) is True


@pytest.mark.parametrize("days_ago", [1, NIGHT_DATA_LOOKBACK_DAYS])
def test_duration_is_not_enough_with_score_history(days_ago):
    """Garmin: a partial duration can arrive in the night, before the score."""
    assert _ready(sleep_secs=8880, score_days_ago=days_ago) is False


def test_score_older_than_the_window_does_not_count():
    assert _ready(sleep_secs=28000, score_days_ago=NIGHT_DATA_LOOKBACK_DAYS + 1) is True


def test_score_of_another_user_does_not_count():
    with get_sync_session() as session:
        session.add(User(id=2, chat_id="other_user"))
        session.commit()
    assert _ready(sleep_secs=28000, score_days_ago=1, score_user_id=2) is True


@pytest.mark.parametrize("sleep_secs", [None, 0])
def test_not_ready_without_sleep_data(sleep_secs):
    assert _ready(sleep_secs=sleep_secs) is False


@pytest.mark.parametrize("sleep", [{"sleep_score": 68.0}, {"sleep_secs": 28000}])
def test_not_ready_without_recovery_score(sleep):
    assert _ready(recovery_score=None, **sleep) is False


_VITALS = {"hrv": 60.0, "resting_hr": 48}


def _missing(*, history: dict | None = None, days_ago: int = 1, history_user_id: int = 1, **today) -> bool:
    """Save today's row with a sleep score and, if asked, an earlier row, then check today's row."""
    row = Wellness(user_id=1, date=_TODAY.isoformat(), sleep_score=81.0, recovery_score=68.6, **today)
    with get_sync_session() as session:
        session.add(row)
        if history is not None:
            dt = _TODAY - timedelta(days=days_ago)
            session.add(Wellness(user_id=history_user_id, date=dt.isoformat(), **history))
        session.commit()
        return today_vitals_missing(row, session=session)


@pytest.mark.parametrize("today", [{}, {"hrv": 60.0}, {"resting_hr": 48}, {"hrv": 0.0, "resting_hr": 0}])
@pytest.mark.parametrize("days_ago", [1, NIGHT_DATA_LOOKBACK_DAYS])
def test_vitals_missing_if_the_watch_sends_them(today, days_ago):
    assert _missing(history=_VITALS, days_ago=days_ago, **today) is True


def test_vitals_not_missing_when_both_arrived():
    assert _missing(history=_VITALS, **_VITALS) is False


@pytest.mark.parametrize("today", [{}, {"resting_hr": 48}])
def test_vitals_not_missing_without_history(today):
    assert _missing(**today) is False


@pytest.mark.parametrize(
    ("history", "today", "expected"),
    [
        ({"resting_hr": 48}, {"resting_hr": 47}, False),  # Huawei: no HRV for weeks
        ({"resting_hr": 48}, {}, True),
        ({"hrv": 60.0}, {"hrv": 61.0}, False),
        ({"hrv": 60.0}, {}, True),
        ({"hrv": 0.0, "resting_hr": 0}, {}, False),
    ],
)
def test_each_vital_has_its_own_history(history, today, expected):
    assert _missing(history=history, **today) is expected


def test_vitals_older_than_the_window_do_not_count():
    assert _missing(history=_VITALS, days_ago=NIGHT_DATA_LOOKBACK_DAYS + 1) is False


def test_vitals_of_another_user_do_not_count():
    with get_sync_session() as session:
        session.add(User(id=2, chat_id="other_user"))
        session.commit()
    assert _missing(history=_VITALS, history_user_id=2) is False


def test_night_is_ready_while_vitals_are_missing():
    """The compose actor checks only ``night_data_ready``, so it accepts a report after the wait."""
    with get_sync_session() as session:
        dt = _TODAY - timedelta(days=1)
        session.add(Wellness(user_id=1, date=dt.isoformat(), **_VITALS))
        session.commit()
    assert _ready(sleep_score=81.0) is True

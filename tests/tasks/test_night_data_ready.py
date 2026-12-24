"""Tests for ``night_data_ready`` — the shared condition of the two morning-report gates (#553)."""

from datetime import date, timedelta

import pytest

from data.db import User, Wellness, get_sync_session
from tasks.actors._constants import SLEEP_SCORE_LOOKBACK_DAYS
from tasks.actors.common import night_data_ready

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


@pytest.mark.parametrize("days_ago", [1, SLEEP_SCORE_LOOKBACK_DAYS])
def test_duration_is_not_enough_with_score_history(days_ago):
    """Garmin: a partial duration can arrive in the night, before the score."""
    assert _ready(sleep_secs=8880, score_days_ago=days_ago) is False


def test_score_older_than_the_window_does_not_count():
    assert _ready(sleep_secs=28000, score_days_ago=SLEEP_SCORE_LOOKBACK_DAYS + 1) is True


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

"""Tests for the writers of ``wellness_log``: ``actor_user_wellness`` and the morning-report actor (#580, #586)."""

from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import select

from data.db import User, UserDTO, Wellness, WellnessLog, get_sync_session
from data.intervals.dto import WellnessDTO
from tasks.actors import actor_compose_user_morning_report, actor_user_wellness
from tasks.actors import common as common_mod
from tasks.actors import reports as reports_mod
from tasks.actors import wellness as wellness_mod
from tasks.dto import local_today

_USER = UserDTO(id=1, chat_id="111", username="tester", athlete_id="i001")
_PARTIAL = {"sleep_secs": 11640, "sleep_score": 63.0}
_FULL = {"sleep_secs": 27900, "sleep_score": 89.0}


def _logged() -> list[tuple]:
    with get_sync_session() as session:
        rows = session.scalars(select(WellnessLog).order_by(WellnessLog.id)).all()
    return [(r.event, r.date, r.sleep_secs, r.sleep_score) for r in rows]


@pytest.fixture()
def broken_log(monkeypatch) -> MagicMock:
    """``wellness_log`` rejects each row. Returns the mock of the Sentry call."""
    monkeypatch.setattr(WellnessLog, "add", MagicMock(side_effect=RuntimeError("sleep_secs=11640")))
    monkeypatch.setattr(WellnessLog, "add_inactive", MagicMock(side_effect=RuntimeError("sleep_secs=11640")))
    capture = MagicMock()
    monkeypatch.setattr(common_mod.sentry_sdk, "capture_exception", capture)
    return capture


class TestUpdate:
    @staticmethod
    def _webhook(hour: int, **fields) -> MagicMock:
        """Run the actor for a record that Intervals.icu changed at ``hour``. Returns the mock of ``group``."""
        updated = datetime(2026, 12, 24, hour, tzinfo=timezone.utc)
        wellness = WellnessDTO(id=local_today().isoformat(), updated=updated, **fields)
        with (
            patch.object(wellness_mod.AthleteSettings, "is_stale", return_value=False),
            patch.object(wellness_mod.actor_snapshot_endurance_scores, "send"),
            patch.object(wellness_mod, "group") as group,
        ):
            actor_user_wellness(_USER, wellness=wellness)
        return group

    def test_each_change_adds_a_row(self):
        self._webhook(1, **_PARTIAL)
        self._webhook(7, **_FULL)

        dt = local_today().isoformat()
        assert _logged() == [("update", dt, 11640, 63.0), ("update", dt, 27900, 89.0)]

    def test_same_record_adds_nothing(self):
        self._webhook(1, **_PARTIAL)
        self._webhook(1, **_PARTIAL)

        assert len(_logged()) == 1

    def test_bootstrap_adds_nothing(self):
        """It saves up to a year of old days, their rows say nothing about the morning report."""
        with patch.object(wellness_mod.actor_after_activity_update, "send"):
            wellness_mod.process_wellness_analysis_sync(_USER, WellnessDTO(id="2026-12-01", **_FULL))

        assert _logged() == []

    def test_failed_log_does_not_stop_the_pipeline(self, broken_log):
        group = self._webhook(1, **_PARTIAL)

        broken_log.assert_called_once()
        group.return_value.add_completion_callback.assert_called_once()
        assert group.return_value.run.call_count == 2


class TestInactive:
    """An inactive athlete gets no ``wellness`` row, but the webhook record goes to the log (#586)."""

    @pytest.fixture(autouse=True)
    def inactive_user(self):
        self._set_user(is_active=False, athlete_id="i001")

    @staticmethod
    def _set_user(**fields) -> None:
        with get_sync_session() as session:
            user = session.get(User, 1)
            for name, value in fields.items():
                setattr(user, name, value)
            session.commit()

    @staticmethod
    def _webhook(hour: int, **fields) -> MagicMock:
        """Run the actor for a record that Intervals.icu changed at ``hour``. Returns the mock of ``group``."""
        updated = datetime(2026, 12, 24, hour, tzinfo=timezone.utc)
        wellness = WellnessDTO(id=local_today().isoformat(), updated=updated, **fields)
        with patch.object(wellness_mod, "group") as group:
            actor_user_wellness(_USER, wellness=wellness)
        return group

    def test_webhook_record_adds_a_row_and_nothing_else(self):
        group = self._webhook(1, **_PARTIAL)

        assert _logged() == [("inactive", local_today().isoformat(), 11640, 63.0)]
        group.assert_not_called()
        with get_sync_session() as session:
            assert session.scalars(select(Wellness)).all() == []

    def test_each_change_adds_a_row(self):
        self._webhook(1, **_PARTIAL)
        self._webhook(7, **_FULL)

        assert [row[2] for row in _logged()] == [11640, 27900]

    def test_same_record_adds_nothing(self):
        self._webhook(1, **_PARTIAL)
        self._webhook(1, **_PARTIAL)

        assert len(_logged()) == 1

    def test_row_holds_the_payload(self):
        """A value that the record does not have stays empty: there is no row to take it from."""
        self._webhook(1, **_FULL)
        self._webhook(7, sleep_secs=27900)

        assert _logged()[1] == ("inactive", local_today().isoformat(), 27900, None)

    def test_call_without_record_adds_nothing(self):
        with patch.object(wellness_mod.IntervalsSyncClient, "for_user") as for_user:
            actor_user_wellness(_USER, dt=local_today())

        for_user.assert_not_called()
        assert _logged() == []

    def test_nothing_is_added_after_a_data_deletion_request(self):
        """``User.erase_personal_data`` clears ``athlete_id``; the message was in the queue."""
        self._set_user(athlete_id=None)

        self._webhook(1, **_PARTIAL)

        assert _logged() == []

    def test_insert_waits_for_a_running_data_deletion(self):
        """``erase_user_data`` holds the ``users`` row. An insert that did not wait would leave a row behind."""
        record = WellnessDTO(id=local_today().isoformat(), **_PARTIAL)
        with ThreadPoolExecutor(max_workers=1) as pool, get_sync_session() as eraser:
            user = eraser.get(User, 1, with_for_update=True)
            added = pool.submit(WellnessLog.add_inactive, 1, record)
            try:
                with pytest.raises(FutureTimeout):
                    added.result(timeout=0.5)
                user.athlete_id = None
            finally:
                eraser.commit()

            assert added.result(timeout=5) is False
        assert _logged() == []

    def test_active_athlete_gets_no_inactive_row(self):
        self._set_user(is_active=True)

        TestUpdate._webhook(1, **_PARTIAL)

        assert [row[0] for row in _logged()] == ["update"]

    def test_failed_log_does_not_fail_the_actor(self, broken_log):
        self._webhook(1, **_PARTIAL)

        broken_log.assert_called_once()


class TestReport:
    @staticmethod
    def _compose(**fields) -> MagicMock:
        """Run the report actor for today's row. Returns the mock of the text generation."""
        with get_sync_session() as session:
            session.add(Wellness(user_id=1, date=local_today().isoformat(), **fields))
            session.commit()
        mcp = MagicMock()
        mcp.generate_morning_report_via_mcp.return_value = None
        with (
            patch.object(reports_mod.actor_download_user_avatar, "send"),
            patch.object(reports_mod, "MCPTool", return_value=mcp),
        ):
            actor_compose_user_morning_report(_USER)
        return mcp.generate_morning_report_via_mcp

    def test_taken_slot_adds_a_row(self):
        self._compose(recovery_score=57.0, **_PARTIAL).assert_called_once()

        assert _logged() == [("report", local_today().isoformat(), 11640, 63.0)]

    def test_nothing_is_saved_before_the_night_is_ready(self):
        self._compose(recovery_score=None, **_PARTIAL).assert_not_called()

        assert _logged() == []

    def test_nothing_is_saved_when_the_slot_is_taken(self):
        self._compose(recovery_score=57.0, ai_recommendation="Real report text.", **_PARTIAL).assert_not_called()

        assert _logged() == []

    def test_failed_log_does_not_stop_the_report(self, broken_log):
        self._compose(recovery_score=57.0, **_PARTIAL).assert_called_once()

        broken_log.assert_called_once()


def test_error_line_holds_no_values(broken_log, log_output):
    log = log_output(common_mod.logger)

    common_mod.log_wellness(1, Wellness(user_id=1, date="2026-12-24", **_PARTIAL), "update")

    assert "Wellness log failed for user 1, event update: RuntimeError" in log.getvalue()
    assert "11640" not in log.getvalue()


def test_error_line_of_an_inactive_athlete_holds_no_values(broken_log, log_output):
    log = log_output(common_mod.logger)

    common_mod.log_inactive_wellness(1, WellnessDTO(id="2026-12-24", **_PARTIAL))

    assert "Wellness log failed for user 1, event inactive: RuntimeError" in log.getvalue()
    assert "11640" not in log.getvalue()

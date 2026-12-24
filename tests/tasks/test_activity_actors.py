"""Tests for activity-related Dramatiq actors in tasks/actors.py.

Covers:
- actor_fetch_user_activities: client call, save_bulk, pipeline wiring
- actor_fetch_activity_details: client call, ActivityDetail.save
- actor_download_fit_file: skip logic (fit_file_path already set, type check, duration check)
- actor_process_fit_file: no_rr_data path
- actor_compose_user_morning_report: data readiness checks, MCPTool call, DB save
- actor_send_user_morning_report: TelegramTool call, non-owner skip
"""

import asyncio
from datetime import date
from unittest.mock import MagicMock, patch

import httpx
import pytest

from data.db import Activity, ActivityDetail, ActivityHrv, AthleteSettings, User, get_session, get_sync_session
from data.db.user import UserDTO
from data.intervals.dto import ActivityDTO
from log_redaction import actor_user_id
from tasks.actors.activities import (
    _actor_download_fit_file,
    _actor_post_process_fit_file,
    _actor_process_fit_file,
    _actor_send_activity_notification,
    _actor_update_analityc_tables,
    actor_send_achievement_notification,
)
from tasks.dto import DurabilityDTO, FitProcessingResultDTO, local_today

# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _user(*, id: int = 1, chat_id: str = "111") -> UserDTO:
    return UserDTO(id=id, chat_id=chat_id, username="tester", athlete_id="i001")


def _activity_dto(
    *,
    id: str = "a001",
    dt: date = date(2026, 4, 1),
    type: str = "Run",
    moving_time: int = 3600,
    source: str | None = "GARMIN_CONNECT",
) -> ActivityDTO:
    """Create a minimal ActivityDTO."""
    return ActivityDTO(
        id=id,
        start_date_local=dt,
        type=type,
        icu_training_load=80.0,
        moving_time=moving_time,
        average_hr=145.0,
        source=source,
    )


# A FIT header: size, protocol, profile, data size, signature. The CRC and the data are missing.
FIT_BYTES = b"\x0e\x10\xd9\x07\x00\x00\x00\x00.FIT\x00\x00"
GPX_BYTES = b'<?xml version="1.0" encoding="UTF-8"?><gpx creator="with barometer"></gpx>'


def _mock_client() -> MagicMock:
    """Create a mock IntervalsSyncClient context manager."""
    mock = MagicMock()
    mock.__enter__ = MagicMock(return_value=mock)
    mock.__exit__ = MagicMock(return_value=False)
    return mock


# ---------------------------------------------------------------------------
# actor_fetch_user_activities
# ---------------------------------------------------------------------------


class TestActorFetchUserActivities:
    """actor_fetch_user_activities fetches, saves, and dispatches pipelines."""

    def test_calls_get_activities_with_date_range(self):
        """Actor calls client.get_activities with oldest/newest bounds."""
        from datetime import timedelta

        from tasks.actors import actor_fetch_user_activities

        user = _user()
        mock_client = _mock_client()
        mock_client.get_activities.return_value = []

        today = date.today()
        oldest = today - timedelta(days=30)

        with (
            patch("tasks.actors.activities.IntervalsSyncClient.for_user", return_value=mock_client),
            patch("tasks.actors.activities.Activity.save_bulk", return_value=[]),
        ):
            actor_fetch_user_activities(user.model_dump(), oldest=oldest, newest=today)

        mock_client.get_activities.assert_called_once()
        call_kwargs = mock_client.get_activities.call_args[1]
        assert (call_kwargs["newest"] - call_kwargs["oldest"]).days == 30

    def test_returns_early_when_no_activities(self):
        """No activities from API → save_bulk_sync not called."""
        from tasks.actors import actor_fetch_user_activities

        user = _user()
        mock_client = _mock_client()
        mock_client.get_activities.return_value = []

        with (
            patch("tasks.actors.activities.IntervalsSyncClient.for_user", return_value=mock_client),
            patch("tasks.actors.activities.Activity.save_bulk", return_value=[]) as mock_save,
        ):
            actor_fetch_user_activities(user.model_dump())

        mock_save.assert_not_called()

    def test_calls_save_bulk_sync_with_activities(self):
        """Actor passes activities to Activity.save_bulk."""
        from tasks.actors import actor_fetch_user_activities

        user = _user()
        activities = [_activity_dto(id="a001"), _activity_dto(id="a002")]
        mock_client = _mock_client()
        mock_client.get_activities.return_value = activities

        with (
            patch("tasks.actors.activities.IntervalsSyncClient.for_user", return_value=mock_client),
            patch("tasks.actors.activities.Activity.save_bulk", return_value=[]) as mock_save,
        ):
            actor_fetch_user_activities(user.model_dump())

        mock_save.assert_called_once()
        call_args = mock_save.call_args
        # First positional arg is user, second is activities kwarg
        saved_activities = call_args[1]["activities"]
        assert saved_activities == activities

    def test_dispatches_pipeline_group_for_new_activities(self):
        """New activity IDs → group of pipelines dispatched (fetch_details → download_fit → process_fit)."""
        from tasks.actors import actor_fetch_user_activities

        user = _user()
        activities = [_activity_dto(id="a001"), _activity_dto(id="a002")]
        new_ids = ["a001", "a002"]
        mock_client = _mock_client()
        mock_client.get_activities.return_value = activities

        mock_group = MagicMock()

        with (
            patch("tasks.actors.activities.IntervalsSyncClient.for_user", return_value=mock_client),
            patch("tasks.actors.activities.Activity.save_bulk", return_value=new_ids),
            patch("tasks.actors.activities.group", return_value=mock_group) as mock_group_cls,
        ):
            actor_fetch_user_activities(user.model_dump())

        # group() called with a list of pipelines (one per new activity)
        mock_group_cls.assert_called_once()
        pipelines = mock_group_cls.call_args[0][0]
        assert len(pipelines) == 2

        # group.run() was called
        mock_group.run.assert_called_once()

    def test_no_pipelines_dispatched_when_no_new_activities(self):
        """save_bulk_sync returns [] → group not dispatched."""
        from tasks.actors import actor_fetch_user_activities

        user = _user()
        activities = [_activity_dto(id="a001")]
        mock_client = _mock_client()
        mock_client.get_activities.return_value = activities

        with (
            patch("tasks.actors.activities.IntervalsSyncClient.for_user", return_value=mock_client),
            patch("tasks.actors.activities.Activity.save_bulk", return_value=[]),
            patch("tasks.actors.activities.group") as mock_group_cls,
        ):
            actor_fetch_user_activities(user.model_dump())

        mock_group_cls.assert_not_called()

    def test_group_dispatches_update_details_per_activity(self):
        """Each new activity ID dispatches _actor_update_activity_details via group."""
        from tasks.actors import actor_fetch_user_activities

        user = _user()
        activities = [_activity_dto(id="a001")]
        mock_client = _mock_client()
        mock_client.get_activities.return_value = activities

        mock_group = MagicMock()

        with (
            patch("tasks.actors.activities.IntervalsSyncClient.for_user", return_value=mock_client),
            patch("tasks.actors.activities.Activity.save_bulk", return_value=["a001"]),
            patch("tasks.actors.activities.group", return_value=mock_group) as mock_group_cls,
        ):
            actor_fetch_user_activities(user.model_dump())

        # group() called with a list of 1 message (one per new activity)
        mock_group_cls.assert_called_once()
        messages = mock_group_cls.call_args[0][0]
        assert len(messages) == 1
        mock_group.run.assert_called_once()

    @pytest.mark.parametrize("new_ids", [["a001"], []])
    def test_sport_load_is_recalculated_from_the_start_of_the_window(self, new_ids):
        """Also without new activities: save_bulk can change the load or the date of a stored one."""
        from tasks.actors import actor_fetch_user_activities

        user = _user()
        mock_client = _mock_client()
        mock_client.get_activities.return_value = [_activity_dto(id="a001", dt=date(2026, 4, 3))]

        with (
            patch("tasks.actors.activities.IntervalsSyncClient.for_user", return_value=mock_client),
            patch("tasks.actors.activities.Activity.save_bulk", return_value=new_ids),
            patch("tasks.actors.activities.group"),
            patch("tasks.actors.activities.actor_recalc_sport_load") as mock_recalc,
        ):
            actor_fetch_user_activities(user.model_dump(), oldest=date(2026, 4, 1), newest=date(2026, 4, 5))

        mock_recalc.send.assert_called_once_with(user=user, from_dt="2026-04-01")

    def test_sport_load_is_recalculated_from_the_day_before_the_window(self):
        """A stored activity was moved into the window: its old day is recalculated too."""
        from tasks.actors import actor_fetch_user_activities

        user = _user()
        Activity.save_bulk(user, activities=[_activity_dto(id="moved", dt=date(2026, 3, 20))])
        mock_client = _mock_client()
        mock_client.get_activities.return_value = [_activity_dto(id="moved", dt=date(2026, 4, 3))]

        with (
            patch("tasks.actors.activities.IntervalsSyncClient.for_user", return_value=mock_client),
            patch("tasks.actors.activities.actor_recalc_sport_load") as mock_recalc,
        ):
            actor_fetch_user_activities(user.model_dump(), oldest=date(2026, 4, 1), newest=date(2026, 4, 5))

        mock_recalc.send.assert_called_once_with(user=user, from_dt="2026-03-20")

    def test_filters_strava_activities(self):
        """Strava-sourced activities must be dropped before save_bulk — Intervals.icu API
        rejects /intervals reads for them, which would crash the downstream actor."""
        from tasks.actors import actor_fetch_user_activities

        user = _user()
        activities = [
            _activity_dto(id="a001", source="GARMIN_CONNECT"),
            _activity_dto(id="a002", source="STRAVA"),
            _activity_dto(id="a003", source="strava"),  # case-insensitive
            _activity_dto(id="a004", source=None),
        ]
        mock_client = _mock_client()
        mock_client.get_activities.return_value = activities

        with (
            patch("tasks.actors.activities.IntervalsSyncClient.for_user", return_value=mock_client),
            patch("tasks.actors.activities.Activity.save_bulk", return_value=[]) as mock_save,
        ):
            actor_fetch_user_activities(user.model_dump())

        saved = mock_save.call_args[1]["activities"]
        saved_ids = [a.id for a in saved]
        assert saved_ids == ["a001", "a004"]

    def test_default_range_is_30_days(self):
        """Default oldest is today - 30 days when not specified."""
        from tasks.actors import actor_fetch_user_activities

        user = _user()
        mock_client = _mock_client()
        mock_client.get_activities.return_value = []

        with (
            patch("tasks.actors.activities.IntervalsSyncClient.for_user", return_value=mock_client),
            patch("tasks.actors.activities.Activity.save_bulk", return_value=[]),
        ):
            actor_fetch_user_activities(user.model_dump())

        call_kwargs = mock_client.get_activities.call_args[1]
        delta = call_kwargs["newest"] - call_kwargs["oldest"]
        assert delta.days == 30


# ---------------------------------------------------------------------------
# actor_fetch_activity_details
# ---------------------------------------------------------------------------


class TestActorFetchActivityDetails:
    """actor_fetch_activity_details fetches detail + intervals and saves them."""

    @staticmethod
    def _unchanged_save_result():
        """Return an ORMDTO indicating nothing changed — actor early-returns at
        ``if not result.is_changed and not force`` before dispatching the
        downstream pipeline."""
        from tasks.dto import ORMDTO

        return ORMDTO(is_new=False, is_changed=False, row=None)

    def test_calls_get_activity_detail(self):
        """Actor calls client.get_activity_detail with the activity ID."""
        from tasks.actors.activities import actor_update_activity_details

        user = _user()
        mock_client = _mock_client()
        mock_client.get_activity_detail.return_value = {"moving_time": 3600, "max_heartrate": 175}
        mock_client.get_activity_intervals.return_value = []

        with (
            patch("tasks.actors.activities.IntervalsSyncClient.for_user", return_value=mock_client),
            patch("tasks.actors.activities.ActivityDetail.save", return_value=self._unchanged_save_result()),
        ):
            actor_update_activity_details(user.model_dump(), activity_id="i12345")

        mock_client.get_activity_detail.assert_called_once_with("i12345")

    def test_calls_get_activity_intervals(self):
        """Actor calls client.get_activity_intervals with the activity ID."""
        from tasks.actors.activities import actor_update_activity_details

        user = _user()
        mock_client = _mock_client()
        mock_client.get_activity_detail.return_value = {"moving_time": 3600, "max_heartrate": 175}
        mock_client.get_activity_intervals.return_value = [{"type": "interval"}]

        with (
            patch("tasks.actors.activities.IntervalsSyncClient.for_user", return_value=mock_client),
            patch("tasks.actors.activities.ActivityDetail.save", return_value=self._unchanged_save_result()),
        ):
            actor_update_activity_details(user.model_dump(), activity_id="i12345")

        mock_client.get_activity_intervals.assert_called_once_with("i12345")

    def test_calls_activity_detail_save(self):
        """Actor calls ActivityDetail.save with ID, detail_data, intervals_data and
        the sport (plus an explicit session kwarg — the actor checks the activity owner in
        the same session)."""
        from tasks.actors.activities import actor_update_activity_details

        with get_sync_session() as session:
            session.add(Activity(id="i12345", user_id=1, start_date_local="2026-04-01", type="Run"))
            session.commit()

        user = _user()
        detail_data = {"moving_time": 3600, "max_heartrate": 175, "icu_average_watts": 220}
        intervals_data = [{"label": "L1", "secs": 300}]
        mock_client = _mock_client()
        mock_client.get_activity_detail.return_value = detail_data
        mock_client.get_activity_intervals.return_value = intervals_data

        with (
            patch("tasks.actors.activities.IntervalsSyncClient.for_user", return_value=mock_client),
            patch(
                "tasks.actors.activities.ActivityDetail.save",
                return_value=self._unchanged_save_result(),
            ) as mock_save,
        ):
            actor_update_activity_details(user.model_dump(), activity_id="i12345")

        mock_save.assert_called_once()
        args, kwargs = mock_save.call_args
        assert args == ("i12345", detail_data, intervals_data)
        assert kwargs["activity_type"] == "Run"
        assert "session" in kwargs

    def test_unchanged_details_name_the_reason(self):
        """Unchanged details do not start the pipeline, and the log says so (#529)."""
        from tasks.actors.activities import actor_update_activity_details

        with get_sync_session() as session:
            session.add(Activity(id="i12345", user_id=1, start_date_local="2026-04-01", type="Run"))
            session.commit()
        mock_client = _mock_client()
        mock_client.get_activity_detail.return_value = {"moving_time": 3600}
        mock_client.get_activity_intervals.return_value = []

        with (
            patch("tasks.actors.activities.IntervalsSyncClient.for_user", return_value=mock_client),
            patch("tasks.actors.activities.ActivityDetail.save", return_value=self._unchanged_save_result()),
            patch("tasks.actors.activities.pipeline") as mock_pipeline,
            patch("tasks.actors.activities.logger") as log,
        ):
            actor_update_activity_details(_user().model_dump(), activity_id="i12345")

        mock_pipeline.assert_not_called()
        log.info.assert_called_once()
        assert log.info.call_args.args[1:] == ("i12345",)

    def test_each_pipeline_message_names_the_user(self):
        """The error log and the Sentry tag take the user from the message (#572)."""
        from tasks.actors.activities import actor_update_activity_details

        with get_sync_session() as session:
            session.add(Activity(id="i12345", user_id=1, start_date_local="2026-04-01", type="Run"))
            session.commit()
        mock_client = _mock_client()
        mock_client.get_activity_detail.return_value = {"moving_time": 3600}
        mock_client.get_activity_intervals.return_value = []

        with (
            patch("tasks.actors.activities.IntervalsSyncClient.for_user", return_value=mock_client),
            patch("tasks.actors.activities.ActivityDetail.save", return_value=self._unchanged_save_result()),
            patch("tasks.actors.activities.pipeline") as mock_pipeline,
            patch("tasks.actors.activities.actor_after_activity_update"),
        ):
            actor_update_activity_details(_user().model_dump(), activity_id="i12345", force=True)

        messages = mock_pipeline.call_args.args[0]
        assert len(messages) == 5
        assert [actor_user_id(message) for message in messages] == [1] * 5

    def test_returns_early_when_no_detail_data(self):
        """Actor returns early without calling ActivityDetail.save if detail is None/empty."""
        from tasks.actors.activities import actor_update_activity_details

        user = _user()
        mock_client = _mock_client()
        mock_client.get_activity_detail.return_value = None
        mock_client.get_activity_intervals.return_value = []

        with (
            patch("tasks.actors.activities.IntervalsSyncClient.for_user", return_value=mock_client),
            patch("tasks.actors.activities.ActivityDetail.save") as mock_save,
        ):
            actor_update_activity_details(user.model_dump(), activity_id="i12345")

        mock_save.assert_not_called()

    @pytest.mark.parametrize("detail", ["stub", 422])
    def test_unavailable_activity_is_skipped_quietly(self, detail):
        """A stub or a 422 saves no details, starts no pipeline and raises nothing."""
        from tasks.actors.activities import actor_update_activity_details

        mock_client = _mock_client()
        if detail == 422:
            response = httpx.Response(422, request=httpx.Request("GET", "https://intervals.icu"))
            mock_client.get_activity_detail.side_effect = httpx.HTTPStatusError(
                "422", request=response.request, response=response
            )
        else:
            mock_client.get_activity_detail.return_value = {
                "id": "i1",
                "start_date_local": "2027-01-02T08:00:00",
                "source": "GARMIN_CONNECT",
            }
        with (
            patch("tasks.actors.activities.IntervalsSyncClient.for_user", return_value=mock_client),
            patch("tasks.actors.activities.ActivityDetail.save") as mock_save,
            patch("tasks.actors.activities.pipeline") as mock_pipeline,
        ):
            actor_update_activity_details(_user().model_dump(), activity_id="i1")

        mock_save.assert_not_called()
        mock_pipeline.assert_not_called()

    def test_other_http_errors_are_raised(self):
        from tasks.actors.activities import actor_update_activity_details

        mock_client = _mock_client()
        response = httpx.Response(500, request=httpx.Request("GET", "https://intervals.icu"))
        mock_client.get_activity_detail.side_effect = httpx.HTTPStatusError(
            "500", request=response.request, response=response
        )
        with (
            patch("tasks.actors.activities.IntervalsSyncClient.for_user", return_value=mock_client),
            pytest.raises(httpx.HTTPStatusError),
        ):
            actor_update_activity_details(_user().model_dump(), activity_id="i1")

    def _run_with_changed_details(self, user: UserDTO):
        from tasks.actors.activities import actor_update_activity_details

        mock_client = _mock_client()
        mock_client.get_activity_detail.return_value = {"moving_time": 3600, "max_heartrate": 175}
        mock_client.get_activity_intervals.return_value = []
        with (
            patch("tasks.actors.activities.IntervalsSyncClient.for_user", return_value=mock_client),
            patch("tasks.actors.activities.pipeline") as mock_pipeline,
            patch("tasks.actors.activities.actor_after_activity_update") as mock_after,
        ):
            actor_update_activity_details(user.model_dump(), activity_id="i12345")
        with get_sync_session() as session:
            detail = session.get(ActivityDetail, "i12345")
        return detail, mock_pipeline, mock_after

    def test_changed_details_run_pipeline_and_day_update(self):
        with get_sync_session() as session:
            session.add(Activity(id="i12345", user_id=1, start_date_local="2026-04-01", type="Run"))
            session.commit()

        detail, mock_pipeline, mock_after = self._run_with_changed_details(_user())

        assert detail is not None
        mock_pipeline.assert_called_once()
        assert str(mock_after.send.call_args.kwargs["dt"]) == "2026-04-01"

    def test_foreign_activity_is_skipped(self):
        """A forged or replayed message with another tenant's activity_id writes nothing."""
        with get_sync_session() as session:
            session.add(User(id=99, chat_id="other", role="athlete"))
            session.flush()
            session.add(Activity(id="i12345", user_id=99, start_date_local="2026-04-01", type="Run"))
            session.commit()

        detail, mock_pipeline, mock_after = self._run_with_changed_details(_user())

        assert detail is None
        mock_pipeline.assert_not_called()
        mock_after.send.assert_not_called()


# ---------------------------------------------------------------------------
# actor_download_fit_file
# ---------------------------------------------------------------------------


class TestActorDownloadFitFile:
    """actor_download_fit_file skips based on conditions, saves FIT to disk."""

    def _make_activity(
        self,
        *,
        fit_file_path: str | None = None,
        type: str = "Run",
        moving_time: int = 1800,
    ) -> MagicMock:
        act = MagicMock()
        act.fit_file_path = fit_file_path
        act.type = type
        act.moving_time = moving_time
        return act

    def _mock_session(self, activity: MagicMock | None) -> MagicMock:
        session = MagicMock()
        session.__enter__ = MagicMock(return_value=session)
        session.__exit__ = MagicMock(return_value=False)
        session.get.return_value = activity
        return session

    def test_skips_when_activity_not_found(self):
        """No activity row → returns immediately without downloading."""
        user = _user()
        mock_session = self._mock_session(None)

        with (
            patch("tasks.actors.activities.get_sync_session", return_value=mock_session),
            patch("tasks.actors.activities.IntervalsSyncClient.for_user") as mock_client_cls,
        ):
            _actor_download_fit_file(user.model_dump(), activity_id="i99999")

        mock_client_cls.assert_not_called()

    def test_rate_limit_propagates_for_deferral(self):
        """IntervalsRateLimitError must escape the broad ``except Exception`` —
        QuotaAwareRetries re-enqueues it; swallowing = FIT lost + Sentry noise."""
        from data.intervals.client import IntervalsRateLimitError

        user = _user()
        mock_session = self._mock_session(self._make_activity())
        client = MagicMock()
        client.download_fit.side_effect = IntervalsRateLimitError(24173, method="GET", path="/activity/i1/file")
        client_cm = MagicMock()
        client_cm.__enter__ = MagicMock(return_value=client)
        client_cm.__exit__ = MagicMock(return_value=False)

        with (
            patch("tasks.actors.activities.get_sync_session", return_value=mock_session),
            patch("tasks.actors.activities.IntervalsSyncClient.for_user", return_value=client_cm),
            patch("tasks.actors.activities.sentry_sdk.capture_exception") as capture,
        ):
            with pytest.raises(IntervalsRateLimitError):
                _actor_download_fit_file(user.model_dump(), activity_id="i12345")

        capture.assert_not_called()

    def test_skips_when_fit_file_already_exists(self):
        """fit_file_path already set → returns immediately, no download."""
        user = _user()
        activity = self._make_activity(fit_file_path="/static/fit-files/i12345.fit")
        mock_session = self._mock_session(activity)

        with (
            patch("tasks.actors.activities.get_sync_session", return_value=mock_session),
            patch("tasks.actors.activities.IntervalsSyncClient.for_user") as mock_client_cls,
        ):
            _actor_download_fit_file(user.model_dump(), activity_id="i12345")

        mock_client_cls.assert_not_called()

    def test_skips_ineligible_activity_type(self):
        """Swim activities are not eligible for FIT download."""
        user = _user()
        activity = self._make_activity(type="Swim", moving_time=2400)
        mock_session = self._mock_session(activity)

        with (
            patch("tasks.actors.activities.get_sync_session", return_value=mock_session),
            patch("tasks.actors.activities.IntervalsSyncClient.for_user") as mock_client_cls,
        ):
            _actor_download_fit_file(user.model_dump(), activity_id="i12345")

        mock_client_cls.assert_not_called()

    def test_skips_short_activities(self):
        """Activities shorter than 15 min (900 sec) are skipped."""
        user = _user()
        activity = self._make_activity(type="Run", moving_time=899)
        mock_session = self._mock_session(activity)

        with (
            patch("tasks.actors.activities.get_sync_session", return_value=mock_session),
            patch("tasks.actors.activities.IntervalsSyncClient.for_user") as mock_client_cls,
        ):
            _actor_download_fit_file(user.model_dump(), activity_id="i12345")

        mock_client_cls.assert_not_called()

    def test_saves_fit_file_and_updates_path(self, tmp_path):
        """Valid FIT bytes: file written to disk, activity.fit_file_path updated."""
        user = _user()
        activity = self._make_activity(type="Run", moving_time=3600)
        mock_session = self._mock_session(activity)
        mock_client = _mock_client()
        mock_client.download_fit.return_value = FIT_BYTES

        with (
            patch("tasks.actors.activities.get_sync_session", return_value=mock_session),
            patch("tasks.actors.activities.IntervalsSyncClient.for_user", return_value=mock_client),
            patch("tasks.actors.activities._FIT_DIR", tmp_path / "fit-files"),
        ):
            _actor_download_fit_file(user.model_dump(), activity_id="i12345")

        fit_file = tmp_path / "fit-files" / "i12345.fit"
        assert fit_file.read_bytes() == FIT_BYTES
        assert activity.fit_file_path == str(fit_file)
        mock_session.commit.assert_called_once()

    @pytest.mark.parametrize("activity_type", ["Ride", "Run"])
    def test_eligible_activity_types_proceed(self, activity_type):
        """All eligible activity types proceed to download attempt."""
        user = _user()
        activity = self._make_activity(type=activity_type, moving_time=3600)
        mock_session = self._mock_session(activity)
        mock_client = _mock_client()
        mock_client.download_fit.return_value = None  # no file, but client was called

        with (
            patch("tasks.actors.activities.get_sync_session", return_value=mock_session),
            patch("tasks.actors.activities.IntervalsSyncClient.for_user", return_value=mock_client),
        ):
            _actor_download_fit_file(user.model_dump(), activity_id="i12345")

        mock_client.download_fit.assert_called_once_with("i12345")

    def test_exactly_900_seconds_is_eligible(self):
        """moving_time == 900 seconds meets the ≥15 min threshold."""
        user = _user()
        activity = self._make_activity(type="Run", moving_time=900)
        mock_session = self._mock_session(activity)
        mock_client = _mock_client()
        mock_client.download_fit.return_value = None

        with (
            patch("tasks.actors.activities.get_sync_session", return_value=mock_session),
            patch("tasks.actors.activities.IntervalsSyncClient.for_user", return_value=mock_client),
        ):
            _actor_download_fit_file(user.model_dump(), activity_id="i12345")

        mock_client.download_fit.assert_called_once()


def _http_error(status_code: int) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", "https://intervals.icu/api/v1/activity/i1/file")
    return httpx.HTTPStatusError("failed", request=request, response=httpx.Response(status_code, request=request))


# Intervals.icu has no FIT file: 404, 422, or the original upload is GPX.
_NO_FIT_ANSWERS = [{"return_value": None}, {"side_effect": _http_error(422)}, {"return_value": GPX_BYTES}]


class TestHrvRowWrites:
    """What the FIT pipeline stores in activity_hrv (real test DB)."""

    @pytest.fixture(autouse=True)
    def run_activity(self, test_session, tmp_path, monkeypatch):
        monkeypatch.setattr("tasks.actors.activities._FIT_DIR", tmp_path)
        with get_sync_session() as session:
            session.add(Activity(id="i1", user_id=1, start_date_local="2026-12-20", type="Run", moving_time=3600))
            session.commit()

    def _download(self, **download_fit) -> None:
        client = _mock_client()
        client.download_fit.configure_mock(**download_fit)
        with (
            patch("tasks.actors.activities.IntervalsSyncClient.for_user", return_value=client),
            patch("tasks.actors.activities.sentry_sdk.capture_exception"),
        ):
            assert _actor_download_fit_file(_user().model_dump(), activity_id="i1", force=True) is None
        client.download_fit.assert_called_once_with("i1")

    def _row(self) -> ActivityHrv | None:
        with get_sync_session() as session:
            return session.get(ActivityHrv, "i1")

    @pytest.mark.parametrize("download_fit", [{"return_value": None}, {"side_effect": _http_error(422)}])
    def test_missing_fit_is_recorded(self, download_fit):
        self._download(**download_fit)

        row = self._row()
        assert (row.processing_status, row.activity_type) == ("no_fit_file", "Run")

    @pytest.mark.parametrize("error", [_http_error(500), httpx.ConnectError("down")])
    def test_temporary_failure_leaves_no_row(self, error):
        self._download(side_effect=error)

        assert self._row() is None

    def test_missing_fit_keeps_existing_analysis(self):
        with get_sync_session() as session:
            session.add(ActivityHrv(activity_id="i1", activity_type="Run", processing_status="processed"))
            session.commit()

        self._download(return_value=None)

        assert self._row().processing_status == "processed"

    def test_gpx_is_recorded_and_not_saved(self, tmp_path):
        self._download(return_value=GPX_BYTES)

        assert self._row().processing_status == "no_fit_file"
        assert list(tmp_path.iterdir()) == []

    def _store_file(self, path, content: bytes | None, status: str | None) -> None:
        """An earlier run: ``fit_file_path`` is set, the file can be missing on the disk."""
        if content is not None:
            path.write_bytes(content)
        with get_sync_session() as session:
            session.get(Activity, "i1").fit_file_path = str(path)
            if status:
                session.add(ActivityHrv(activity_id="i1", activity_type="Run", processing_status=status))
            session.commit()

    def _fit_file_path(self) -> str | None:
        with get_sync_session() as session:
            return session.get(Activity, "i1").fit_file_path

    @pytest.mark.parametrize("status", [None, "processed"])
    @pytest.mark.parametrize("content", [GPX_BYTES, None])
    @pytest.mark.parametrize("download_fit", _NO_FIT_ANSWERS)
    def test_path_without_fit_file_is_cleared(self, tmp_path, download_fit, content, status):
        """A GPX file saved as ``.fit`` before #529, or a lost file. An existing analysis is kept."""
        old_file = tmp_path / "i1.fit"
        self._store_file(old_file, content, status)

        self._download(**download_fit)

        assert not old_file.exists()
        assert self._fit_file_path() is None
        assert self._row().processing_status == (status or "no_fit_file")

    @pytest.mark.parametrize("download_fit", _NO_FIT_ANSWERS)
    def test_stored_fit_file_is_kept(self, tmp_path, download_fit):
        old_file = tmp_path / "i1.fit"
        self._store_file(old_file, FIT_BYTES, "processed")

        self._download(**download_fit)

        assert old_file.read_bytes() == FIT_BYTES
        assert self._fit_file_path() == str(old_file)

    def test_unreadable_fit_is_recorded_as_error(self, tmp_path):
        """A file with the FIT signature that does not open goes through the pipeline steps to ``error``."""
        fit_file = tmp_path / "i1.fit"
        fit_file.write_bytes(FIT_BYTES[:-2])

        parsed = _actor_process_fit_file(str(fit_file))
        result = _actor_post_process_fit_file(parsed, _user(), "i1")
        _actor_update_analityc_tables(result, _user(), "i1")

        assert self._row().processing_status == "error"

    def test_partly_read_fit_stays_low_quality(self):
        result = _actor_post_process_fit_file(([800.0], [{"timestamp_s": 0.0}], True), _user(), "i1")

        assert (result["status"], result["rr_count"]) == ("low_quality", 1)

    def test_durability_is_saved_over_no_fit_file(self):
        """A FIT file that appears later replaces the status, and Da reaches the row."""
        self._download(return_value=None)
        result = FitProcessingResultDTO(status="processed", da_result=DurabilityDTO(da_pct=-3.2, status="normal"))

        _actor_update_analityc_tables(result, _user(), "i1")

        row = self._row()
        assert (row.processing_status, row.da_pct) == ("processed", -3.2)

    def test_reprocessing_without_durability_clears_old_value(self):
        with get_sync_session() as session:
            session.add(ActivityHrv(activity_id="i1", activity_type="Run", processing_status="processed", da_pct=-3.2))
            session.commit()

        _actor_update_analityc_tables(FitProcessingResultDTO(status="processed"), _user(), "i1")

        assert self._row().da_pct is None

    def test_failed_reprocessing_clears_old_thresholds_and_ra(self):
        """A failed second run must not leave values that the notification would show (#510)."""
        with get_sync_session() as session:
            session.add(
                ActivityHrv(
                    activity_id="i1",
                    activity_type="Run",
                    processing_status="processed",
                    hrvt1_hr=150,
                    hrvt2_hr=165,
                    threshold_r_squared=0.9,
                    threshold_confidence="high",
                    ra_pct=-8.0,
                )
            )
            session.commit()

        _actor_update_analityc_tables(FitProcessingResultDTO(status="low_quality"), _user(), "i1")

        row = self._row()
        assert row.processing_status == "low_quality"
        assert (row.hrvt1_hr, row.hrvt2_hr, row.threshold_r_squared, row.threshold_confidence, row.ra_pct) == (
            None,
            None,
            None,
            None,
            None,
        )


# ---------------------------------------------------------------------------
# actor_send_user_morning_report
# ---------------------------------------------------------------------------


def _no_ramp():
    """Return a mock RampTrainingSuggestion where is_test_needed=False."""
    mock = MagicMock()
    mock.is_test_needed = False
    return mock


class TestActorSendUserMorningReport:
    """actor_send_user_morning_report sends via TelegramTool for owner only."""

    def _make_wellness(self) -> MagicMock:
        from data.db.wellness import WellnessPostDTO

        return WellnessPostDTO(
            id=1,
            user_id=1,
            date="2026-04-03",
            ctl=55.0,
            atl=60.0,
            recovery_score=75.0,
            recovery_category="good",
        )

    def test_sends_message_for_owner(self):
        """TelegramTool.send_message called with user.chat_id."""
        from tasks.actors.reports import _actor_send_user_morning_report

        user = _user(id=1, chat_id="12345")
        wellness = self._make_wellness()

        mock_tg = MagicMock()
        mock_tg_cls = MagicMock(return_value=mock_tg)

        with (
            patch("tasks.actors.reports.TelegramTool", mock_tg_cls),
            patch("tasks.actors.reports.build_morning_message", return_value="Report text"),
            patch("tasks.utils.RampTrainingSuggestion", return_value=_no_ramp()),
        ):
            _actor_send_user_morning_report(user.model_dump(), wellness.model_dump())

        mock_tg.send_message.assert_called_once()
        call_kwargs = mock_tg.send_message.call_args[1]
        assert call_kwargs["text"] == "Report text"

    def test_message_includes_report_text(self):
        """Sent message text comes from build_morning_message."""
        from tasks.actors.reports import _actor_send_user_morning_report

        user = _user(id=1)
        wellness = self._make_wellness()

        mock_tg = MagicMock()
        with (
            patch("tasks.actors.reports.TelegramTool", return_value=mock_tg),
            patch("tasks.actors.reports.build_morning_message", return_value="Morning summary") as mock_fmt,
            patch("tasks.utils.RampTrainingSuggestion", return_value=_no_ramp()),
        ):
            _actor_send_user_morning_report(user.model_dump(), wellness.model_dump())

        mock_fmt.assert_called_once()
        call_kwargs = mock_tg.send_message.call_args[1]
        assert call_kwargs["text"] == "Morning summary"

    def test_reply_markup_contains_webapp_link(self):
        """reply_markup contains a web_app button → /coach?date=<wellness.date>.

        The first row of the keyboard is the «open report» button. It must point
        at `/coach` for the wellness row's date — that page renders the full
        `ai_recommendation` markdown. Root-URL or `/wellness` would land the
        athlete on metrics, not the AI prose they tapped to read.
        """
        from tasks.actors.reports import _actor_send_user_morning_report

        user = _user(id=1)
        wellness = self._make_wellness()

        mock_tg = MagicMock()
        with (
            patch("tasks.actors.reports.TelegramTool", return_value=mock_tg),
            patch("tasks.actors.reports.build_morning_message", return_value="text"),
            patch("tasks.utils.RampTrainingSuggestion", return_value=_no_ramp()),
        ):
            _actor_send_user_morning_report(user.model_dump(), wellness.model_dump())

        call_kwargs = mock_tg.send_message.call_args[1]
        keyboard = call_kwargs["reply_markup"]
        assert "inline_keyboard" in keyboard
        first_btn = keyboard["inline_keyboard"][0][0]
        assert "web_app" in first_btn
        assert first_btn["web_app"]["url"].endswith(f"/coach?date={wellness.date}")

    def _send_with_workout(self, *, category: str, hrv_status: str, sport: str = "Run", settings=None) -> dict:
        """Send the report for a day with one workout that has steps only in `workout_doc`."""
        from tasks.actors.reports import _actor_send_user_morning_report

        wellness = self._make_wellness().model_copy(update={"recovery_category": category})
        workout = MagicMock(
            id=7,
            type=sport,
            description="- 10m 95-99% LTHR",
            workout_doc={"steps": [{"duration": 600, "hr": {"units": "%lthr", "start": 95, "end": 99}}]},
        )
        workout.name = "Tempo"
        mock_tg = MagicMock()
        with (
            patch("tasks.actors.reports.TelegramTool", return_value=mock_tg),
            patch("tasks.actors.reports.build_morning_message", return_value="Header"),
            patch("tasks.utils.RampTrainingSuggestion", return_value=_no_ramp()),
            patch("tasks.actors.reports.User") as mock_user_orm,
            patch("tasks.actors.reports.HrvAnalysis.get", return_value=MagicMock(status=hrv_status)),
            patch("tasks.actors.reports.ScheduledWorkout.get_for_date", return_value=[workout]),
            patch("tasks.actors.reports.AthleteSettings.get", return_value=settings),
        ):
            mock_user_orm.detect_threshold_drift.return_value = None
            _actor_send_user_morning_report(_user(id=1).model_dump(), wellness.model_dump())
        return mock_tg.send_message.call_args[1]

    @staticmethod
    def _callbacks(message: dict) -> list[str | None]:
        return [btn.get("callback_data") for row in message["reply_markup"]["inline_keyboard"] for btn in row]

    def test_adaptation_warning_reads_workout_doc(self):
        settings = MagicMock(lthr=170, max_hr=190, ftp=None, hr_zones=[136, 152, 160, 169, 174, 180, 190])
        message = self._send_with_workout(category="moderate", hrv_status="green", settings=settings)
        assert "Tempo" in message["text"]
        assert "max Z2" in message["text"]
        assert "adapt:7" in self._callbacks(message)

    def test_no_adaptation_warning_without_a_limit(self):
        settings = MagicMock(lthr=170, max_hr=190, ftp=None, hr_zones=[136, 152, 160, 169, 174, 180, 190])
        message = self._send_with_workout(category="good", hrv_status="green", settings=settings)
        assert message["text"] == "Header"
        assert "adapt:7" not in self._callbacks(message)

    def test_no_adaptation_warning_without_thresholds(self):
        message = self._send_with_workout(category="moderate", hrv_status="green", sport="WeightTraining")
        assert message["text"] == "Header"

    def test_threshold_pace_drift_renders_pace_units_not_bpm(self):
        """Regression: pre-2026-05-08 the morning-report drift line was hardcoded
        ``LTHR {sport}: ... bpm`` for every alert. THRESHOLD_PACE alerts (s/km
        in measured/config) got mislabelled as LTHR-with-bpm.
        """
        from data.db.dto import DriftAlertDTO, ThresholdDriftDTO
        from tasks.actors.reports import _actor_send_user_morning_report

        user = _user(id=1)
        wellness = self._make_wellness()
        drift = ThresholdDriftDTO(
            alerts=[
                DriftAlertDTO(
                    sport="Run",
                    metric="THRESHOLD_PACE",
                    measured=346,  # 5:46/km
                    config_value=295,  # 4:55/km
                    diff_pct=17.2,
                    message="",
                ),
            ]
        )

        mock_tg = MagicMock()
        with (
            patch("tasks.actors.reports.TelegramTool", return_value=mock_tg),
            patch("tasks.actors.reports.build_morning_message", return_value="Header"),
            patch("tasks.utils.RampTrainingSuggestion", return_value=_no_ramp()),
            patch("tasks.actors.reports.User") as mock_user_orm,
        ):
            mock_user_orm.detect_threshold_drift.return_value = drift
            _actor_send_user_morning_report(user.model_dump(), wellness.model_dump())

        text = mock_tg.send_message.call_args[1]["text"]
        # Pace-formatted, not raw seconds
        assert "4:55/km" in text
        assert "5:46/km" in text
        # Drift alert is THRESHOLD_PACE only — LTHR header must not surface, and
        # the pace-line must explicitly appear so we catch a regression where
        # the alert silently drops to nothing.
        assert "Threshold pace Run" in text
        assert "LTHR Run" not in text
        assert "295 bpm" not in text and "346 bpm" not in text

    def test_lthr_drift_still_renders_bpm(self):
        """LTHR alert path still says «LTHR ... bpm» (untouched by the fix)."""
        from data.db.dto import DriftAlertDTO, ThresholdDriftDTO
        from tasks.actors.reports import _actor_send_user_morning_report

        user = _user(id=1)
        wellness = self._make_wellness()
        drift = ThresholdDriftDTO(
            alerts=[
                DriftAlertDTO(
                    sport="Run",
                    metric="LTHR",
                    measured=152,
                    config_value=165,
                    diff_pct=-8.1,
                    message="",
                ),
            ]
        )

        mock_tg = MagicMock()
        with (
            patch("tasks.actors.reports.TelegramTool", return_value=mock_tg),
            patch("tasks.actors.reports.build_morning_message", return_value="Header"),
            patch("tasks.utils.RampTrainingSuggestion", return_value=_no_ramp()),
            patch("tasks.actors.reports.User") as mock_user_orm,
        ):
            mock_user_orm.detect_threshold_drift.return_value = drift
            _actor_send_user_morning_report(user.model_dump(), wellness.model_dump())

        text = mock_tg.send_message.call_args[1]["text"]
        assert "LTHR Run" in text
        assert "165 bpm" in text
        assert "152 bpm" in text


# ---------------------------------------------------------------------------
# actor_compose_user_morning_report
# ---------------------------------------------------------------------------


class TestActorComposeMorningReport:
    """actor_compose_user_morning_report checks data readiness before generating."""

    def _make_wellness_row(self, **overrides) -> MagicMock:
        """Create a mock Wellness ORM row with all required fields."""
        row = MagicMock(user_id=1, date=local_today().isoformat())
        row.sleep_score = overrides.get("sleep_score", 72.0)
        row.sleep_secs = overrides.get("sleep_secs", 28000)
        row.recovery_score = overrides.get("recovery_score", 78.0)
        row.ai_recommendation = overrides.get("ai_recommendation", None)
        return row

    def _mock_session(self, *, wellness_row=None) -> MagicMock:
        """Create a mock DB session: an active user and the given wellness row."""
        session = MagicMock()
        session.__enter__ = MagicMock(return_value=session)
        session.__exit__ = MagicMock(return_value=False)
        session.get.return_value = MagicMock(is_active=True)
        session.execute.return_value.scalar_one_or_none.return_value = wellness_row
        return session

    def _compose(self, wellness, *, has_scores: bool = True) -> MagicMock:
        """Run the actor for ``wellness`` up to the generation, which returns no text."""
        from tasks.actors import actor_compose_user_morning_report

        mock_mcp = MagicMock()
        mock_mcp.generate_morning_report_via_mcp.return_value = None
        with (
            patch("tasks.actors.reports.get_sync_session", return_value=self._mock_session(wellness_row=wellness)),
            patch("tasks.actors.common.Wellness.has_sleep_score_since", return_value=has_scores),
            patch("tasks.actors.reports.MCPTool", return_value=mock_mcp),
        ):
            actor_compose_user_morning_report(_user(id=1).model_dump())
        return mock_mcp.generate_morning_report_via_mcp

    def test_returns_early_when_no_wellness_row(self):
        """No wellness row for today → MCPTool never instantiated."""
        from tasks.actors import actor_compose_user_morning_report

        user = _user(id=1)
        mock_session = self._mock_session(wellness_row=None)

        with (
            patch("tasks.actors.reports.get_sync_session", return_value=mock_session),
            patch("tasks.actors.reports.MCPTool") as mock_mcp_cls,
        ):
            actor_compose_user_morning_report(user.model_dump())

        mock_mcp_cls.assert_not_called()

    def test_generates_with_sleep_score(self):
        self._compose(self._make_wellness_row()).assert_called_once()

    def test_generates_with_duration_only_for_user_without_scores(self):
        """COROS sends no sleep score at all (#553)."""
        self._compose(self._make_wellness_row(sleep_score=None), has_scores=False).assert_called_once()

    def test_skips_duration_only_for_user_with_scores(self):
        self._compose(self._make_wellness_row(sleep_score=None)).assert_not_called()

    def test_skips_without_sleep_data(self):
        wellness = self._make_wellness_row(sleep_score=None, sleep_secs=None)
        self._compose(wellness, has_scores=False).assert_not_called()

    def test_skips_without_recovery_score(self):
        self._compose(self._make_wellness_row(recovery_score=None)).assert_not_called()

    def test_returns_early_when_ai_recommendation_already_set(self):
        """Wellness row already has ai_recommendation → no regeneration."""
        from tasks.actors import actor_compose_user_morning_report

        user = _user(id=1)
        wellness = self._make_wellness_row(ai_recommendation="Existing report")
        mock_session = self._mock_session(wellness_row=wellness)

        with (
            patch("tasks.actors.reports.get_sync_session", return_value=mock_session),
            patch("tasks.actors.reports.MCPTool") as mock_mcp_cls,
        ):
            actor_compose_user_morning_report(user.model_dump())

        mock_mcp_cls.assert_not_called()

    def test_returns_early_when_user_is_inactive(self):
        """Pre-check race regression: Telegram-403 sendMessage flips
        `users.is_active=False` (via `User.set_active_by_chat_id`) while the
        morning-report message is in flight in the Dramatiq queue. Without the
        pre-check the actor would claim the sentinel, instantiate MCPTool, and
        the MCP middleware's `get_by_mcp_token(... AND is_active=True)` would
        reject → unhandled HTTPStatusError(401) → Sentry stack.

        The pre-check must run BEFORE the SELECT FOR UPDATE sentinel claim:
        - no `MCPTool` instantiation
        - no `session.execute(...)` (sentinel SELECT FOR UPDATE) call
        """
        from tasks.actors import actor_compose_user_morning_report

        user = _user(id=1)
        # User row with is_active=False — the smoking gun.
        inactive_user = MagicMock(is_active=False)

        session = MagicMock()
        session.__enter__ = MagicMock(return_value=session)
        session.__exit__ = MagicMock(return_value=False)
        session.get.return_value = inactive_user

        with (
            patch("tasks.actors.reports.get_sync_session", return_value=session),
            patch("tasks.actors.reports.MCPTool") as mock_mcp_cls,
        ):
            actor_compose_user_morning_report(user.model_dump())

        mock_mcp_cls.assert_not_called()
        # Sentinel claim must NOT have been attempted — pre-check is the
        # FIRST thing the actor does, so nothing should have run yet.
        session.execute.assert_not_called()

    def test_returns_early_when_user_missing(self):
        """If `session.get(User, user.id)` returns None (row deleted between
        scheduler dispatch and actor run) — same early-out, no sentinel claim."""
        from tasks.actors import actor_compose_user_morning_report

        user = _user(id=1)

        session = MagicMock()
        session.__enter__ = MagicMock(return_value=session)
        session.__exit__ = MagicMock(return_value=False)
        session.get.return_value = None

        with (
            patch("tasks.actors.reports.get_sync_session", return_value=session),
            patch("tasks.actors.reports.MCPTool") as mock_mcp_cls,
        ):
            actor_compose_user_morning_report(user.model_dump())

        mock_mcp_cls.assert_not_called()
        session.execute.assert_not_called()

    def test_returns_early_when_mcp_generates_no_text(self):
        """MCPTool returns None → send not called and AI recommendation cleared back to None.

        The actor still commits twice on this path (sentinel claim + sentinel
        cleanup), but neither commit persists generated text — the wellness
        row's ``ai_recommendation`` ends up cleared.
        """
        from tasks.actors import actor_compose_user_morning_report

        user = _user(id=1)
        wellness = self._make_wellness_row()
        mock_session = self._mock_session(wellness_row=wellness)

        mock_mcp = MagicMock()
        mock_mcp.generate_morning_report_via_mcp.return_value = None

        with (
            patch("tasks.actors.reports.get_sync_session", return_value=mock_session),
            patch("tasks.actors.reports.MCPTool", return_value=mock_mcp),
            patch("tasks.actors.reports._actor_send_user_morning_report") as mock_send,
        ):
            actor_compose_user_morning_report(user.model_dump())

        mock_send.send.assert_not_called()
        assert wellness.ai_recommendation is None

    def test_saves_ai_recommendation_and_dispatches_send(self):
        """Successful generation → saves to DB and dispatches send actor.

        The actor commits twice on the happy path (transaction 1 = sentinel
        claim, transaction 2 = persisted text); both share the same patched
        session, so we only assert ``call_count >= 2``.
        """
        from tasks.actors import actor_compose_user_morning_report

        user = _user(id=1)
        wellness = self._make_wellness_row()
        mock_session_ctx = self._mock_session(wellness_row=wellness)

        mock_mcp = MagicMock()
        mock_mcp.generate_morning_report_via_mcp.return_value = "Generated morning report"

        with (
            patch("tasks.actors.reports.get_sync_session", return_value=mock_session_ctx),
            patch("tasks.actors.reports.MCPTool", return_value=mock_mcp),
            patch("tasks.actors.reports._actor_send_user_morning_report") as mock_send,
            patch("tasks.actors.reports.WellnessPostDTO"),
        ):
            actor_compose_user_morning_report(user.model_dump())

        # ai_recommendation saved on the row
        assert wellness.ai_recommendation == "Generated morning report"
        assert mock_session_ctx.__enter__.return_value.commit.call_count >= 2

        # send actor dispatched
        mock_send.send.assert_called_once()


# ---------------------------------------------------------------------------
# Auto-update wiring: ramp test with R²≥0.85 dispatches actor_update_zones
# without waiting for the user to tap the button. Regression guard against
# refactors that drop the dispatch (per code review H1, 2026-05-08).
# ---------------------------------------------------------------------------


class TestRampAutoUpdateWiring:
    """`_actor_send_activity_notification` must call `actor_update_zones.send`
    iff `build_ramp_test_message` returns auto_update_fired=True.
    """

    def _common_patches(self):
        """Mock everything outside the auto-update branch we want to test."""
        from data.db import Activity, ActivityHrv

        activity = MagicMock(spec=Activity)
        activity.id = "i999"
        activity.type = "Ride"
        activity.start_date_local = str(date.today())
        activity.user_id = 1
        activity.is_race = False
        activity.rpe = 7

        hrv = MagicMock(spec=ActivityHrv)
        hrv.threshold_r_squared = 0.92
        hrv.hrvt2_pace = None

        session_ctx = MagicMock()
        session_ctx.__enter__ = MagicMock(
            return_value=MagicMock(get=lambda model, _id: activity if model is Activity else hrv)
        )
        session_ctx.__exit__ = MagicMock(return_value=False)

        return activity, hrv, session_ctx

    def test_high_tier_dispatches_actor_update_zones(self):
        from tasks.actors.activities import _actor_send_activity_notification

        activity, hrv, session_ctx = self._common_patches()
        with (
            patch("tasks.actors.activities.get_sync_session", return_value=session_ctx),
            patch("tasks.actors.activities._is_ramp_test_activity", return_value=True),
            patch(
                "tasks.actors.activities.AthleteSettings.get",
                return_value=MagicMock(lthr=170, ftp=208, threshold_pace=287.0),
            ),
            patch("tasks.actors.activities.parse_pace_to_sec", return_value=287),
            patch("tasks.actors.activities.TelegramTool"),
            patch(
                "tasks.actors.activities.build_ramp_test_message",
                return_value=("ramp message", False, True),  # show_button=False, auto_update_fired=True
            ),
            patch("tasks.actors.activities.actor_update_zones") as mock_actor,
            patch("tasks.actors.activities.set_language"),
        ):
            _actor_send_activity_notification(None, _user(), "i999")

        mock_actor.send.assert_called_once_with(user=_user())

    def test_medium_tier_does_not_dispatch(self):
        """Button-tier (auto_update_fired=False) must NOT call actor_update_zones —
        user has to tap the button explicitly."""
        from tasks.actors.activities import _actor_send_activity_notification

        activity, hrv, session_ctx = self._common_patches()
        with (
            patch("tasks.actors.activities.get_sync_session", return_value=session_ctx),
            patch("tasks.actors.activities._is_ramp_test_activity", return_value=True),
            patch(
                "tasks.actors.activities.AthleteSettings.get",
                return_value=MagicMock(lthr=170, ftp=208, threshold_pace=287.0),
            ),
            patch("tasks.actors.activities.parse_pace_to_sec", return_value=287),
            patch("tasks.actors.activities.TelegramTool"),
            patch(
                "tasks.actors.activities.build_ramp_test_message",
                return_value=("ramp message", True, False),  # show_button=True, auto_update_fired=False
            ),
            patch("tasks.actors.activities.actor_update_zones") as mock_actor,
            patch("tasks.actors.activities.set_language"),
        ):
            _actor_send_activity_notification(None, _user(), "i999")

        mock_actor.send.assert_not_called()

    def test_no_drift_does_not_dispatch(self):
        """No drift fired (both flags False) — actor untouched."""
        from tasks.actors.activities import _actor_send_activity_notification

        activity, hrv, session_ctx = self._common_patches()
        with (
            patch("tasks.actors.activities.get_sync_session", return_value=session_ctx),
            patch("tasks.actors.activities._is_ramp_test_activity", return_value=True),
            patch(
                "tasks.actors.activities.AthleteSettings.get",
                return_value=MagicMock(lthr=170, ftp=208, threshold_pace=287.0),
            ),
            patch("tasks.actors.activities.parse_pace_to_sec", return_value=287),
            patch("tasks.actors.activities.TelegramTool"),
            patch(
                "tasks.actors.activities.build_ramp_test_message",
                return_value=("ramp message", False, False),
            ),
            patch("tasks.actors.activities.actor_update_zones") as mock_actor,
            patch("tasks.actors.activities.set_language"),
        ):
            _actor_send_activity_notification(None, _user(), "i999")

        mock_actor.send.assert_not_called()


class TestSilentExitsAreLogged:
    """The pipeline names the reason when it stops without a card (#529)."""

    def _notify(self) -> MagicMock:
        with (
            patch("tasks.actors.activities.logger") as log,
            patch("tasks.actors.activities.TelegramTool") as telegram,
        ):
            _actor_send_activity_notification(None, _user(), "i1")
        telegram.assert_not_called()
        return log

    def test_missing_activity(self):
        log = self._notify()

        log.info.assert_called_once()
        assert "i1" in log.info.call_args.args

    def test_activity_of_another_day(self):
        with get_sync_session() as session:
            session.add(Activity(id="i1", user_id=1, start_date_local="2026-04-01", type="Run"))
            session.commit()

        log = self._notify()

        log.info.assert_called_once()
        assert log.info.call_args.args[1:] == ("i1", "2026-04-01")


# ---------------------------------------------------------------------------
# Tenant-guard regression — `_actor_send_activity_notification` must refuse to
# render foreign-tenant data even if a stray webhook / replayed Dramatiq
# message arrives with an activity_id whose owner differs from `user.id`.
# Mirrors security review §Medium, 2026-05-11.
# ---------------------------------------------------------------------------


class TestActivityNotificationTenantGuard:
    """If `activity_row.user_id != user.id`, the actor returns early without
    sending the Telegram message. Defence-in-depth on top of the FK chain.
    """

    def test_tenant_mismatch_skips_send(self):
        from data.db import Activity, ActivityHrv
        from tasks.actors.activities import _actor_send_activity_notification

        foreign_activity = MagicMock(spec=Activity)
        foreign_activity.id = "i999"
        foreign_activity.type = "Run"
        foreign_activity.start_date_local = str(date.today())
        foreign_activity.user_id = 42  # owned by user 42, not the dispatcher's user.id=1
        foreign_activity.is_race = False
        foreign_activity.rpe = None

        hrv = MagicMock(spec=ActivityHrv)

        def _session_get(model, _id):
            if model is Activity:
                return foreign_activity
            if model is ActivityHrv:
                return hrv
            return None

        session = MagicMock(
            get=_session_get, execute=MagicMock(return_value=MagicMock(scalars=MagicMock(return_value=iter([]))))
        )
        session_ctx = MagicMock()
        session_ctx.__enter__ = MagicMock(return_value=session)
        session_ctx.__exit__ = MagicMock(return_value=False)

        tg_mock = MagicMock()
        with (
            patch("tasks.actors.activities.get_sync_session", return_value=session_ctx),
            patch("tasks.actors.activities.TelegramTool", return_value=tg_mock),
            patch("tasks.actors.activities.set_language"),
        ):
            _actor_send_activity_notification(None, _user(id=1), "i999")

        # Cross-tenant data must NOT be rendered into this user's chat.
        tg_mock.send_message.assert_not_called()


class TestActivityNotificationLinkButton:
    """Post-activity notification always carries a `web_app` button linking to
    `/activity/{id}`. Two branches: with the RPE keyboard (rpe unset) the link
    is appended as the last row; without it (rpe already set) the link is the
    sole row. Regression guard for the `.append(link_row)` / branch wiring.
    """

    def _run(self, *, rpe):
        from data.db import Activity, ActivityHrv
        from tasks.actors.activities import _actor_send_activity_notification

        activity = MagicMock(spec=Activity)
        activity.id = "i999"
        activity.type = "Run"
        activity.start_date_local = str(date.today())
        activity.user_id = 1
        activity.is_race = False
        activity.rpe = rpe

        hrv = MagicMock(spec=ActivityHrv)

        def _session_get(model, _id):
            if model is Activity:
                return activity
            if model is ActivityHrv:
                return hrv
            return None

        session = MagicMock(
            get=_session_get, execute=MagicMock(return_value=MagicMock(scalars=MagicMock(return_value=iter([]))))
        )
        session_ctx = MagicMock()
        session_ctx.__enter__ = MagicMock(return_value=session)
        session_ctx.__exit__ = MagicMock(return_value=False)

        tg_mock = MagicMock()
        with (
            patch("tasks.actors.activities.get_sync_session", return_value=session_ctx),
            patch("tasks.actors.activities._is_ramp_test_activity", return_value=False),
            patch("tasks.actors.activities.build_post_activity_message", return_value="summary"),
            patch("tasks.actors.activities.TelegramTool", return_value=tg_mock),
            patch("tasks.actors.activities.set_language"),
        ):
            _actor_send_activity_notification(None, _user(id=1), "i999")

        tg_mock.send_message.assert_called_once()
        return tg_mock.send_message.call_args.kwargs["reply_markup"]

    def test_link_row_appended_below_rpe_keyboard(self):
        """rpe is None → RPE keyboard (2 rows) + link row appended as the last."""
        keyboard = self._run(rpe=None)["inline_keyboard"]
        # RPE buttons still present (first row carries `rpe:` callbacks).
        assert all(btn["callback_data"].startswith("rpe:") for btn in keyboard[0])
        link_btn = keyboard[-1][0]
        assert link_btn["web_app"]["url"].endswith("/activity/i999")

    def test_link_is_sole_row_when_rpe_already_set(self):
        """rpe set → no RPE keyboard, link button is the only row."""
        keyboard = self._run(rpe=7)["inline_keyboard"]
        assert len(keyboard) == 1
        link_btn = keyboard[0][0]
        assert "callback_data" not in link_btn
        assert link_btn["web_app"]["url"].endswith("/activity/i999")


async def test_activity_notification_uses_the_load_order_of_the_sport(monkeypatch):
    """Equal power and HR loads: the synced setting decides which one the card names (#532)."""
    today = local_today()
    async with get_session() as session:
        session.add(
            Activity(
                id="i532",
                user_id=1,
                type="Ride",
                start_date_local=str(today),
                icu_training_load=41,
                power_load=41,
                hr_load=41,
            )
        )
        await session.commit()
    await AthleteSettings.upsert(user_id=1, sport="Ride", load_order="HR_POWER_PACE")
    await AthleteSettings.upsert(user_id=1, sport="Run", load_order="POWER_HR_PACE")

    tg = MagicMock()
    monkeypatch.setattr("tasks.actors.activities.TelegramTool", lambda user: tg)
    await asyncio.to_thread(_actor_send_activity_notification, None, _user(), "i532")

    assert "TSS 41 (пульс)" in tg.send_message.call_args.kwargs["text"]


_HRV_STATUSES = ["processed", "no_rr_data", "too_short", "low_quality", "no_fit_file", "error"]


class TestActivityNotificationHrvStatus:
    """The FIT-analysis status does not gate the notification (#510): a Run/Ride
    without usable RR data gets the card without the HRV blocks, and a ramp test
    gets the ramp message with the reason.
    """

    def _run(self, status, *, is_ramp=False):
        from tasks.actors.activities import _actor_send_activity_notification

        activity = Activity(
            id="i999", user_id=1, type="Run", start_date_local=str(date.today()), moving_time=2978, is_race=False
        )
        hrv = ActivityHrv(activity_id="i999", activity_type="Run", processing_status=status)

        def _session_get(model, _id):
            return {Activity: activity, ActivityHrv: hrv}.get(model)

        session = MagicMock(
            get=_session_get, execute=MagicMock(return_value=MagicMock(scalars=MagicMock(return_value=iter([]))))
        )
        session_ctx = MagicMock()
        session_ctx.__enter__ = MagicMock(return_value=session)
        session_ctx.__exit__ = MagicMock(return_value=False)

        tg_mock = MagicMock()
        with (
            patch("tasks.actors.activities.get_sync_session", return_value=session_ctx),
            patch("tasks.actors.activities._is_ramp_test_activity", return_value=is_ramp),
            patch("tasks.actors.activities._load_work_segments", return_value=None),
            patch("tasks.actors.activities.AthleteSettings.get", return_value=None),
            patch("tasks.actors.activities.actor_update_zones") as update_zones,
            patch("tasks.actors.activities.TelegramTool", return_value=tg_mock),
        ):
            _actor_send_activity_notification(FitProcessingResultDTO(status=status), _user(id=1), "i999")

        tg_mock.send_message.assert_called_once()
        update_zones.send.assert_not_called()
        return tg_mock.send_message.call_args.kwargs

    @pytest.mark.parametrize("status", _HRV_STATUSES)
    def test_notification_is_sent_for_every_status(self, status):
        sent = self._run(status)

        assert "49m" in sent["text"]
        for hrv_block in ("DFA a1", "Ra:", "HRVT1", "Da:"):
            assert hrv_block not in sent["text"]
        keyboard = sent["reply_markup"]["inline_keyboard"]
        assert keyboard[0][0]["callback_data"].startswith("rpe:i999:")
        assert keyboard[-1][0]["web_app"]["url"].endswith("/activity/i999")

    @pytest.mark.parametrize(
        "status, reason",
        [
            ("no_rr_data", "в записи нет RR-интервалов"),
            ("low_quality", "RR-сигнал слишком шумный"),
            ("too_short", "(0 < 20)"),  # diagnose_hrv_thresholds: too_few_points
        ],
    )
    def test_ramp_test_without_rr_data_gets_the_reason(self, status, reason):
        sent = self._run(status, is_ramp=True)

        assert "Ramp Test" in sent["text"]
        assert reason in sent["text"]
        assert sent["reply_markup"] is None


class TestGenerateAndSaveWeeklyReport:
    """`generate_and_save_weekly_report` mirrors the morning-report pre-check
    contract: bail out cleanly when the user no longer exists / is inactive
    rather than letting `MCPTool` hit a 401 from the MCP middleware."""

    def test_returns_none_when_user_is_inactive(self):
        """Telegram-block race: scheduler dispatched the weekly cron while the
        user was active, but a parallel `sendMessage` 403'd and flipped
        `is_active=False` before this actor ran. Must short-circuit BEFORE
        MCPTool — the middleware filters `is_active=True` and would 401."""
        from tasks.actors.reports import generate_and_save_weekly_report

        user = _user(id=1)
        inactive_user = MagicMock(is_active=False)

        session = MagicMock()
        session.__enter__ = MagicMock(return_value=session)
        session.__exit__ = MagicMock(return_value=False)
        session.get.return_value = inactive_user

        with (
            patch("tasks.actors.reports.get_sync_session", return_value=session),
            patch("tasks.actors.reports.MCPTool") as mock_mcp_cls,
        ):
            result = generate_and_save_weekly_report(user)

        assert result is None
        mock_mcp_cls.assert_not_called()

    def test_returns_none_when_user_missing(self):
        """User row deleted between dispatch and run → same early-out, no MCP call."""
        from tasks.actors.reports import generate_and_save_weekly_report

        user = _user(id=1)

        session = MagicMock()
        session.__enter__ = MagicMock(return_value=session)
        session.__exit__ = MagicMock(return_value=False)
        session.get.return_value = None

        with (
            patch("tasks.actors.reports.get_sync_session", return_value=session),
            patch("tasks.actors.reports.MCPTool") as mock_mcp_cls,
        ):
            result = generate_and_save_weekly_report(user)

        assert result is None
        mock_mcp_cls.assert_not_called()


# ---------------------------------------------------------------------------
# actor_send_achievement_notification
# ---------------------------------------------------------------------------


class TestAchievementNotification:
    """The notification is built from the raw ``ACTIVITY_ACHIEVEMENTS`` payload."""

    @staticmethod
    def _sent_text(**payload) -> str | None:
        """Text of the sent message, or None when nothing was sent."""
        activity = {"id": "i1", "name": "Morning", "icu_rolling_ftp": 290, "icu_rolling_ftp_delta": 0, "icu_ctl": 41.6}
        with patch("tasks.actors.activities.TelegramTool") as mock_tg:
            actor_send_achievement_notification(_user(), {**activity, **payload})
        send = mock_tg.return_value.send_message
        return send.call_args.kwargs["text"] if send.called else None

    def test_only_best_pace_names_the_record_without_ftp(self):
        text = self._sent_text(
            type="Run",
            icu_achievements=[{"id": "pa0_77", "type": "BEST_PACE", "secs": 1358, "distance": 5000.0}],
        )
        assert text == "🏆 Новое достижение!\nMorning\n🏆 5 км — 22:38 (4:32/km)\n📊 CTL: 42"

    @pytest.mark.parametrize("achievements", [[], None, [{"id": "x", "type": "SOMETHING_NEW"}]])
    def test_nothing_rendered_means_nothing_sent(self, achievements):
        """FTP and CTL alone are not an achievement."""
        assert self._sent_text(type="Run", icu_achievements=achievements) is None

    def test_run_ftp_up_names_the_sport(self):
        text = self._sent_text(
            type="Run",
            icu_rolling_ftp_delta=5,
            icu_achievements=[{"id": "ftp_up", "type": "FTP_UP", "watts": 335, "secs": 480}],
        )
        assert "⚡ FTP (Бег): 290 W (+5) — 335 W за 8m" in text

    def test_unchanged_ftp_is_not_shown(self):
        text = self._sent_text(
            type="VirtualRide",
            icu_achievements=[{"id": "ps0_7200", "type": "BEST_POWER", "watts": 250, "secs": 7200}],
        )
        assert "🏆 120m рекорд: 250 W" in text
        assert "FTP" not in text

    def test_ftp_change_alone_is_sent(self):
        text = self._sent_text(type="VirtualRide", icu_rolling_ftp_delta=5, icu_achievements=[])
        assert "⚡ FTP (Вело): +5 → 290 W" in text

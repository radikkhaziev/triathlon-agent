"""Activities that are gone from Intervals.icu are dropped on our side too (issues #519, #554)."""

from collections.abc import Sequence
from datetime import date, timedelta
from unittest.mock import MagicMock, patch

import pytest

import cli
from data.db import (
    Activity,
    ActivityDetail,
    ActivityHrv,
    ActivityWeather,
    Race,
    ScheduledWorkout,
    TrainingLog,
    User,
    UserDTO,
    Wellness,
    get_sync_session,
)
from data.intervals.client import IntervalsCredsMissingError, IntervalsRateLimitError
from tasks.actors.activities import (
    _actor_post_process_fit_file,
    _actor_update_analityc_tables,
    actor_delete_activity,
    actor_update_activity_details,
)
from tasks.actors.training_log import actor_fill_training_log
from tasks.dto import FitProcessingResultDTO, local_today

_DT = date(2026, 11, 18)
_MODULE = "tasks.actors.activities"


def _user(user_id: int = 1) -> UserDTO:
    return UserDTO(id=user_id, chat_id="111", username="tester", athlete_id="i001")


def _add(*rows) -> None:
    with get_sync_session() as session:
        for row in rows:
            session.add(row)
            session.flush()
        session.commit()


def _activity(activity_id: str, *, user_id: int = 1, dt: date = _DT, **kw) -> Activity:
    values = {"type": "Run", "source": "GARMIN_CONNECT", "moving_time": 2700, "icu_training_load": 53.0} | kw
    return Activity(id=activity_id, user_id=user_id, start_date_local=dt.isoformat(), **values)


def _log(activity_id: str, *, source: str = "none", sport: str = "Run", dt: date = _DT) -> TrainingLog:
    return TrainingLog(
        user_id=1, date=dt.isoformat(), sport=sport, source=source, actual_activity_id=activity_id, actual_sport=sport
    )


def _ids(model, column: str = "id") -> set:
    with get_sync_session() as session:
        return {getattr(row, column) for row in session.query(model).all()}


def _log_rows() -> list[TrainingLog]:
    with get_sync_session() as session:
        return list(session.query(TrainingLog).all())


class TestDeleteForUser:
    def test_removes_the_activity_and_its_derived_rows(self):
        _add(_activity("dup"), _activity("kept"))
        _add(
            ActivityDetail(activity_id="dup"),
            ActivityHrv(activity_id="dup", activity_type="Run", processing_status="processed"),
            ActivityWeather(activity_id="dup"),
            ActivityDetail(activity_id="kept"),
            _log("dup"),
            _log("kept"),
        )

        assert Activity.delete_for_user(1, "dup") == _DT

        assert _ids(Activity) == {"kept"}
        assert _ids(ActivityDetail, "activity_id") == {"kept"}
        assert _ids(ActivityHrv, "activity_id") == set()
        assert _ids(ActivityWeather, "activity_id") == set()
        assert _ids(TrainingLog, "actual_activity_id") == {"kept"}

    def test_another_users_activity_is_not_deleted(self):
        _add(User(id=2, chat_id="222", role="athlete"))
        _add(_activity("foreign", user_id=2))

        assert Activity.delete_for_user(1, "foreign") is None
        assert _ids(Activity) == {"foreign"}

    def test_unknown_activity_is_a_no_op(self):
        assert Activity.delete_for_user(1, "missing") is None

    def test_activity_with_a_race_is_kept(self):
        _add(_activity("race", is_race=True))
        _add(Race(user_id=1, activity_id="race", name="HM"), _log("race"))

        assert Activity.delete_for_user(1, "race") is None
        assert _ids(Activity) == {"race"}
        assert _ids(TrainingLog, "actual_activity_id") == {"race"}

    def test_plan_moves_to_the_remaining_copy(self):
        """The plan was matched to the deleted copy: the other one takes it over."""
        _add(
            _activity("dup"),
            _activity("kept"),
            _activity("swim", type="Swim"),
            Wellness(user_id=1, date=_DT.isoformat(), ctl=50.0, atl=55.0),
            ScheduledWorkout(
                id=1, user_id=1, start_date_local=_DT.isoformat(), type="Run", name="Tempo", category="WORKOUT"
            ),
        )
        _add(_log("dup", source="humango"), _log("kept"), _log("swim", sport="Swim"))

        Activity.delete_for_user(1, "dup")
        assert _ids(TrainingLog, "actual_activity_id") == {"swim"}

        actor_fill_training_log(_user(), _DT)
        logs = {log.actual_activity_id: log.source for log in _log_rows()}
        assert logs == {"kept": "humango", "swim": "none"}

    def test_log_with_an_old_date_is_removed(self):
        _add(_activity("moved"), _log("moved", dt=_DT - timedelta(days=1)))

        Activity.delete_for_user(1, "moved")

        assert _log_rows() == []

    def test_matched_plan_of_the_remaining_copy_is_untouched(self):
        _add(_activity("dup"), _activity("kept"), _log("dup"), _log("kept", source="humango"))

        Activity.delete_for_user(1, "dup")

        assert [(log.actual_activity_id, log.source) for log in _log_rows()] == [("kept", "humango")]


def _client(detail: dict | None = None, listed: Sequence[str] | Exception = (), source: str = "GARMIN_CONNECT"):
    client = MagicMock()
    client.__enter__.return_value = client
    client.get_activity_detail.return_value = detail
    if isinstance(listed, Exception):
        client.get_activities.side_effect = listed
    else:
        client.get_activities.return_value = [MagicMock(id=i, source=source) for i in listed]
    return client


# What Intervals.icu answers for a record it no longer lists (issue #554).
_HIDDEN = {
    "id": "dup",
    "start_date_local": f"{_DT.isoformat()}T08:09:26",
    "icu_training_load": None,
    "icu_sync_date": None,
}


class TestActorDeleteActivity:
    @pytest.fixture(autouse=True)
    def _fit_dir(self, tmp_path):
        self.fit = tmp_path / "dup.fit"
        self.fit.write_bytes(b"fit")
        with patch(f"{_MODULE}._FIT_DIR", tmp_path):
            yield

    def _run(self, dt: date, activity_id: str = "dup", client: MagicMock | None = None):
        _add(_activity("dup", dt=dt))
        with (
            patch(f"{_MODULE}.IntervalsSyncClient.for_user", return_value=client or _client()),
            patch(f"{_MODULE}.actor_after_activity_update") as after,
            patch(f"{_MODULE}.actor_fill_training_log_post") as post,
            patch(f"{_MODULE}.actor_snapshot_endurance_scores") as endurance,
            patch(f"{_MODULE}.actor_recalc_sport_load") as self.recalc,
        ):
            actor_delete_activity(_user(), activity_id)
        return after, post, endurance

    def test_past_day_is_recomputed_together_with_today(self):
        after, post, endurance = self._run(_DT)

        assert [c.kwargs["dt"] for c in after.send.call_args_list] == [_DT, local_today()]
        assert post.send_with_options.call_args.kwargs["kwargs"]["dt"] == _DT + timedelta(days=1)
        self.recalc.send.assert_called_once_with(user=_user(), from_dt=_DT)
        endurance.send.assert_called_once_with(user_id=1)
        assert not self.fit.exists()

    def test_today_is_recomputed_once(self):
        after, post, _ = self._run(local_today())

        after.send.assert_called_once()
        post.send_with_options.assert_not_called()

    def test_nothing_is_recomputed_when_nothing_was_deleted(self):
        after, post, endurance = self._run(_DT, activity_id="missing")

        after.send.assert_not_called()
        self.recalc.send.assert_not_called()
        post.send_with_options.assert_not_called()
        endurance.send.assert_not_called()

    def test_activity_that_still_exists_in_intervals_is_kept(self):
        after, _, _ = self._run(_DT, client=_client({"id": "dup"}))

        assert _ids(Activity) == {"dup"}
        assert self.fit.exists()
        after.send.assert_not_called()

    def test_lost_access_keeps_the_activity(self):
        client = _client()
        client.get_activity_detail.side_effect = IntervalsCredsMissingError(1, "no token")
        self._run(_DT, client=client)

        assert _ids(Activity) == {"dup"}

    def test_hidden_record_is_deleted(self):
        client = _client(_HIDDEN, listed=["kept"])
        after, _, _ = self._run(_DT, client=client)

        assert _ids(Activity) == set()
        client.get_activities.assert_called_once_with(oldest=_DT, newest=_DT)
        assert after.send.call_count == 2

    @pytest.mark.parametrize(
        "detail, listed",
        [
            pytest.param(_HIDDEN, ["dup", "kept"], id="in the list of its day"),
            pytest.param(_HIDDEN, [], id="empty list"),
            pytest.param(_HIDDEN | {"icu_training_load": 0}, ["kept"], id="has a load"),
            pytest.param(_HIDDEN | {"icu_sync_date": "2026-11-18T10:00:00+00:00"}, ["kept"], id="was synced"),
            pytest.param(_HIDDEN | {"start_date_local": None}, ["kept"], id="no date"),
            pytest.param({k: v for k, v in _HIDDEN.items() if k != "icu_sync_date"}, ["kept"], id="no sync date key"),
            pytest.param({k: v for k, v in _HIDDEN.items() if k != "icu_training_load"}, ["kept"], id="no load key"),
            pytest.param(_HIDDEN, IntervalsCredsMissingError(1, "no token"), id="list request failed"),
        ],
    )
    def test_record_that_is_not_hidden_is_kept(self, detail, listed):
        self._assert_kept(_client(detail, listed=listed))

    def test_strava_activity_does_not_prove_the_list(self):
        self._assert_kept(_client(_HIDDEN, listed=["kept"], source="STRAVA"))

    def test_rate_limit_keeps_the_activity_and_reaches_the_retry(self):
        client = _client(_HIDDEN, listed=IntervalsRateLimitError(1, method="GET", path="/activities"))
        with pytest.raises(IntervalsRateLimitError):
            self._run(_DT, client=client)

        assert _ids(Activity) == {"dup"}

    def _assert_kept(self, client: MagicMock):
        after, _, _ = self._run(_DT, client=client)

        assert _ids(Activity) == {"dup"}
        assert self.fit.exists()
        after.send.assert_not_called()


class TestPipelineAfterDeletion:
    """The activity can disappear while its details or FIT file are processed."""

    def test_details_are_not_saved(self):
        with patch(
            f"{_MODULE}.IntervalsSyncClient.for_user", return_value=_client({"id": "gone", "moving_time": 2700})
        ):
            actor_update_activity_details(_user(), "gone")
        assert _ids(ActivityDetail, "activity_id") == set()

    def test_fit_results_are_not_saved(self):
        assert _actor_post_process_fit_file(([800.0] * 400, [], False), _user(), "gone") is None
        assert _actor_update_analityc_tables(FitProcessingResultDTO(status="processed"), _user(), "gone") is None
        assert _ids(ActivityHrv, "activity_id") == set()


class TestPruneCommand:
    @pytest.fixture(autouse=True)
    def _athlete(self):
        with get_sync_session() as session:
            session.get(User, 1).athlete_id = "i001"
            session.commit()
        yield
        with get_sync_session() as session:
            session.get(User, 1).athlete_id = None
            session.commit()

    def _run(self, remote_ids: list[str] | Exception, *, apply: bool):
        client = _client()
        if isinstance(remote_ids, Exception):
            client.get_activities.side_effect = remote_ids
        else:
            client.get_activities.return_value = [MagicMock(id=i) for i in remote_ids]
        with (
            patch("cli.IntervalsSyncClient.for_user", return_value=client),
            patch("cli.actor_delete_activity") as actor,
        ):
            cli._prune_deleted_activities(user_id=1, days=30, apply=apply)
        return [c.kwargs["kwargs"]["activity_id"] for c in actor.send_with_options.call_args_list]

    def test_dry_run_only_lists(self, capsys):
        _add(_activity("dup", dt=local_today()), _activity("kept", dt=local_today()))

        assert self._run(["kept"], apply=False) == []
        out = capsys.readouterr().out
        assert "dup" in out and "kept" not in out
        assert "Dry run: 1 to check" in out

    def test_apply_deletes_only_missing_activities_in_the_window(self):
        old = local_today() - timedelta(days=31)
        _add(_activity("dup", dt=local_today()), _activity("kept", dt=local_today()), _activity("old", dt=old))

        assert self._run(["kept"], apply=True) == ["dup"]

    def test_empty_answer_deletes_nothing(self):
        _add(_activity("a1", dt=local_today()))

        assert self._run([], apply=True) == []

    def test_lost_access_deletes_nothing(self):
        _add(_activity("a1", dt=local_today()))

        assert self._run(IntervalsCredsMissingError(1, "no token"), apply=True) == []

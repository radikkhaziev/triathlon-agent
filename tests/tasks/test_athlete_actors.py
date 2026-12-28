"""Tests for athlete actors: actor_update_zones, actor_sync_athlete_settings, actor_sync_athlete_goals."""

from datetime import date, datetime, timedelta, timezone
from unittest.mock import ANY, MagicMock, patch

import pytest

from data.db import AthleteGoal, User, get_sync_session
from data.db.dto import DriftAlertDTO, ThresholdDriftDTO
from data.db.user import UserDTO
from data.intervals.client import IntervalsAccessError, IntervalsRateLimitError
from data.intervals.dto import AthleteProfileDTO, ScheduledWorkoutDTO, SportSettingsDTO
from tasks.actors.athlets import actor_sync_athlete_goals, actor_sync_athlete_settings
from tasks.dto import local_today


def _user(id: int = 1, chat_id: str = "test_user") -> UserDTO:
    return UserDTO(id=id, chat_id=chat_id, athlete_id="i123")


def _set_user_1(**values) -> None:
    with get_sync_session() as session:
        user = session.get(User, 1)
        for name, value in values.items():
            setattr(user, name, value)
        session.commit()


# ---------------------------------------------------------------------------
# actor_update_zones
# ---------------------------------------------------------------------------


class TestActorUpdateZones:
    def test_no_drift_does_nothing(self):
        from tasks.actors.athlets import actor_update_zones

        with patch("tasks.actors.athlets.User") as mock_user:
            mock_user.detect_threshold_drift.return_value = None
            actor_update_zones(_user())

        mock_user.detect_threshold_drift.assert_called_once_with(user_id=1)

    def test_drift_updates_settings_and_intervals(self):
        from tasks.actors.athlets import actor_update_zones

        drift = ThresholdDriftDTO(
            alerts=[
                DriftAlertDTO(
                    sport="Ride",
                    metric="LTHR",
                    measured=155,
                    config_value=148,
                    diff_pct=4.7,
                    message="HRVT1 stable at 155 bpm",
                ),
            ]
        )

        mock_client = MagicMock()
        with (
            patch("tasks.actors.athlets.User") as mock_user,
            patch("tasks.actors.athlets.AthleteSettings") as mock_settings,
            patch("tasks.actors.athlets.IntervalsSyncClient") as mock_isc,
            patch("tasks.actors.athlets._actor_send_zones_notification") as mock_notify,
        ):
            mock_user.detect_threshold_drift.return_value = drift
            mock_isc.for_user.return_value.__enter__ = MagicMock(return_value=mock_client)
            mock_isc.for_user.return_value.__exit__ = MagicMock(return_value=False)

            actor_update_zones(_user())

        mock_settings.upsert.assert_called_once_with(user_id=1, sport="Ride", lthr=155)
        mock_client.update_sport_settings.assert_called_once_with("Ride", {"lthr": 155})
        mock_notify.send.assert_called_once()
        kwargs = mock_notify.send.call_args.kwargs
        assert kwargs["user"].id == 1  # the error log finds the user only by keyword (#572)
        assert "LTHR Ride: 148 → 155 bpm" in kwargs["updated"]

    def test_multiple_alerts_updates_all(self):
        from tasks.actors.athlets import actor_update_zones

        drift = ThresholdDriftDTO(
            alerts=[
                DriftAlertDTO(
                    sport="Ride",
                    metric="LTHR",
                    measured=155,
                    config_value=148,
                    diff_pct=4.7,
                    message="",
                ),
                DriftAlertDTO(
                    sport="Run",
                    metric="LTHR",
                    measured=170,
                    config_value=162,
                    diff_pct=4.9,
                    message="",
                ),
            ]
        )

        mock_client = MagicMock()
        with (
            patch("tasks.actors.athlets.User") as mock_user,
            patch("tasks.actors.athlets.AthleteSettings") as mock_settings,
            patch("tasks.actors.athlets.IntervalsSyncClient") as mock_isc,
            patch("tasks.actors.athlets._actor_send_zones_notification"),
        ):
            mock_user.detect_threshold_drift.return_value = drift
            mock_isc.for_user.return_value.__enter__ = MagicMock(return_value=mock_client)
            mock_isc.for_user.return_value.__exit__ = MagicMock(return_value=False)

            actor_update_zones(_user())

        assert mock_settings.upsert.call_count == 2
        mock_settings.upsert.assert_any_call(user_id=1, sport="Ride", lthr=155)
        mock_settings.upsert.assert_any_call(user_id=1, sport="Run", lthr=170)
        assert mock_client.update_sport_settings.call_count == 2

    def test_threshold_pace_alert_pushes_m_per_s(self):
        """THRESHOLD_PACE alert (sec/km in DB) → m/s for the Intervals.icu API."""
        from tasks.actors.athlets import actor_update_zones

        drift = ThresholdDriftDTO(
            alerts=[
                DriftAlertDTO(
                    sport="Run",
                    metric="THRESHOLD_PACE",
                    measured=260,  # 4:20/km
                    config_value=295,  # 4:55/km
                    diff_pct=-11.9,
                    message="",
                ),
            ]
        )

        mock_client = MagicMock()
        with (
            patch("tasks.actors.athlets.User") as mock_user,
            patch("tasks.actors.athlets.AthleteSettings") as mock_settings,
            patch("tasks.actors.athlets.IntervalsSyncClient") as mock_isc,
            patch("tasks.actors.athlets._actor_send_zones_notification") as mock_notify,
        ):
            mock_user.detect_threshold_drift.return_value = drift
            mock_isc.for_user.return_value.__enter__ = MagicMock(return_value=mock_client)
            mock_isc.for_user.return_value.__exit__ = MagicMock(return_value=False)

            actor_update_zones(_user())

        mock_settings.upsert.assert_called_once_with(user_id=1, sport="Run", threshold_pace=260.0)
        # 1000m / 260s = 3.846 m/s, rounded to 3 decimals
        mock_client.update_sport_settings.assert_called_once_with("Run", {"threshold_pace": 3.846})
        notify_payload = mock_notify.send.call_args.kwargs["updated"]
        assert "Threshold pace Run: 4:55/km → 4:20/km" in notify_payload

    def test_ftp_alert_pushes_watts(self):
        """FTP alert (Ride) → push raw watts to Intervals + persist locally."""
        from tasks.actors.athlets import actor_update_zones

        drift = ThresholdDriftDTO(
            alerts=[
                DriftAlertDTO(
                    sport="Ride",
                    metric="FTP",
                    measured=240,
                    config_value=208,
                    diff_pct=15.4,
                    message="",
                ),
            ]
        )

        mock_client = MagicMock()
        with (
            patch("tasks.actors.athlets.User") as mock_user,
            patch("tasks.actors.athlets.AthleteSettings") as mock_settings,
            patch("tasks.actors.athlets.IntervalsSyncClient") as mock_isc,
            patch("tasks.actors.athlets._actor_send_zones_notification") as mock_notify,
        ):
            mock_user.detect_threshold_drift.return_value = drift
            mock_isc.for_user.return_value.__enter__ = MagicMock(return_value=mock_client)
            mock_isc.for_user.return_value.__exit__ = MagicMock(return_value=False)

            actor_update_zones(_user())

        mock_settings.upsert.assert_called_once_with(user_id=1, sport="Ride", ftp=240)
        mock_client.update_sport_settings.assert_called_once_with("Ride", {"ftp": 240})
        notify_payload = mock_notify.send.call_args.kwargs["updated"]
        assert "FTP Ride: 208 → 240 W" in notify_payload

    def test_unknown_metric_skipped_with_warning(self):
        """Unrecognized metric does not break the loop."""
        from tasks.actors.athlets import actor_update_zones

        drift = ThresholdDriftDTO(
            alerts=[
                DriftAlertDTO(
                    sport="Run",
                    metric="MYSTERY",
                    measured=1,
                    config_value=2,
                    diff_pct=0,
                    message="",
                ),
            ]
        )
        mock_client = MagicMock()
        with (
            patch("tasks.actors.athlets.User") as mock_user,
            patch("tasks.actors.athlets.AthleteSettings") as mock_settings,
            patch("tasks.actors.athlets.IntervalsSyncClient") as mock_isc,
            patch("tasks.actors.athlets._actor_send_zones_notification"),
        ):
            mock_user.detect_threshold_drift.return_value = drift
            mock_isc.for_user.return_value.__enter__ = MagicMock(return_value=mock_client)
            mock_isc.for_user.return_value.__exit__ = MagicMock(return_value=False)
            actor_update_zones(_user())

        mock_settings.upsert.assert_not_called()
        mock_client.update_sport_settings.assert_not_called()


# ---------------------------------------------------------------------------
# actor_sync_athlete_settings
# ---------------------------------------------------------------------------


class TestActorSyncAthleteSettings:
    def test_syncs_ride_run_swim(self):
        settings = [
            SportSettingsDTO(
                id=1, types=["Ride", "VirtualRide"], lthr=148, max_hr=179, ftp=250, load_order="HR_POWER_PACE"
            ),
            SportSettingsDTO(
                id=2,
                types=["Run", "VirtualRun"],
                lthr=162,
                max_hr=185,
                threshold_pace=3.5,
                pace_units="min/km",
            ),
            SportSettingsDTO(id=3, types=["Swim"], lthr=140, threshold_pace=1.5, pace_units="min/100m"),
        ]

        mock_client = MagicMock()
        mock_client.get_athlete.return_value = AthleteProfileDTO(sport_settings=settings)

        with (
            patch("tasks.actors.athlets.IntervalsSyncClient") as mock_isc,
            patch("tasks.actors.athlets.AthleteSettings") as mock_as,
        ):
            mock_isc.for_user.return_value.__enter__ = MagicMock(return_value=mock_client)
            mock_isc.for_user.return_value.__exit__ = MagicMock(return_value=False)

            actor_sync_athlete_settings(_user())

        assert mock_as.upsert.call_count == 3
        # Ride — assert kwargs individually so the test stays resilient to new
        # optional fields being added to upsert (e.g. zones-related kwargs).
        ride_call = [c for c in mock_as.upsert.call_args_list if c.kwargs.get("sport") == "Ride"][0]
        assert ride_call.kwargs["user_id"] == 1
        assert ride_call.kwargs["lthr"] == 148
        assert ride_call.kwargs["max_hr"] == 179
        assert ride_call.kwargs["ftp"] == 250
        assert ride_call.kwargs["load_order"] == "HR_POWER_PACE"
        assert ride_call.kwargs["threshold_pace"] is None
        assert ride_call.kwargs["pace_units"] is None
        # Run: threshold_pace converted from m/s to sec/km (1000/3.5 ≈ 285.7)
        run_call = [c for c in mock_as.upsert.call_args_list if c.kwargs.get("sport") == "Run"][0]
        assert run_call.kwargs["lthr"] == 162
        assert run_call.kwargs["threshold_pace"] == round(1000 / 3.5, 1)
        # Swim: threshold_pace converted from m/s to sec/100m (100/1.5 ≈ 66.7)
        swim_call = [c for c in mock_as.upsert.call_args_list if c.kwargs.get("sport") == "Swim"][0]
        assert swim_call.kwargs["threshold_pace"] == round(100 / 1.5, 1)

    def test_skips_non_primary_sports(self):
        settings = [
            SportSettingsDTO(id=10, types=["WeightTraining"], lthr=None),
            SportSettingsDTO(id=11, types=["Yoga"], lthr=None),
        ]

        mock_client = MagicMock()
        mock_client.get_athlete.return_value = AthleteProfileDTO(sport_settings=settings)

        with (
            patch("tasks.actors.athlets.IntervalsSyncClient") as mock_isc,
            patch("tasks.actors.athlets.AthleteSettings") as mock_as,
        ):
            mock_isc.for_user.return_value.__enter__ = MagicMock(return_value=mock_client)
            mock_isc.for_user.return_value.__exit__ = MagicMock(return_value=False)

            actor_sync_athlete_settings(_user())

        mock_as.upsert.assert_not_called()

    def test_zero_pace_not_converted(self):
        """threshold_pace=0 should pass through without division (no div-by-zero)."""
        settings = [
            SportSettingsDTO(id=20, types=["Run"], lthr=160, threshold_pace=0),
        ]

        mock_client = MagicMock()
        mock_client.get_athlete.return_value = AthleteProfileDTO(sport_settings=settings)

        with (
            patch("tasks.actors.athlets.IntervalsSyncClient") as mock_isc,
            patch("tasks.actors.athlets.AthleteSettings") as mock_as,
        ):
            mock_isc.for_user.return_value.__enter__ = MagicMock(return_value=mock_client)
            mock_isc.for_user.return_value.__exit__ = MagicMock(return_value=False)

            actor_sync_athlete_settings(_user())

        run_call = mock_as.upsert.call_args_list[0]
        assert run_call.kwargs["threshold_pace"] == 0

    @pytest.mark.parametrize(
        "from_profile, stored",
        [("Asia/Tokyo", "Asia/Tokyo"), (None, None), ("", None), ("GMT+3", None), ("Europe", None)],
    )
    def test_time_zone_of_the_profile(self, from_profile, stored):
        _set_user_1(athlete_id="i123", timezone="America/New_York")
        profile = AthleteProfileDTO.model_validate({"timezone": from_profile, "sportSettings": []})

        with patch("tasks.actors.athlets.IntervalsSyncClient") as mock_isc:
            mock_isc.for_user.return_value.__enter__.return_value.get_athlete.return_value = profile
            actor_sync_athlete_settings(_user())

        assert User.get_timezone(1) == stored

    def test_webhook_settings_keep_the_time_zone(self):
        _set_user_1(athlete_id="i123", timezone="America/New_York")

        with patch("tasks.actors.athlets.IntervalsSyncClient") as mock_isc:
            actor_sync_athlete_settings(_user(), sport_settings=[SportSettingsDTO(id=1, types=["Ride"], ftp=250)])

        mock_isc.for_user.assert_not_called()
        assert User.get_timezone(1) == "America/New_York"


# ---------------------------------------------------------------------------
# actor_sync_athlete_goals
# ---------------------------------------------------------------------------


class TestActorSyncAthleteGoals:
    def test_syncs_new_goal_and_notifies(self):
        from tasks.actors.athlets import actor_sync_athlete_goals

        event = ScheduledWorkoutDTO(
            id=999,
            name="Ironman 70.3",
            category="RACE_A",
            start_date_local=date(2026, 9, 15),
        )

        mock_client = MagicMock()
        mock_client.get_events.return_value = [event]

        with (
            patch("tasks.actors.athlets.IntervalsSyncClient") as mock_isc,
            patch("tasks.actors.athlets.AthleteGoal") as mock_goal,
            patch("tasks.actors.athlets._actor_send_goal_notification") as mock_notify,
        ):
            mock_isc.for_user.return_value.__enter__ = MagicMock(return_value=mock_client)
            mock_isc.for_user.return_value.__exit__ = MagicMock(return_value=False)
            mock_goal.get_all.return_value = []  # no existing goals

            actor_sync_athlete_goals(_user())

        # One request: a race cannot move between two answers (#544).
        mock_client.get_events.assert_called_once_with(oldest=ANY, newest=ANY, category="RACE_A,RACE_B,RACE_C")
        mock_goal.upsert_from_intervals.assert_called_once_with(
            user_id=1,
            category="RACE_A",
            event_name="Ironman 70.3",
            event_date=date(2026, 9, 15),
            intervals_event_id=999,
            sport_type="fitness",  # ScheduledWorkoutDTO.type defaults to None → "fitness"
            synced_at=ANY,
        )
        mock_notify.send.assert_called_once()

    def test_existing_goal_no_notification(self):
        from tasks.actors.athlets import actor_sync_athlete_goals

        event = ScheduledWorkoutDTO(
            id=999,
            name="Ironman 70.3",
            category="RACE_A",
            start_date_local=date(2026, 9, 15),
        )
        existing_goal = MagicMock()
        existing_goal.intervals_event_id = 999

        mock_client = MagicMock()
        mock_client.get_events.return_value = [event]

        with (
            patch("tasks.actors.athlets.IntervalsSyncClient") as mock_isc,
            patch("tasks.actors.athlets.AthleteGoal") as mock_goal,
            patch("tasks.actors.athlets._actor_send_goal_notification") as mock_notify,
        ):
            mock_isc.for_user.return_value.__enter__ = MagicMock(return_value=mock_client)
            mock_isc.for_user.return_value.__exit__ = MagicMock(return_value=False)
            mock_goal.get_all.return_value = [existing_goal]

            actor_sync_athlete_goals(_user())

        mock_goal.upsert_from_intervals.assert_called_once()
        mock_notify.send.assert_not_called()

    def test_syncs_multiple_events_per_category(self):
        """Two RACE_A events (e.g. IM 70.3 + Oceanlava) → both upserted, both notified."""
        from tasks.actors.athlets import actor_sync_athlete_goals

        ev1 = ScheduledWorkoutDTO(id=101, name="Ironman 70.3", category="RACE_A", start_date_local=date(2026, 9, 15))
        ev2 = ScheduledWorkoutDTO(id=102, name="Oceanlava", category="RACE_A", start_date_local=date(2026, 10, 10))

        mock_client = MagicMock()
        mock_client.get_events.return_value = [ev1, ev2]

        with (
            patch("tasks.actors.athlets.IntervalsSyncClient") as mock_isc,
            patch("tasks.actors.athlets.AthleteGoal") as mock_goal,
            patch("tasks.actors.athlets._actor_send_goal_notification") as mock_notify,
        ):
            mock_isc.for_user.return_value.__enter__ = MagicMock(return_value=mock_client)
            mock_isc.for_user.return_value.__exit__ = MagicMock(return_value=False)
            mock_goal.get_all.return_value = []

            actor_sync_athlete_goals(_user())

        assert mock_goal.upsert_from_intervals.call_count == 2
        event_ids = {c.kwargs["intervals_event_id"] for c in mock_goal.upsert_from_intervals.call_args_list}
        assert event_ids == {101, 102}
        assert mock_notify.send.call_count == 2

    def test_no_events_found(self):
        from tasks.actors.athlets import actor_sync_athlete_goals

        mock_client = MagicMock()
        mock_client.get_events.return_value = []

        with (
            patch("tasks.actors.athlets.IntervalsSyncClient") as mock_isc,
            patch("tasks.actors.athlets.AthleteGoal") as mock_goal,
            patch("tasks.actors.athlets._actor_send_goal_notification") as mock_notify,
        ):
            mock_isc.for_user.return_value.__enter__ = MagicMock(return_value=mock_client)
            mock_isc.for_user.return_value.__exit__ = MagicMock(return_value=False)
            mock_goal.get_all.return_value = []

            actor_sync_athlete_goals(_user())

        mock_goal.upsert_from_intervals.assert_not_called()
        mock_goal.deactivate_missing.assert_called_once()
        assert mock_goal.deactivate_missing.call_args.args == (1, set())
        mock_notify.send.assert_not_called()


def _race(id: int, category: str = "RACE_A", name: str = "Race") -> ScheduledWorkoutDTO:
    return ScheduledWorkoutDTO(id=id, name=name, category=category, start_date_local=local_today() + timedelta(days=90))


class TestActorSyncAthleteGoalsDeactivation:
    """Goals that Intervals.icu no longer returns (#544). The rows are real, only
    the client and the notification are mocked."""

    @pytest.fixture
    def sync(self):
        """Run the actor with the given races as the answer. ``during`` happens
        while the request runs: an exception is raised, a callable is called."""

        def _run(*races, during=None):
            def get_events(**kwargs):
                if isinstance(during, Exception):
                    raise during
                if during:
                    during()
                return list(races)

            with (
                patch("tasks.actors.athlets.IntervalsSyncClient") as mock_isc,
                patch("tasks.actors.athlets._actor_send_goal_notification") as mock_notify,
            ):
                mock_isc.for_user.return_value.__enter__.return_value.get_events.side_effect = get_events
                mock_isc.for_user.return_value.__exit__.return_value = False
                try:
                    actor_sync_athlete_goals(_user())
                finally:
                    self.notified = mock_notify.send.call_count

        return _run

    @staticmethod
    def _goals() -> dict[int, tuple[str, str, bool]]:
        return {g.intervals_event_id: (g.category, g.event_name, g.is_active) for g in AthleteGoal.get_all(1)}

    def test_deleted_race_is_deactivated(self, sync):
        sync(_race(1), _race(2))
        sync(_race(2))

        assert self._goals() == {1: ("RACE_A", "Race", False), 2: ("RACE_A", "Race", True)}
        assert self.notified == 0

    def test_changed_category_stays_active(self, sync):
        sync(_race(1, "RACE_A"))
        sync(_race(1, "RACE_B"))

        assert self._goals() == {1: ("RACE_B", "Race", True)}

    def test_race_created_during_sync_stays_active(self, sync):
        """`suggest_race` writes its goal while the request of the sync runs."""

        def suggest_race():
            AthleteGoal.upsert_from_intervals(
                user_id=1,
                category="RACE_A",
                event_name="Suggested",
                event_date=local_today() + timedelta(days=30),
                intervals_event_id=5,
                sport_type="run",
            )

        sync(during=suggest_race)

        assert self._goals() == {5: ("RACE_A", "Suggested", True)}

    def test_slow_sync_does_not_bring_back_deleted_race(self, sync):
        """A newer sync runs in full while the older one waits for its answer."""
        sync(_race(1))

        sync(_race(1), during=sync)

        assert self._goals() == {1: ("RACE_A", "Race", False)}

    def test_slow_sync_does_not_reactivate_inactive_goal(self, sync):
        """The race was a note, then a race (the older sync saw it), then a note
        again: the newer sync does not find it and finishes first."""
        sync(_race(1))
        sync()

        sync(_race(1), during=sync)

        assert self._goals() == {1: ("RACE_A", "Race", False)}

    def test_newer_sync_wins_over_late_write_of_older_sync(self, sync):
        """The older sync writes the race after the newer one started: the newer
        answer without the race still deactivates it."""

        def older_sync_writes():
            AthleteGoal.upsert_from_intervals(
                user_id=1,
                category="RACE_A",
                event_name="Race",
                event_date=local_today() + timedelta(days=90),
                intervals_event_id=1,
                sport_type="run",
                synced_at=datetime.now(timezone.utc) - timedelta(minutes=1),
            )

        sync(during=older_sync_writes)

        assert self._goals() == {1: ("RACE_A", "Race", False)}

    def test_access_error_changes_nothing(self, sync):
        sync(_race(1), _race(2, "RACE_C"))
        sync(during=IntervalsAccessError("no scope"))

        assert self._goals() == {1: ("RACE_A", "Race", True), 2: ("RACE_C", "Race", True)}
        assert self.notified == 0

    def test_rate_limit_changes_nothing_and_is_raised(self, sync):
        """`QuotaAwareRetries` needs the exception to defer the message."""
        sync(_race(1), _race(2, "RACE_C"))
        with pytest.raises(IntervalsRateLimitError):
            sync(during=IntervalsRateLimitError(900, method="GET", path="/events"))

        assert self._goals() == {1: ("RACE_A", "Race", True), 2: ("RACE_C", "Race", True)}
        assert self.notified == 0


# ---------------------------------------------------------------------------
# _actor_send_zones_notification
# ---------------------------------------------------------------------------


class TestSendZonesNotification:
    def test_sends_updated_message(self):
        from tasks.actors.athlets import _actor_send_zones_notification

        with patch("tasks.actors.athlets.TelegramTool") as mock_tg_cls:
            mock_tg = MagicMock()
            mock_tg_cls.return_value = mock_tg

            _actor_send_zones_notification(_user(), ["LTHR Ride: 148 → 155 bpm"])

        mock_tg.send_message.assert_called_once()
        msg = mock_tg.send_message.call_args.kwargs["text"]
        assert "Зоны обновлены" in msg
        assert "LTHR Ride: 148 → 155 bpm" in msg

    def test_sends_no_drift_message(self):
        from tasks.actors.athlets import _actor_send_zones_notification

        with patch("tasks.actors.athlets.TelegramTool") as mock_tg_cls:
            mock_tg = MagicMock()
            mock_tg_cls.return_value = mock_tg

            _actor_send_zones_notification(_user(), [])

        msg = mock_tg.send_message.call_args.kwargs["text"]
        assert "зоны актуальны" in msg

"""Tests for ActivityDetail.save — upsert + EF by sport."""

from datetime import date

import pytest

from data.db import Activity, ActivityDetail, ActivityWeather
from data.db.common import get_sync_session
from data.intervals.dto import ActivityDTO


def _seed_activity(activity_id: str = "i900", activity_type: str = "Run") -> None:
    Activity.save_bulk(
        1,
        activities=[
            ActivityDTO(
                id=activity_id,
                start_date_local=date(2026, 4, 1),
                type=activity_type,
                moving_time=3600,
                average_hr=150.0,
            )
        ],
    )


class TestRideEfficiencyFactor:
    """W/bpm from Intervals.icu or nothing: speed / HR is another unit (#534)."""

    def test_intervals_value_is_kept(self):
        _seed_activity("i907", "Ride")
        result = ActivityDetail.save(
            "i907",
            {"pace": 8.0, "average_heartrate": 150, "icu_efficiency_factor": 1.42},
            activity_type="Ride",
        )
        assert result.row.efficiency_factor == 1.42

    def test_without_power_there_is_no_ef(self):
        _seed_activity("i908", "Ride")
        result = ActivityDetail.save("i908", {"pace": 8.3, "average_heartrate": 140}, activity_type="Ride")
        assert result.row.efficiency_factor is None

    def test_resave_clears_an_old_speed_value(self):
        _seed_activity("i909", "Ride")
        with get_sync_session() as s:
            s.add(ActivityDetail(activity_id="i909", pace=8.3, efficiency_factor=3.557143))
            s.commit()
        data = {"pace": 8.3, "average_heartrate": 140, "icu_efficiency_factor": None}
        result = ActivityDetail.save("i909", data, activity_type="Ride")
        assert result.is_changed
        assert result.row.efficiency_factor is None


@pytest.mark.parametrize(("activity_type", "ef"), [("Ride", 1.42), ("Run", 1.2)])
def test_response_without_hr_and_power_keeps_the_stored_ef(activity_type, ef):
    """Intervals.icu can answer with a stub that has a duration but no metrics."""
    _seed_activity("i917", activity_type)
    data = {"pace": 3.0, "average_heartrate": 150, "icu_efficiency_factor": 1.42}
    ActivityDetail.save("i917", data, activity_type=activity_type)
    result = ActivityDetail.save("i917", {"moving_time": 3600}, activity_type=activity_type)
    assert result.row.efficiency_factor == ef


@pytest.mark.parametrize("activity_type", ["Swim", "Other", None])
def test_other_sports_have_no_ef(activity_type):
    _seed_activity("i914", activity_type or "Other")
    result = ActivityDetail.save(
        "i914",
        {"pace": 1.0, "average_heartrate": 130, "icu_efficiency_factor": 1.2},
        activity_type=activity_type,
    )
    assert result.row.efficiency_factor is None


class TestRunEfficiencyFactor:
    def test_computes_ef_from_numeric_speed_and_hr(self):
        _seed_activity("i901")
        result = ActivityDetail.save(
            "i901",
            {"pace": 3.0, "average_heartrate": 150},
            activity_type="Run",
        )
        assert result.row.efficiency_factor == round((3.0 * 60) / 150, 6)

    def test_prefers_gap_over_pace(self):
        _seed_activity("i902")
        result = ActivityDetail.save(
            "i902",
            {"pace": 2.5, "gap": 3.5, "average_heartrate": 140},
            activity_type="Run",
        )
        assert result.row.efficiency_factor == round((3.5 * 60) / 140, 6)

    def test_string_pace_does_not_raise(self):
        """Regression for issue #275: Intervals.icu sometimes returns pace as a string."""
        _seed_activity("i903")
        result = ActivityDetail.save(
            "i903",
            {"pace": "5:30", "average_heartrate": 145},
            activity_type="Run",
        )
        # Coerced to None on assignment — pins the fix at the API boundary, not the EF check.
        assert result.row.pace is None
        assert result.row.efficiency_factor is None

    def test_string_gap_falls_back_to_pace(self):
        _seed_activity("i904")
        result = ActivityDetail.save(
            "i904",
            {"gap": "5:30", "pace": 3.0, "average_heartrate": 150},
            activity_type="Run",
        )
        assert result.row.efficiency_factor == round((3.0 * 60) / 150, 6)

    def test_string_avg_hr_does_not_raise(self):
        _seed_activity("i905")
        result = ActivityDetail.save(
            "i905",
            {"pace": 3.0, "average_heartrate": "n/a"},
            activity_type="Run",
        )
        assert result.row.efficiency_factor is None

    def test_zero_speed_skips_ef(self):
        _seed_activity("i906")
        result = ActivityDetail.save(
            "i906",
            {"pace": 0, "gap": 0, "average_heartrate": 150},
            activity_type="Run",
        )
        assert result.row.efficiency_factor is None

    def test_intervals_value_from_running_power_is_not_used(self):
        """Intervals.icu gives NP / HR for a run with power: W/bpm, not m/min per beat."""
        _seed_activity("i915")
        result = ActivityDetail.save(
            "i915",
            {"pace": 2.5, "gap": 3.0, "average_heartrate": 150, "icu_efficiency_factor": 2.03},
            activity_type="Run",
        )
        assert result.row.efficiency_factor == 1.2

    def test_resave_with_the_same_data_is_not_a_change(self):
        """The actor stops here, so a repeated webhook does not restart the pipeline."""
        _seed_activity("i916")
        data = {"pace": 3.0, "average_heartrate": 150, "icu_efficiency_factor": 2.03}
        ActivityDetail.save("i916", data, activity_type="Run")
        assert not ActivityDetail.save("i916", data, activity_type="Run").is_changed


class TestPowerZoneTimes:
    """Only the zones are stored: Intervals.icu adds the sweet spot as the item "SS" (#556)."""

    @pytest.mark.parametrize("secs", [[1619, 556, 1027, 92, 4, 1, 8], [600, 900, 300, 60, 10]])
    def test_sweet_spot_is_not_stored(self, secs):
        _seed_activity("i918", "Ride")
        items = [{"id": f"Z{n}", "secs": s} for n, s in enumerate(secs, start=1)]
        data = {"icu_zone_times": [*items, {"id": "SS", "secs": 211}]}
        assert ActivityDetail.save("i918", data, activity_type="Ride").row.power_zone_times == secs
        assert not ActivityDetail.save("i918", data, activity_type="Ride").is_changed

    def test_filter_uses_the_id_and_not_the_position(self):
        _seed_activity("i919", "Ride")
        items = [{"id": "SS", "secs": 211}, {"id": "Z1", "secs": 100}, {"id": "Z2", "secs": 50}]
        result = ActivityDetail.save("i919", {"icu_zone_times": items}, activity_type="Ride")
        assert result.row.power_zone_times == [100, 50]


class TestActivityDetailPatch:
    """``patch`` adds webhook-only fields (rolling FTP, CTL/ATL snapshots, carbs)
    onto an existing row WITHOUT disturbing the EF/zone fields written by save().

    Sentinel ``_UNSET`` semantics: omitted kwarg → field stays as-is; explicit
    None → clears; value → sets. Pinning these is critical because
    ACTIVITY_ACHIEVEMENTS arrives ~60s after ACTIVITY_UPLOADED — a careless
    patch implementation could clobber the trimp/zone data the upload path
    just wrote.
    """

    def test_creates_row_if_missing(self):
        """ACTIVITY_ACHIEVEMENTS can race ahead of the details-fetch actor on
        first sync. patch() must succeed by creating a stub row."""
        _seed_activity("i910")
        # No prior ActivityDetail row exists for i910.
        ActivityDetail.patch("i910", rolling_ftp=215, ctl_snapshot=22.0)
        row = ActivityDetail.get_for_activity("i910") if hasattr(ActivityDetail, "get_for_activity") else None
        if row is None:
            with get_sync_session() as s:
                row = s.get(ActivityDetail, "i910")
        assert row is not None
        assert row.rolling_ftp == 215
        assert row.ctl_snapshot == 22.0
        assert row.trimp is None  # untouched

    def test_omitted_field_stays_unchanged(self):
        _seed_activity("i911", "Ride")
        ActivityDetail.save("i911", {"trimp": 80.0, "icu_efficiency_factor": 1.5}, activity_type="Ride")
        # Patch only rolling_ftp; trimp and EF must stay where save() left them.
        ActivityDetail.patch("i911", rolling_ftp=240)
        with get_sync_session() as s:
            row = s.get(ActivityDetail, "i911")
        assert row.rolling_ftp == 240
        assert row.trimp == 80.0  # _UNSET → no-op, prior value preserved
        assert row.efficiency_factor == 1.5

    def test_explicit_none_clears_field(self):
        _seed_activity("i912")
        ActivityDetail.patch("i912", rolling_ftp=200)
        # Explicit None is distinct from the _UNSET sentinel — it must clear.
        ActivityDetail.patch("i912", rolling_ftp=None)
        with get_sync_session() as s:
            row = s.get(ActivityDetail, "i912")
        assert row.rolling_ftp is None

    def test_idempotent_on_repeat(self):
        _seed_activity("i913")
        ActivityDetail.patch("i913", rolling_ftp=210, atl_snapshot=38.0)
        ActivityDetail.patch("i913", rolling_ftp=210, atl_snapshot=38.0)
        with get_sync_session() as s:
            row = s.get(ActivityDetail, "i913")
        assert row.rolling_ftp == 210
        assert row.atl_snapshot == 38.0


class TestActivityWeatherUpsert:
    """``upsert_from_dto`` persists outdoor weather block from the webhook.
    Indoor activities (``has_weather=False``) must be filtered by the caller
    — this test asserts only that the upsert itself round-trips correctly.
    """

    def test_round_trip(self):
        _seed_activity("i920")
        dto = ActivityDTO(
            id="i920",
            start_date_local=date(2026, 5, 1),
            type="Run",
            has_weather=True,
            average_weather_temp=18.2,
            min_weather_temp=14.0,
            max_weather_temp=22.5,
            average_wind_speed=3.5,
            prevailing_wind_deg=180,
            average_clouds=20.0,
        )
        ActivityWeather.upsert_from_dto(dto)
        with get_sync_session() as s:
            row = s.get(ActivityWeather, "i920")
        assert row is not None
        assert row.avg_temp_c == 18.2
        assert row.min_temp_c == 14.0
        assert row.avg_wind_speed_mps == 3.5
        assert row.prevailing_wind_deg == 180

    def test_overwrites_on_conflict(self):
        """Same activity_id, second upsert with different temps → row updated,
        not duplicated. Webhook redelivery (Intervals retries) must be safe."""
        _seed_activity("i921")
        ActivityWeather.upsert_from_dto(
            ActivityDTO(
                id="i921", start_date_local=date(2026, 5, 1), type="Run", has_weather=True, average_weather_temp=10.0
            )
        )
        ActivityWeather.upsert_from_dto(
            ActivityDTO(
                id="i921", start_date_local=date(2026, 5, 1), type="Run", has_weather=True, average_weather_temp=25.0
            )
        )
        with get_sync_session() as s:
            row = s.get(ActivityWeather, "i921")
        assert row.avg_temp_c == 25.0  # second write wins

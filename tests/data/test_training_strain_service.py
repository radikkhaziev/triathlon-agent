"""Tests for data/training_strain_service.py — fetch on a real DB, then the pure payload builders."""

from dataclasses import replace
from datetime import date, timedelta
from unittest.mock import AsyncMock, patch

import pytest

from data.db import Activity, ScheduledWorkout, User, Wellness, get_session
from data.training_strain import (
    ACUTE_WINDOW_DAYS,
    STRAIN_HISTORY_DAYS,
    TrainingStrainPoint,
    classify_strain,
    compute_training_strain,
    strain_series,
)
from data.training_strain_service import TrainingStrainSnapshot, load_training_strain, to_card_payload, to_compact_block

TODAY = date(2026, 12, 18)


def _activity(activity_id: str, days_ago: int, tss: float | None, user_id: int = 1) -> Activity:
    return Activity(
        id=activity_id,
        user_id=user_id,
        start_date_local=(TODAY - timedelta(days=days_ago)).isoformat(),
        type="Run",
        moving_time=3600,
        icu_training_load=tss,
    )


def _planned(workout_id: int, days_ahead: int, tss: float | None, user_id: int = 1) -> ScheduledWorkout:
    return ScheduledWorkout(
        id=workout_id,
        user_id=user_id,
        start_date_local=(TODAY + timedelta(days=days_ahead)).isoformat(),
        category="WORKOUT",
        type="Run",
        icu_training_load=tss,
    )


def _wellness(days_ago: int, ctl: float, atl: float, user_id: int = 1) -> Wellness:
    return Wellness(user_id=user_id, date=(TODAY - timedelta(days=days_ago)).isoformat(), ctl=ctl, atl=atl)


async def _seed(*rows) -> None:
    async with get_session() as session:
        session.add_all(rows)
        await session.commit()


def _snapshot(
    daily: dict[int, float],
    *,
    ctl: float | None = 50.0,
    atl: float | None = 60.0,
    trend_days: int = 8,
) -> TrainingStrainSnapshot:
    """Snapshot without a DB; `daily` maps days ago to TSS."""
    daily_tss = {TODAY - timedelta(days=ago): tss for ago, tss in daily.items()}
    result = compute_training_strain(
        ref_date=TODAY,
        daily_tss_by_date=daily_tss,
        atl=atl,
        ctl=ctl,
        trend_start=TODAY - timedelta(days=trend_days - 1),
        history_start=TODAY - timedelta(days=STRAIN_HISTORY_DAYS - 1),
    )
    return TrainingStrainSnapshot(today=TODAY, result=result, daily_tss=daily_tss, ctl=ctl, atl=atl)


class TestLoads:
    async def test_today_plan_is_not_in_the_acwr(self):
        """Yesterday's row + today's activity; today's row holds the plan and is ignored."""
        await _seed(_wellness(1, 46.0, 57.7), _wellness(0, 99.0, 198.0), _activity("a", 0, 68.0))
        snapshot = await load_training_strain(1, today=TODAY, trend_days=8)
        assert (snapshot.ctl, snapshot.atl) == (46.5, 59.1)
        assert snapshot.result.acwr == 1.27

    async def test_falls_back_to_the_latest_row_without_yesterday(self):
        await _seed(_wellness(5, 10.0, 10.0), _wellness(3, 40.0, 50.0), _wellness(-1, 90.0, 90.0))
        snapshot = await load_training_strain(1, today=TODAY, trend_days=8)
        assert (snapshot.ctl, snapshot.atl) == (40.0, 50.0)

    async def test_no_wellness_at_all(self):
        await _seed(_activity("a", 0, 68.0))
        snapshot = await load_training_strain(1, today=TODAY, trend_days=8)
        assert (snapshot.ctl, snapshot.atl, snapshot.result.acwr) == (None, None, None)

    @pytest.mark.parametrize("loads, expected", [((50.0, 60.0), 1.2), ((None, None), None)])
    async def test_passed_loads_are_used_as_is(self, loads, expected):
        """Even empty loads are the caller's answer, not a request to look them up."""
        await _seed(_wellness(1, 46.0, 57.7))
        with patch("data.training_strain_service.recompute_today_loads", AsyncMock()) as recompute:
            snapshot = await load_training_strain(1, today=TODAY, trend_days=8, loads=loads)
        recompute.assert_not_awaited()
        assert (snapshot.ctl, snapshot.atl) == loads
        assert snapshot.result.acwr == expected


class TestDailyTss:
    async def test_window_start_and_end(self):
        oldest = STRAIN_HISTORY_DAYS - 1 + ACUTE_WINDOW_DAYS
        await _seed(
            _activity("oldest", oldest, 10.0),
            _activity("too-old", oldest + 1, 20.0),
            _activity("today", 0, 30.0),
            _activity("tomorrow", -1, 40.0),
        )
        snapshot = await load_training_strain(1, today=TODAY, trend_days=8, loads=(50.0, 60.0))
        assert snapshot.daily_tss == {TODAY - timedelta(days=oldest): 10.0, TODAY: 30.0}

    async def test_sums_one_day_and_skips_missing_load(self):
        await _seed(_activity("a", 2, 30.0), _activity("b", 2, 12.5), _activity("c", 1, None))
        snapshot = await load_training_strain(1, today=TODAY, trend_days=8, loads=(50.0, 60.0))
        assert snapshot.daily_tss == {TODAY - timedelta(days=2): 42.5}

    async def test_other_user_data_does_not_leak(self):
        await _seed(User(id=2, chat_id="other_user", role="athlete"))
        await _seed(_wellness(1, 46.0, 57.7), _activity("mine", 1, 50.0))
        before = await load_training_strain(1, today=TODAY, trend_days=8)
        await _seed(
            _wellness(1, 90.0, 10.0, user_id=2),
            _wellness(0, 90.0, 10.0, user_id=2),
            _activity("foreign-today", 0, 200.0, user_id=2),
            _activity("foreign-old", 30, 200.0, user_id=2),
        )
        assert await load_training_strain(1, today=TODAY, trend_days=8) == before


class TestForecast:
    async def _load(self, **kwargs) -> TrainingStrainSnapshot:
        return await load_training_strain(1, today=TODAY, trend_days=8, loads=(50.0, 60.0), **kwargs)

    async def test_empty_without_a_plan(self):
        await _seed(_activity("a", 1, 50.0))
        assert (await self._load(with_forecast=True)).forecast == ()

    async def test_runs_from_tomorrow_to_the_last_planned_day(self):
        await _seed(
            _activity("a", 3, 80.0),
            _activity("b", 0, 40.0),
            _planned(1, 2, 60.0),
            _planned(2, 2, 15.0),
            _planned(3, 9, 90.0),
        )
        snapshot = await self._load(with_forecast=True)
        daily = {
            TODAY - timedelta(days=3): 80.0,
            TODAY: 40.0,
            TODAY + timedelta(days=2): 75.0,
            TODAY + timedelta(days=9): 90.0,
        }
        expected = strain_series(daily, start=TODAY + timedelta(days=1), end=TODAY + timedelta(days=9))
        assert [(p.dt, p.strain, p.monotony, p.weekly_load) for p in snapshot.forecast] == expected
        assert len(snapshot.forecast) == 9

    async def test_plan_changes_only_the_forecast(self):
        """The trend, the bands and the daily bars stay as without the flag."""
        await _seed(_activity("a", 1, 50.0), _planned(1, 1, 300.0))
        plain, with_forecast = await self._load(), await self._load(with_forecast=True)
        assert plain.forecast == ()
        assert with_forecast.result == plain.result
        assert with_forecast.daily_tss == plain.daily_tss
        assert to_compact_block(with_forecast) == to_compact_block(plain)

    async def test_ignored_plan_rows(self):
        """Today's plan, a workout without a TSS and another user's plan."""
        await _seed(User(id=2, chat_id="other_user", role="athlete"))
        await _seed(_activity("a", 1, 50.0), _planned(1, 3, 60.0))
        before = await self._load(with_forecast=True)
        await _seed(_planned(2, 0, 100.0), _planned(3, 5, None), _planned(4, 7, 100.0, user_id=2))
        assert await self._load(with_forecast=True) == before
        assert before.forecast[-1].dt == TODAY + timedelta(days=3)


class TestCardPayload:
    def test_shape(self):
        payload = to_card_payload(_snapshot({0: 70.04, 2: 30.0, 8: 40.0}, trend_days=30))
        assert set(payload) == {"current", "daily_load_7d", "trend", "forecast"}
        assert payload["forecast"] == []
        assert set(payload["current"]) == {
            "strain",
            "monotony",
            "weekly_load",
            "weekly_load_delta",
            "acwr",
            "acwr_status",
            "zone",
            "bands",
            "insufficient_data",
        }
        assert payload["current"]["weekly_load_delta"] == 60.0
        assert [d["tss"] for d in payload["daily_load_7d"]] == [0.0, 0.0, 0.0, 0.0, 30.0, 0.0, 70.0]
        assert payload["daily_load_7d"][-1]["date"] == TODAY.isoformat()
        assert len(payload["trend"]) == 30
        assert set(payload["trend"][0]) == {"date", "strain", "monotony", "weekly_load", "zone"}

    def test_acwr_status_uses_the_unrounded_ratio(self):
        current = to_card_payload(_snapshot({0: 70.0}, ctl=100.0, atl=130.4))["current"]
        assert (current["acwr"], current["acwr_status"]) == (1.3, "caution")

    def test_trend_zone_uses_the_unrounded_monotony(self):
        """Monotony is 1.997: shown as 2.00, but below the overload threshold."""
        payload = to_card_payload(_snapshot({6: 30.0, 5: 70.0, 4: 80.0, 3: 80.0, 2: 60.0, 1: 60.0}))
        last = payload["trend"][-1]
        assert (last["monotony"], last["zone"]) == (2.0, "building")
        assert last["zone"] == payload["current"]["zone"]

    def test_forecast_point_has_the_trend_shape_and_the_bands_of_the_past(self):
        snapshot = _snapshot({ago: 30.0 + (ago * 37) % 90 for ago in range(0, 120) if ago % 6})
        bands = snapshot.result.bands
        assert bands.source == "percentile"
        points = tuple(
            TrainingStrainPoint(dt=TODAY + timedelta(days=i), strain=strain, monotony=1.0, weekly_load=strain)
            for i, strain in enumerate([bands.calm_max - 1, bands.calm_max, bands.hard_min], start=1)
        )
        payload = to_card_payload(replace(snapshot, forecast=points))
        assert [p["zone"] for p in payload["forecast"]] == ["calm", "building", "overload"]
        assert payload["forecast"][0]["date"] == (TODAY + timedelta(days=1)).isoformat()
        assert set(payload["forecast"][0]) == set(payload["trend"][0])
        assert payload["trend"][-1]["date"] == TODAY.isoformat()


class TestCompactBlock:
    def test_known_week(self):
        """Today is still empty: it looks like a rest day, `through_yesterday` does not."""
        # Oldest to newest: 90 40 90 40 90 40 90 up to yesterday; in the week before also 100 TSS on one day.
        daily = {7: 90.0, 6: 40.0, 5: 90.0, 4: 40.0, 3: 90.0, 2: 40.0, 1: 90.0, 10: 100.0}
        assert to_compact_block(_snapshot(daily)) == {
            "strain": 669.6,
            "monotony": 1.72,
            "weekly_load": 390.0,
            "weekly_load_delta": 200.0,
            "zone": "building",
            "zone_source": "monotony_fallback",
            "acwr": 1.2,
            "daily_load_7d": [40.0, 90.0, 40.0, 90.0, 40.0, 90.0, 0.0],
            "previous_week": {"strain": 119.9, "monotony": 0.63, "weekly_load": 190.0},
            "through_yesterday": {"monotony": 2.5, "weekly_load": 480.0, "zone": "overload"},
        }

    def test_yesterday_zone_uses_unrounded_bands(self):
        snapshot = _snapshot({ago: 30.0 + (ago * 37) % 90 for ago in range(0, 120) if ago % 6})
        block = to_compact_block(snapshot)
        assert block["zone_source"] == "percentile"
        point = snapshot.result.trend[-2]
        assert block["through_yesterday"]["zone"] == classify_strain(
            point.strain, point.monotony, snapshot.result.bands
        )

    def test_same_values_for_a_longer_trend(self):
        daily = {1: 60, 2: 50, 5: 90, 9: 40, 12: 80}
        assert to_compact_block(_snapshot(daily, trend_days=90)) == to_compact_block(_snapshot(daily))

    def test_none_without_load_in_the_last_week(self):
        assert to_compact_block(_snapshot({7: 80.0})) is None

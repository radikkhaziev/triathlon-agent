"""Tests for the pure calculations of data/widget_service.py (no DB access).

The reference numbers come from the agreed contract: real data of 2026-12-18.
"""

import json
from datetime import date, datetime
from unittest.mock import patch

import pytest

from data import widget_service
from data.widget_service import add_today_load, forecast_loads, pick_sunday, plan_target, read_plan, tss_per_day

pytestmark = pytest.mark.real_db  # no DB access — opt out of per-test truncate

FRIDAY = date(2026, 12, 18)
SUNDAY = date(2026, 12, 20)


class TestPickSunday:
    @pytest.mark.parametrize(
        ("now", "sunday", "days"),
        [
            (datetime(2026, 12, 14, 0, 0), SUNDAY, 6),  # Monday
            (datetime(2026, 12, 18, 13, 12), SUNDAY, 2),
            (datetime(2026, 12, 19, 23, 59), SUNDAY, 1),  # the cutoff is for Sunday only
            (datetime(2026, 12, 20, 18, 59), SUNDAY, 0),
            (datetime(2026, 12, 20, 19, 0), date(2026, 12, 27), 7),
        ],
    )
    def test_sunday_and_days(self, now, sunday, days):
        assert pick_sunday(now) == (sunday, days)


class TestTssPerDay:
    @pytest.mark.parametrize(
        ("target", "ctl", "days", "expected"),
        [
            (47.1, 46.5, 2, 59),
            (47.1, 46.0, 3, 62),
            (47.1, 60.0, 2, -217),  # far ahead of plan, not clamped to zero
            (47.1, 46.5, 0, 26),  # Sunday: the rest for today
            (47.1, 47.1, 0, 0),
            (47.1, 48.0, 0, -38),
        ],
    )
    def test_values(self, target, ctl, days, expected):
        assert tss_per_day(target, ctl, days) == expected

    def test_never_negative_zero(self):
        result = tss_per_day(47.1, 47.105, 0)  # raw value is about -0.2
        assert isinstance(result, int)
        assert json.dumps(result) == "0"

    def test_daily_tss_reaches_the_target(self):
        """The result, done every day, must bring CTL to the target."""
        tss = tss_per_day(50.0, 46.5, 5)
        planned = {date(2026, 12, d): float(tss) for d in range(16, 21)}
        ctl, _ = forecast_loads(46.5, 59.1, planned, date(2026, 12, 15), SUNDAY)
        assert ctl == pytest.approx(50.0, abs=0.1)


class TestForecast:
    def test_contract_overall(self):
        planned = {date(2026, 12, 19): 175.0, SUNDAY: 142.0}
        ctl, atl = forecast_loads(46.5, 59.1, planned, FRIDAY, SUNDAY)
        assert (ctl, atl, round(ctl - atl, 1)) == (51.7, 83.5, -31.8)

    @pytest.mark.parametrize(
        ("ctl", "saturday", "sunday", "expected"),
        [(20.2, 0.0, 94.0, 21.5), (18.6, 77.0, 48.0, 20.6), (6.7, 98.0, 0.0, 8.6)],
    )
    def test_contract_by_sport(self, ctl, saturday, sunday, expected):
        planned = {date(2026, 12, 19): saturday, SUNDAY: sunday}
        assert forecast_loads(ctl, 0.0, planned, FRIDAY, SUNDAY)[0] == expected

    def test_today_remaining_load_is_included(self):
        with_today = forecast_loads(46.5, 59.1, {FRIDAY: 100.0}, FRIDAY, SUNDAY)
        without = forecast_loads(46.5, 59.1, {}, FRIDAY, SUNDAY)
        assert with_today[0] > without[0]
        assert with_today[1] > without[1]

    def test_sunday_is_today(self):
        """No days ahead: today's loads plus the rest of today's plan."""
        ctl, atl = add_today_load(46.5, 59.1, 100.0)
        assert forecast_loads(46.5, 59.1, {SUNDAY: 100.0}, SUNDAY, SUNDAY) == (round(ctl, 1), round(atl, 1))
        assert forecast_loads(46.5, 59.1, {}, SUNDAY, SUNDAY) == (46.5, 59.1)


class TestPlan:
    @pytest.fixture
    def plan_path(self, tmp_path, monkeypatch):
        path = tmp_path / "plan.json"
        monkeypatch.setattr(widget_service, "PLAN_PATH", path)
        return path

    def test_returned_as_is(self, plan_path):
        plan = {"goal": {"name": "Jajce Half"}, "weeks": [], "extra": "kept"}
        plan_path.write_text(json.dumps(plan), encoding="utf-8")
        assert read_plan() == plan

    @pytest.mark.parametrize(
        "content", [None, b"", b"{broken", b"[1, 2]", b'{"a": NaN}', b'{"a": 1e999}', b'{"a": "\\ud800"}', b"\xff\xfe"]
    )
    def test_missing_or_broken_file_is_none_and_logged(self, plan_path, content):
        if content is not None:
            plan_path.write_bytes(content)
        with patch("data.widget_service.logger.warning") as warning:
            assert read_plan() is None
        warning.assert_called_once()

    def test_target_of_the_sunday(self):
        plan = {"weeks": [{"sunday": "2026-12-13", "ctl": 40}, {"sunday": "2026-12-20", "ctl": 47.1}]}
        assert plan_target(plan, SUNDAY) == 47.1
        assert plan_target(plan, date(2026, 12, 27)) is None

    @pytest.mark.parametrize(
        "plan",
        [
            None,
            {},
            {"weeks": None},
            {"weeks": {"sunday": "2026-12-20", "ctl": 47.1}},
            {"weeks": ["2026-12-20"]},
            {"weeks": [{"sunday": "2026-12-20"}]},
            {"weeks": [{"sunday": "2026-12-20", "ctl": "47,1"}]},
            {"weeks": [{"sunday": "2026-12-20", "ctl": True}]},
            {"weeks": [{"sunday": "2026-12-20", "ctl": -1}]},
            {"weeks": [{"sunday": "2026-12-20", "ctl": 1e308}]},
            {"weeks": [{"sunday": "2026-12-20", "ctl": 10**400}]},
        ],
    )
    def test_no_usable_row(self, plan):
        assert plan_target(plan, SUNDAY) is None

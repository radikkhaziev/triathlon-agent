"""Tests for the pure calculations of data/widget_service.py (no DB access).

The reference numbers come from the agreed contract: real data of 2026-12-18.
"""

import json
from datetime import date, datetime, timedelta
from unittest.mock import patch

import pytest

from data import widget_service
from data.metrics import compute_polarization
from data.polarization_service import _attach_targets
from data.widget_service import (
    add_today_load,
    forecast_loads,
    pick_sunday,
    plan_target,
    polarization_block,
    read_plan,
    strain_block,
    tss_per_day,
)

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


def _last_days(*tss: float) -> dict[date, float]:
    """Daily TSS that ends on FRIDAY, oldest first."""
    return {FRIDAY - timedelta(days=i): float(value) for i, value in enumerate(reversed(tss))}


class TestStrainBlock:
    @pytest.mark.parametrize(
        ("tss", "zone", "monotony"),
        [
            ((0, 40, 0, 255, 88, 0, 68), "calm", 0.76),
            ((100, 50, 100, 50, 100, 50, 0), "building", 1.84),
            ((60, 60, 60, 60, 60, 60, 60), "overload", 2.5),  # flat load: the cap
        ],
    )
    def test_short_history_uses_monotony(self, tss, zone, monotony):
        block = strain_block(_last_days(*tss), FRIDAY, 46.5, 59.1)
        assert block["zone"] == zone
        assert block["monotony"] == monotony
        assert block["gauge"] == {"source": "monotony", "value": monotony, "lo": 1.5, "hi": 2.0, "max": 2.5}

    @pytest.mark.parametrize(("scale", "zone"), [(0.3, "calm"), (3.0, "overload")])
    def test_long_history_uses_personal_percentiles(self, scale, zone):
        week = (0, 60, 80, 0, 70, 120, 90)
        # 20 weeks of different volume, then the current week.
        history = [value * (0.6 + 0.1 * (n % 5)) for n in range(20) for value in week]
        block = strain_block(_last_days(*history, *(v * scale for v in week)), FRIDAY, 46.5, 59.1)
        gauge = block["gauge"]

        assert block["zone"] == zone
        assert gauge["source"] == "strain"
        assert 0 < gauge["lo"] < gauge["hi"] < gauge["max"]
        assert gauge["max"] == pytest.approx(max(gauge["hi"] * 1.25, gauge["value"] * 1.1), abs=0.1)
        assert (gauge["value"] < gauge["lo"]) == (zone == "calm")
        assert (gauge["value"] >= gauge["hi"]) == (zone == "overload")

    @pytest.mark.parametrize(("previous", "delta"), [(271, 180), (0, 451), (500, -49)])
    def test_week_delta_is_signed(self, previous, delta):
        block = strain_block(_last_days(previous, 0, 0, 0, 0, 0, 0, 451), FRIDAY, 46.5, 59.1)
        assert (block["week_tss"], block["week_delta"]) == (451, delta)

    def test_week_tss_is_rounded_once(self):
        """451.46 is 451, the same as in `recap7d.tss`, not 451.5 and then 452."""
        assert strain_block({FRIDAY: 451.46}, FRIDAY, 46.5, 59.1)["week_tss"] == 451

    def test_week_delta_is_rounded_once(self):
        """180.54 is 181; with the previous week rounded to 271.0 first it would be 180."""
        block = strain_block(_last_days(270.96, 0, 0, 0, 0, 0, 0, 451.5), FRIDAY, 46.5, 59.1)
        assert block["week_delta"] == 181

    @pytest.mark.parametrize(
        ("ctl", "atl", "ratio", "status"),
        [
            (46.5, 59.1, 1.27, "sweet"),
            (100.0, 79.0, 0.79, "low"),
            (100.0, 130.4, 1.3, "caution"),  # the status comes from the unrounded ratio
            (100.0, 150.0, 1.5, "danger"),
            (0.0, 5.0, None, None),
        ],
    )
    def test_acwr(self, ctl, atl, ratio, status):
        block = strain_block(_last_days(50), FRIDAY, ctl, atl)
        assert (block["acwr"], block["acwr_status"]) == (ratio, status)
        assert block["zone"] is not None

    @pytest.mark.parametrize("daily_tss", [{}, {FRIDAY - timedelta(days=7): 100.0}])
    def test_no_load_this_week(self, daily_tss):
        assert strain_block(daily_tss, FRIDAY, 46.5, 59.1) is None


def _windows(sport: str, phase: str, *zone_times: list[int]) -> dict[int, dict]:
    windows = {28: compute_polarization(list(zone_times))}
    _attach_targets(windows, sport, phase)
    return windows


class TestPolarizationBlock:
    # 81.2 / 12.4 / 6.4 % of 10 hours: the example of the contract.
    RUN = [20000, 9232, 4464, 2000, 304]
    # 68.5 / 26.0 / 5.5 % of 10 hours.
    RIDE = [10000, 14660, 9360, 1980, 0]

    def test_contract_example(self):
        """The exact set of keys: the route is public."""
        windows = {"run": _windows("run", "base", self.RUN), "ride": _windows("ride", "base", self.RIDE)}
        assert polarization_block(windows, "base") == {
            "days": 28,
            "phase": "base",
            "run": {
                "low_pct": 81.2,
                "mid_pct": 12.4,
                "high_pct": 6.4,
                "total_hours": 10.0,
                "n_activities": 1,
                "pattern": "polarized",
                "polarization_index": 1.62,
                "verdict": "on_target",
                "target": {
                    "model": "pyramidal",
                    "low_pct_target": 84.0,
                    "mid_pct_max": 14.0,
                    "high_pct_target": 6.0,
                    "high_pct_max": 10.0,
                    "pi_target_min": None,
                },
            },
            "ride": {
                "low_pct": 68.5,
                "mid_pct": 26.0,
                "high_pct": 5.5,
                "total_hours": 10.0,
                "n_activities": 1,
                "pattern": "threshold",
                "polarization_index": 1.16,
                "verdict": "on_target",
                "target": {
                    "model": "pyramidal",
                    "low_pct_target": 72.0,
                    "mid_pct_max": 32.0,
                    "high_pct_target": 6.0,
                    "high_pct_max": 10.0,
                    "pi_target_min": None,
                },
            },
        }

    def test_sport_without_data_is_null(self):
        block = polarization_block({"run": _windows("run", "base", self.RUN), "ride": _windows("ride", "base")}, "base")
        assert block["run"] is not None
        assert block["ride"] is None

    def test_index_is_null_without_hard_time(self):
        run = _windows("run", "base", [3000, 500, 100, 0, 0])
        block = polarization_block({"run": run, "ride": _windows("ride", "base")}, "base")
        assert block["run"]["polarization_index"] is None
        assert block["run"]["high_pct"] == 0

    def test_peak_has_an_index_target_for_run_only(self):
        windows = {"run": _windows("run", "peak", self.RUN), "ride": _windows("ride", "peak", self.RIDE)}
        block = polarization_block(windows, "peak")
        assert block["phase"] == "peak"
        assert (block["run"]["target"]["model"], block["run"]["target"]["pi_target_min"]) == ("polarized", 2.0)
        assert (block["ride"]["target"]["model"], block["ride"]["target"]["pi_target_min"]) == ("polarized", None)
        assert block["run"]["verdict"] == "too_much_z2"  # 12.4 % is over the peak limit of 8 %

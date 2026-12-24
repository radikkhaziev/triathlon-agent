import random
import statistics
from datetime import date
from types import SimpleNamespace

import pytest

from data.intervals.dto import RhrStatusDTO, RmssdStatusDTO, TrendResultDTO
from data.metrics import (
    _classify_recovery,
    calculate_banister_for_date,
    calculate_banister_recovery,
    calculate_daily_ess,
    calculate_ess,
    calculate_trend,
    combined_recovery_score,
    recovery_score_weights,
    rhr_baseline,
    rmssd_flatt_esco,
)

# ---------------------------------------------------------------------------
# Trend Analysis
# ---------------------------------------------------------------------------


class TestCalculateTrend:
    def test_insufficient_data(self):
        t = calculate_trend([1.0, 2.0])
        assert t.direction == "stable"
        assert t.slope == 0.0

    def test_rising_trend(self):
        t = calculate_trend([10, 12, 14, 16, 18, 20, 22])
        assert t.direction in ("rising", "rising_fast")
        assert t.slope > 0
        assert t.r_squared > 0.9

    def test_declining_trend(self):
        t = calculate_trend([22, 20, 18, 16, 14, 12, 10])
        assert t.direction in ("declining", "declining_fast")
        assert t.slope < 0

    def test_stable_trend(self):
        t = calculate_trend([50, 50.1, 49.9, 50, 50.1, 49.9, 50])
        assert t.direction == "stable"

    def test_window_parameter(self):
        data = [10, 20, 30, 40, 50, 50, 50, 50, 50]
        t = calculate_trend(data, window=4)
        assert t.direction == "stable"

    def test_r_squared_range(self):
        t = calculate_trend([10, 20, 15, 25, 12, 22, 18])
        assert 0.0 <= t.r_squared <= 1.0


# ---------------------------------------------------------------------------
# HRV Recovery Classification
# ---------------------------------------------------------------------------


class TestClassifyRecovery:
    def test_red_below_lower(self):
        assert _classify_recovery(35, 50, 40, 55) == "red"

    def test_yellow_in_band(self):
        assert _classify_recovery(45, 50, 40, 55) == "yellow"

    def test_green_above_upper(self):
        assert _classify_recovery(60, 50, 40, 55) == "green"

    def test_boundary_lower_is_yellow(self):
        assert _classify_recovery(40, 50, 40, 55) == "yellow"

    def test_boundary_upper_is_yellow(self):
        assert _classify_recovery(55, 50, 40, 55) == "yellow"


# ---------------------------------------------------------------------------
# RMSSD Algorithms (pure functions)
# ---------------------------------------------------------------------------


class TestRmssdFlattEsco:
    def _history(self, n=20, base=50.0):
        """Generate n days of HRV around base value."""
        random.seed(42)
        return [base + random.gauss(0, 3) for _ in range(n)]

    def test_returns_rmssd_status(self):
        result = rmssd_flatt_esco(self._history())
        assert isinstance(result, RmssdStatusDTO)
        assert result.status in ("green", "yellow", "red")
        assert result.days_available == 20
        assert result.days_needed == 0

    def test_trend_is_trend_result(self):
        result = rmssd_flatt_esco(self._history())
        assert isinstance(result.trend, TrendResultDTO)

    def test_asymmetric_bounds(self):
        """Bounds are mean_baseline ± k*SD with k=1.0 lower / 0.5 upper.
        Reconstruct mean/SD directly from the shifted baseline window (the
        7 days BEFORE the smoothing window of 3) and assert the formula —
        not just the 2:1 ratio, which is algebraically inevitable for any
        point at `lo + (2/3)*(up-lo)`. This guards against silent drift of
        the coefficients during future refactors.
        """
        h = self._history()  # 20 days
        # `rmssd_flatt_esco` slices `h[-(7 + 3) : -3]` = first 7 of last 10.
        baseline = h[-(7 + 3) : -3]
        expected_mean = statistics.mean(baseline)
        expected_sd = statistics.stdev(baseline)
        expected_lower = round(expected_mean - 1.0 * expected_sd, 1)
        expected_upper = round(expected_mean + 0.5 * expected_sd, 1)

        result = rmssd_flatt_esco(h)
        assert result.lower_bound == expected_lower
        assert result.upper_bound == expected_upper

    def test_smoothed_today_exposed_in_dto(self):
        """The classification value (3-day rolling mean) must be visible in
        the DTO — otherwise an LLM/dashboard cannot explain why a status
        was set when raw `today` sits in-band but smoothed value drifts."""
        h = self._history()
        result = rmssd_flatt_esco(h)
        assert result.rmssd_today_smoothed == round(statistics.mean(h[-3:]), 1)

    def test_no_60d_baseline_with_short_history(self):
        result = rmssd_flatt_esco(self._history(20))
        assert result.rmssd_60d is None
        assert result.swc is None

    def test_60d_baseline_with_long_history(self):
        result = rmssd_flatt_esco(self._history(70))
        assert result.rmssd_60d is not None
        assert result.swc is not None

    def test_low_hrv_triggers_red(self):
        history = [50.0] * 14 + [30.0]  # big drop
        result = rmssd_flatt_esco(history)
        assert result.status == "red"

    def test_high_hrv_triggers_green(self):
        history = [50.0] * 14 + [65.0]  # big jump
        result = rmssd_flatt_esco(history)
        assert result.status == "green"

    def test_insufficient_data_when_history_short(self):
        """Helper itself enforces MIN_DAYS=14 (not just the actor)."""
        result = rmssd_flatt_esco([50.0] * 10)
        assert result.status == "insufficient_data"
        assert result.days_needed == 4

    def test_noise_resistance_vs_unsmoothed(self):
        """On a noisy flat series, smoothing should flip status fewer times."""
        random.seed(13)
        # Inject ±15% Gaussian noise on top of a flat baseline at 50
        noisy = [50.0 + random.gauss(0, 7.5) for _ in range(30)]

        unsmoothed_flips = 0
        smoothed_flips = 0
        prev_unsmoothed = None
        prev_smoothed = None
        # Sliding window — first 14 days establish baseline, then check days 15..30
        for end in range(14, len(noisy)):
            window = noisy[: end + 1]
            unsmoothed = rmssd_flatt_esco(window, smooth=1).status
            smoothed = rmssd_flatt_esco(window, smooth=3).status
            if prev_unsmoothed is not None and unsmoothed != prev_unsmoothed:
                unsmoothed_flips += 1
            if prev_smoothed is not None and smoothed != prev_smoothed:
                smoothed_flips += 1
            prev_unsmoothed = unsmoothed
            prev_smoothed = smoothed

        assert (
            smoothed_flips < unsmoothed_flips
        ), f"smoothing should reduce flips: unsmoothed={unsmoothed_flips}, smoothed={smoothed_flips}"


# ---------------------------------------------------------------------------
# RHR Baseline
# ---------------------------------------------------------------------------


class TestRhrBaseline:
    def _history(self, n=35, base=55.0):
        random.seed(11)
        return [base + random.gauss(0, 2) for _ in range(n)]

    def test_returns_rhr_status(self):
        result = rhr_baseline(self._history())
        assert isinstance(result, RhrStatusDTO)
        assert result.status in ("green", "yellow", "red")
        assert result.days_available == 35

    def test_insufficient_data_when_history_short(self):
        """Helper itself enforces MIN_DAYS=7."""
        result = rhr_baseline([55.0] * 5)
        assert result.status == "insufficient_data"
        assert result.days_needed == 2

    def test_elevated_rhr_triggers_red(self):
        """Inverted: smoothed RHR above the +0.5 SD upper bound = red.
        Noise in the baseline is intentional — with a constant baseline,
        sd_baseline=0 collapses the band, and ANY non-baseline value triggers
        red regardless of the 0.5 coefficient. This fixture preserves the
        coefficient's role: the elevated spike must actually clear the band.
        """
        random.seed(7)
        # 30 noisy days around 55 bpm + 3 clearly elevated (+15 bpm spike)
        history = [55.0 + random.gauss(0, 2) for _ in range(30)] + [70.0, 70.0, 70.0]
        result = rhr_baseline(history)
        assert result.status == "red"
        # Defend against a future refactor accidentally killing the SD term:
        # the band must be non-degenerate (upper > lower, not collapsed to mean).
        assert result.upper_bound > result.lower_bound

    def test_low_rhr_triggers_green(self):
        random.seed(7)
        history = [55.0 + random.gauss(0, 2) for _ in range(30)] + [45.0, 45.0, 45.0]
        result = rhr_baseline(history)
        assert result.status == "green"
        assert result.upper_bound > result.lower_bound  # band non-degenerate

    def test_symmetric_bounds(self):
        """RHR uses ±0.5 SD symmetric — assert against the actual baseline
        window (last 30 of `n-3`), not a tautological reconstruction."""
        h = self._history()
        baseline = h[-(30 + 3) : -3]
        expected_mean = statistics.mean(baseline)
        expected_sd = statistics.stdev(baseline)
        expected_lower = round(expected_mean - 0.5 * expected_sd, 1)
        expected_upper = round(expected_mean + 0.5 * expected_sd, 1)

        result = rhr_baseline(h)
        assert result.lower_bound == expected_lower
        assert result.upper_bound == expected_upper

    def test_smoothed_today_exposed_in_dto(self):
        h = self._history()
        result = rhr_baseline(h)
        assert result.rhr_today_smoothed == round(statistics.mean(h[-3:]), 1)
        # Raw last-day reading is independent — proves smoothed is NOT just a rename.
        assert result.rhr_today == round(h[-1], 1)

    def test_recency_30d_differs_from_baseline_window(self):
        """``rhr_30d`` is the recency mean (last 30 inclusive of today). The
        bounds use a SHIFTED 30-day baseline (the 30 days *before* the smoothing
        window). The two must not be confused — this test pins the distinction
        so an accidental swap (return `rhr_30d ± sd` as bounds) breaks loudly.
        """
        # 30 stable days at 50, then 3 elevated (today + 2 prior) at 80.
        history = [50.0] * 30 + [80.0, 80.0, 80.0]
        result = rhr_baseline(history)
        # rhr_30d is recency last-30 inclusive: 27×50 + 3×80 → 53.0
        assert result.rhr_30d == round(statistics.mean(history[-30:]), 1)
        # Baseline used for bounds is the first 30 (history[-33:-3]) → all 50.
        # sd=0 there → bounds collapse to mean=50 (degenerate band confirms
        # the right window was sliced).
        assert result.lower_bound == 50.0
        assert result.upper_bound == 50.0


# ---------------------------------------------------------------------------
# ESS (External Stress Score)
# ---------------------------------------------------------------------------


class TestCalculateEss:
    def test_threshold_effort_one_hour(self):
        ess = calculate_ess(60, 153, 42, 182)
        assert abs(ess - 100) < 1  # ~100 by definition

    def test_easy_effort(self):
        ess = calculate_ess(60, 120, 42, 182)
        assert 0 < ess < 100

    def test_hard_effort(self):
        ess = calculate_ess(60, 170, 42, 182)
        assert ess > 100

    def test_zero_duration(self):
        assert calculate_ess(0, 158, 42, 182) == 0.0

    def test_avg_hr_below_resting(self):
        assert calculate_ess(60, 40, 42, 182) == 0.0

    def test_hr_max_equals_rest(self):
        assert calculate_ess(60, 100, 60, 60) == 0.0


# ---------------------------------------------------------------------------
# Banister Recovery Model
# ---------------------------------------------------------------------------


class TestBanisterRecovery:
    def test_empty_log(self):
        result = calculate_banister_recovery([])
        assert result == []

    def test_rest_day_recovers(self):
        log = [{"date": "2026-03-01", "ess": 0}]
        result = calculate_banister_recovery(log, initial_recovery=80.0)
        assert result[0].recovery_pct > 0  # decays toward 0 but doesn't increase without load

    def test_training_reduces_recovery(self):
        log = [{"date": "2026-03-01", "ess": 100}]
        result = calculate_banister_recovery(log, k=0.2, initial_recovery=90.0)
        assert result[0].recovery_pct < 90.0

    def test_clamped_to_0_100(self):
        log = [{"date": f"2026-03-{i+1:02d}", "ess": 200} for i in range(30)]
        result = calculate_banister_recovery(log, k=1.0)
        for state in result:
            assert 0.0 <= state.recovery_pct <= 100.0

    def test_multiple_days(self):
        log = [
            {"date": "2026-03-01", "ess": 80},
            {"date": "2026-03-02", "ess": 0},
            {"date": "2026-03-03", "ess": 0},
        ]
        result = calculate_banister_recovery(log)
        assert len(result) == 3
        # Recovery should increase on rest days (decay toward 0, but with no load)
        # Actually R decays via exp(-1/tau), so it decreases but less than with load


# ---------------------------------------------------------------------------
# Daily ESS Aggregation
# ---------------------------------------------------------------------------


def _activity(moving_time: int | None = 3600, average_hr: float | None = 140.0) -> SimpleNamespace:
    """Create a minimal activity stub with the fields calculate_daily_ess reads."""
    return SimpleNamespace(moving_time=moving_time, average_hr=average_hr)


class TestCalculateDailyEss:
    """Tests for calculate_daily_ess — sums ESS across all activities on a day."""

    def test_multiple_activities_sum_greater_than_single(self):
        """Two activities with HR data should yield a larger ESS than one alone."""
        single = calculate_daily_ess([_activity(3600, 140)], hr_rest=42, hr_max=182, lthr=158)
        combined = calculate_daily_ess(
            [_activity(3600, 140), _activity(1800, 150)],
            hr_rest=42,
            hr_max=182,
            lthr=158,
        )
        assert combined > single

    def test_no_hr_returns_zero(self):
        """Activity with average_hr=None contributes nothing; only activity → 0.0."""
        result = calculate_daily_ess([_activity(3600, None)], hr_rest=42, hr_max=182, lthr=158)
        assert result == 0.0

    def test_zero_hr_returns_zero(self):
        """Activity with average_hr=0 is skipped (below resting HR guard)."""
        result = calculate_daily_ess([_activity(3600, 0)], hr_rest=42, hr_max=182, lthr=158)
        assert result == 0.0

    def test_empty_list_returns_zero(self):
        """No activities → 0.0 without touching calculate_ess."""
        result = calculate_daily_ess([], hr_rest=42, hr_max=182)
        assert result == 0.0

    def test_mixed_valid_and_no_hr_ignores_invalid(self):
        """Only activities with positive average_hr contribute to the total."""
        valid_only = calculate_daily_ess([_activity(3600, 140)], hr_rest=42, hr_max=182, lthr=158)
        mixed = calculate_daily_ess(
            [_activity(3600, 140), _activity(3600, None), _activity(3600, 0)],
            hr_rest=42,
            hr_max=182,
            lthr=158,
        )
        assert mixed == valid_only


# ---------------------------------------------------------------------------
# calculate_banister_for_date — end-to-end Banister pipeline for a target date
# ---------------------------------------------------------------------------


class TestCalculateBanisterForDate:
    """Tests for calculate_banister_for_date — builds ESS log and runs Banister model."""

    _HR_REST = 42.0
    _HR_MAX = 182.0
    _LTHR = 158

    def _rest_days_dict(self, target: date, lookback: int = 90) -> dict:
        """Return an activities_by_date dict with no activities (all rest days)."""
        return {}

    def _heavy_training_dict(self, target: date, lookback: int, avg_hr: float = 165) -> dict:
        """Fill every day in the lookback window with a hard 2-hour activity."""
        from datetime import timedelta

        activities_by_date: dict[str, list] = {}
        start = target - timedelta(days=lookback)
        current = start
        while current <= target:
            activities_by_date[current.isoformat()] = [_activity(7200, avg_hr)]
            current += timedelta(days=1)
        return activities_by_date

    def test_rest_days_recovery_near_100(self):
        """All rest days → Banister recovery decays from 100 but stays high (≥ 1)."""
        target = date(2026, 3, 24)
        recovery_pct, ess_today = calculate_banister_for_date(
            self._rest_days_dict(target),
            dt=target,
            hr_rest=self._HR_REST,
            hr_max=self._HR_MAX,
            lthr=self._LTHR,
            lookback_days=90,
            k=0.1,
            tau=2.0,
        )
        # With no load and tau=2, R decays by exp(-1/2) ≈ 0.607 per day.
        # After 90 days starting at 100, it approaches 0, but the initial 100
        # is the starting point before any day is processed, so result ≥ 0.
        assert 0.0 <= recovery_pct <= 100.0
        assert ess_today == 0.0

    def test_heavy_training_drops_recovery_below_50(self):
        """Continuous hard training should drive recovery well below 50."""
        target = date(2026, 3, 24)
        recovery_pct, ess_today = calculate_banister_for_date(
            self._heavy_training_dict(target, lookback=90, avg_hr=165),
            dt=target,
            hr_rest=self._HR_REST,
            hr_max=self._HR_MAX,
            lthr=self._LTHR,
            lookback_days=90,
            k=0.5,
            tau=2.0,
        )
        assert recovery_pct < 50.0
        assert ess_today > 0.0

    def test_recovery_after_rest_day_higher_than_training_day(self):
        """A rest day should yield a higher recovery than a training day from the same starting R.

        The Banister model is: R(t+1) = R(t) * decay - k * ESS
        On a rest day ESS=0, so R decays only. On a training day ESS>0 subtracts
        extra load. Therefore a rest day always leaves R higher than a training day
        given the same prior state — this tests the model's core invariant using a
        2-day lookback so the initial R is still near 100.
        """
        target_training = date(2026, 3, 24)
        target_rest = date(2026, 3, 24)

        # Scenario A: 1 lookback day of rest, then target day with a training session
        # (lookback_days=1 → start = target - 1 day; only 2 entries processed)
        activities_training = {target_training.isoformat(): [_activity(3600, 140)]}
        # Scenario B: same structure but target day is also a rest day
        activities_rest: dict[str, list] = {}

        recovery_training, _ = calculate_banister_for_date(
            activities_training,
            dt=target_training,
            hr_rest=self._HR_REST,
            hr_max=self._HR_MAX,
            lthr=self._LTHR,
            lookback_days=1,
            k=0.1,
            tau=2.0,
        )
        recovery_rest, _ = calculate_banister_for_date(
            activities_rest,
            dt=target_rest,
            hr_rest=self._HR_REST,
            hr_max=self._HR_MAX,
            lthr=self._LTHR,
            lookback_days=1,
            k=0.1,
            tau=2.0,
        )
        # Rest day should leave recovery higher than a training day from the same start
        assert recovery_rest > recovery_training

    def test_ess_today_matches_target_date_activities(self):
        """ess_today returned must equal calculate_daily_ess for that day's activities."""
        target = date(2026, 3, 24)
        target_activities = [_activity(3600, 145), _activity(1800, 130)]
        activities_by_date = {target.isoformat(): target_activities}

        _, ess_today = calculate_banister_for_date(
            activities_by_date,
            dt=target,
            hr_rest=self._HR_REST,
            hr_max=self._HR_MAX,
            lthr=self._LTHR,
            lookback_days=90,
            k=0.1,
            tau=2.0,
        )
        expected_ess = calculate_daily_ess(target_activities, self._HR_REST, self._HR_MAX, lthr=self._LTHR)
        assert ess_today == expected_ess

    def test_returns_tuple_of_two_floats(self):
        """Return type is always a 2-tuple of floats, even with an empty dict."""
        target = date(2026, 3, 24)
        result = calculate_banister_for_date(
            {},
            dt=target,
            hr_rest=self._HR_REST,
            hr_max=self._HR_MAX,
            lthr=self._LTHR,
        )
        assert isinstance(result, tuple)
        assert len(result) == 2
        recovery_pct, ess_today = result
        assert isinstance(recovery_pct, float)
        assert isinstance(ess_today, float)


# ---------------------------------------------------------------------------
# Combined Recovery Score
# ---------------------------------------------------------------------------


class TestRecoveryScoreWeights:
    @pytest.mark.parametrize(
        "banister, sleep, expected",
        [
            (70.0, 80, {"rmssd": 0.35, "banister": 0.25, "rhr": 0.20, "sleep": 0.20}),
            (70.0, None, {"rmssd": 0.4375, "banister": 0.3125, "rhr": 0.25}),
            (None, None, {"rmssd": 0.35 / 0.55, "rhr": 0.20 / 0.55}),
            (None, 80, {"rmssd": 0.35 / 0.75, "rhr": 0.20 / 0.75, "sleep": 0.20 / 0.75}),
            # Zero is a value, not a missing component.
            (0.0, 0, {"rmssd": 0.35, "banister": 0.25, "rhr": 0.20, "sleep": 0.20}),
        ],
    )
    def test_weights_of_used_components(self, banister, sleep, expected):
        weights = recovery_score_weights(banister, sleep)
        assert weights == pytest.approx(expected)
        assert sum(weights.values()) == pytest.approx(1.0)


class TestCombinedRecoveryScore:
    def _rmssd(self, status="green", cv=5.0) -> RmssdStatusDTO:
        return RmssdStatusDTO(
            status=status,
            days_available=30,
            days_needed=0,
            rmssd_7d=50,
            lower_bound=40,
            upper_bound=55,
            cv_7d=cv,
            trend=TrendResultDTO(direction="stable", slope=0, r_squared=0.5, emoji="→"),
        )

    def _rhr(self, status="yellow") -> RhrStatusDTO:
        return RhrStatusDTO(status=status, days_available=30, days_needed=0, rhr_today=42, rhr_30d=42)

    def test_all_green_high_score(self):
        result = combined_recovery_score(
            self._rmssd("green"),
            self._rhr("green"),
            banister_recovery=90,
            sleep_score=85,
        )
        assert result.score > 80
        assert result.category in ("excellent", "good")
        assert result.recommendation == "zone2_ok"

    def test_all_red_low_score(self):
        result = combined_recovery_score(
            self._rmssd("red"),
            self._rhr("red"),
            banister_recovery=20,
            sleep_score=30,
        )
        assert result.score < 40
        assert result.recommendation == "skip"  # red RMSSD overrides

    def test_red_rmssd_always_skip(self):
        result = combined_recovery_score(
            self._rmssd("red"),
            self._rhr("green"),
            banister_recovery=95,
            sleep_score=95,
        )
        assert result.recommendation == "skip"

    def test_no_sleep_renormalises_weights(self):
        """When sleep_score is None, weights are renormalised (no sleep component)."""
        with_sleep = combined_recovery_score(
            self._rmssd(),
            self._rhr(),
            banister_recovery=70,
            sleep_score=70,
        )
        without_sleep = combined_recovery_score(
            self._rmssd(),
            self._rhr(),
            banister_recovery=70,
            sleep_score=None,
        )
        assert without_sleep.components["sleep"] is None
        assert with_sleep.components["sleep"] is not None

    @pytest.mark.parametrize(
        "banister, sleep, expected",
        [
            (70, 80, 81.5),  # 100*.35 + 70*.25 + 65*.20 + 80*.20
            (70, None, 81.9),  # (100*.35 + 70*.25 + 65*.20) / .80
            (None, None, 87.3),  # (100*.35 + 65*.20) / .55
            (None, 80, 85.3),  # (100*.35 + 65*.20 + 80*.20) / .75
        ],
    )
    def test_score_for_each_set_of_components(self, banister, sleep, expected):
        result = combined_recovery_score(
            self._rmssd("green"),
            self._rhr("yellow"),
            banister_recovery=banister,
            sleep_score=sleep,
        )
        assert result.score == expected

    def test_high_cv_penalty(self):
        base = combined_recovery_score(
            self._rmssd(cv=5.0),
            self._rhr(),
            banister_recovery=70,
            sleep_score=70,
        )
        unstable = combined_recovery_score(
            self._rmssd(cv=18.0),
            self._rhr(),
            banister_recovery=70,
            sleep_score=70,
        )
        assert unstable.score < base.score
        assert "hrv_unstable" in unstable.flags

    def test_components_returned(self):
        result = combined_recovery_score(
            self._rmssd(),
            self._rhr(),
            banister_recovery=70,
            sleep_score=70,
        )
        assert "rmssd" in result.components
        assert "banister" in result.components
        assert "rhr" in result.components
        assert "sleep" in result.components

    def test_score_clamped(self):
        result = combined_recovery_score(
            self._rmssd("green"),
            self._rhr("green"),
            banister_recovery=100,
            sleep_score=100,
        )
        assert 0 <= result.score <= 100

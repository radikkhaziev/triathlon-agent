"""Tests for ATP Phase 2: workout parsing and adaptation."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from data.db import AthleteThresholdsDTO
from data.intervals.dto import RecoveryScoreDTO, WorkoutStepDTO
from data.utils import FALLBACK_BIKE_HR_ZONES, FRIEL_RUN_HR_ZONES
from data.workout_adapter import (
    StepZoneContext,
    _humango_announced_total_meters,
    _humango_shrink_repeats_to_announced,
    _step_distance_meters,
    _step_duration_seconds,
    _sum_swim_distance,
    compute_constraints,
    estimate_step_zone,
    estimate_workout_max_zone,
    hr_zone_for_bpm,
    humango_to_intervals_steps,
    is_humango_event,
    needs_adaptation,
    parse_humango_description,
    steps_for_adaptation_check,
)
from mcp_server.tools.zones import _fallback_hr_zones, _hr_zones_from_boundaries

# ---------------------------------------------------------------------------
# Real HumanGo descriptions (from production DB)
# ---------------------------------------------------------------------------

BIKE_DESCRIPTION = """sport: cycling

total distance: 22.32 km

total duration: 50 min

The Goal Of This Session: is to improve fat utilisation in your body

View on HumanGo: https://redirect.humango.ai/myday?date=2026-04-02

==============================

warmup

duration: 5 min

power:

low: 116 W

high: 151 W

==============================

======= repeat 8 times =====

==============================

interval

Build cadence from 90 to 115 gradually

duration: 4 min

power:

low: 119 W

high: 170 W

==============================

recovery

duration: 1 min

power:

low: 95 W

high: 119 W

==============================

cooldown

Reduce intensity, if needed, to lower heart rate.

duration: 5 min

power:

low: 95 W

high: 119 W
"""

RUN_DESCRIPTION = """sport: running

total duration: 22 min

==============================

warmup

Big arm swing, focus on deep and complete breaths

duration: 3 min

heart rate:

low: 102 bpm

high: 127 bpm

==============================

======= repeat 3 times =====

==============================

interval

duration: 4 min

heart rate:

low: 127 bpm

high: 148 bpm

==============================

recovery

duration: 2 min

heart rate:

low: 102 bpm

high: 127 bpm

==============================

cooldown

duration: 1 min

heart rate:

low: 102 bpm

high: 127 bpm
"""

SWIM_DESCRIPTION = """sport: swimming

total distance: 1100 meters

View on HumanGo: https://redirect.humango.ai/myday?date=2026-04-01

==============================

======= repeat 4 times =====

==============================

warmup

distance: 50 meters

pace:

low: 2:55 per 100 meters

high: 2:39 per 100 meters

==============================

rest

duration: 0 min 30 sec

==============================

interval

distance: 100 meters

pace:

low: 2:55 per 100 meters

high: 2:39 per 100 meters

==============================

rest

duration: 0 min 20 sec
"""

# Aug-2026 format change (production event 129162172): «View on HumanGO»
# casing, per-step `distance: N.NN km` for Run/Ride (Swim keeps meters).
RUN_DESCRIPTION_AUG2026 = """sport: running

total distance: 6.12 km

total duration: 44 min 30 sec

Elevation: flat

After completing a thorough warm up - settle into some 1 km Z4 efforts.

View on HumanGO: https://app.humango.ai/myday?date=2026-08-25

==============================

warmup

Aim to reach Z2 by the end of your warm up

duration: 15 min

heart rate:

low: 120 bpm

high: 140 bpm

==============================

======= repeat 2 times =====

==============================

interval

Aim to maintain race intensity if Z4 is too hard

distance: 1.00 km

heart rate:

low: 155 bpm

high: 162 bpm

==============================

recovery

distance: 0.50 km

heart rate:

low: 108 bpm

high: 135 bpm

==============================

cooldown

Gradually lower heart rate to Z1 by the end of your warm down

duration: 10 min

heart rate:

low: 108 bpm

high: 135 bpm
"""


# ---------------------------------------------------------------------------
# Parser tests
# ---------------------------------------------------------------------------


class TestParseHumangoDescription:
    def test_bike_workout_structure(self):
        steps = parse_humango_description(BIKE_DESCRIPTION)
        assert len(steps) >= 3  # warmup + repeat group + cooldown

        # Warmup
        assert steps[0].text == "Warm-up"
        assert steps[0].duration == 300  # 5 min
        assert steps[0].power is not None
        assert steps[0].power["low"] == 116

        # Cooldown (last step)
        cooldown = steps[-1]
        assert cooldown.text == "Cool-down"
        assert cooldown.duration == 300  # 5 min

    def test_bike_repeat_group(self):
        steps = parse_humango_description(BIKE_DESCRIPTION)
        repeat = next((s for s in steps if s.reps), None)
        assert repeat is not None
        assert repeat.reps == 8
        assert len(repeat.steps) == 2  # interval + recovery

    def test_bike_power_targets(self):
        steps = parse_humango_description(BIKE_DESCRIPTION)
        warmup = steps[0]
        assert warmup.power["units"] == "watts"
        assert warmup.power["low"] == 116
        assert warmup.power["high"] == 151

    def test_run_workout_structure(self):
        steps = parse_humango_description(RUN_DESCRIPTION)
        assert len(steps) >= 3

        warmup = steps[0]
        assert warmup.text == "Warm-up"
        assert warmup.duration == 180  # 3 min
        assert warmup.hr is not None
        assert warmup.hr["low"] == 102
        assert warmup.hr["high"] == 127

    def test_run_hr_targets(self):
        steps = parse_humango_description(RUN_DESCRIPTION)
        repeat = next((s for s in steps if s.reps), None)
        assert repeat is not None
        assert repeat.reps == 3
        interval = repeat.steps[0]
        assert interval.hr["low"] == 127
        assert interval.hr["high"] == 148

    def test_swim_workout_structure(self):
        steps = parse_humango_description(SWIM_DESCRIPTION)
        assert len(steps) >= 1

        # Should have a repeat group
        repeat = next((s for s in steps if s.reps), None)
        assert repeat is not None
        assert repeat.reps == 4

    def test_swim_pace_targets(self):
        steps = parse_humango_description(SWIM_DESCRIPTION)
        repeat = next((s for s in steps if s.reps), None)
        warmup = repeat.steps[0]
        assert warmup.pace is not None
        assert warmup.pace["units"] == "sec_per_100m"
        # 2:55 = 175s, 2:39 = 159s
        assert warmup.pace["low"] == 175
        assert warmup.pace["high"] == 159

    def test_empty_description(self):
        assert parse_humango_description("") == []
        assert parse_humango_description(None) == []

    def test_no_separator_description(self):
        """Plain text without ====== should return empty."""
        result = parse_humango_description("Just a plain text workout description")
        assert result == []


# ---------------------------------------------------------------------------
# Zone estimation tests
# ---------------------------------------------------------------------------


HR_ZONES_7 = [136, 152, 160, 169, 174, 180, 190]
HR_ZONES_5 = [120, 140, 155, 170, 185]
HR_ZONES_BAD_MAX = [136, 152, 160, 169, 174, 180, 150]  # the max HR is below the previous limit


class TestHrZoneForBpm:
    @pytest.mark.parametrize("hr_zones", [HR_ZONES_7, HR_ZONES_5, HR_ZONES_BAD_MAX])
    def test_synced_zones_agree_with_get_zones(self, hr_zones):
        zones = _hr_zones_from_boundaries(hr_zones, None)
        for bpm in range(60, 201):
            expected = [z["zone"] for z in zones if z["min_hr"] <= bpm <= z.get("max_hr", 999)]
            assert [hr_zone_for_bpm(bpm, sport="Run", lthr=170, hr_zones=hr_zones)] == expected, bpm

    @pytest.mark.parametrize("sport, table", [("Run", FRIEL_RUN_HR_ZONES), ("Ride", FALLBACK_BIKE_HR_ZONES)])
    @pytest.mark.parametrize("lthr", [153, 165, 170])
    def test_fallback_zones_agree_with_get_zones(self, sport, table, lthr):
        zones = _fallback_hr_zones(lthr, table)
        for bpm in range(60, 201):
            # `get_zones` gives a shared limit to two zones and leaves gaps: the lower zone wins.
            inside = [z["zone"] for z in zones if z["min_hr"] <= bpm <= z["max_hr"]]
            below = [z["zone"] for z in zones if z["min_hr"] <= bpm]
            expected = inside[0] if inside else below[-1]
            assert hr_zone_for_bpm(bpm, sport=sport, lthr=lthr, hr_zones=None) == expected, bpm

    @pytest.mark.parametrize("sport, lthr", [("Run", None), ("Swim", 170), ("Other", 170), (None, 170)])
    def test_unknown_zones(self, sport, lthr):
        assert hr_zone_for_bpm(150, sport=sport, lthr=lthr, hr_zones=None) is None


class TestZoneEstimation:
    RUN = StepZoneContext(sport="Run", lthr=170, max_hr=190)
    RIDE = StepZoneContext(sport="Ride", lthr=170, max_hr=190, ftp=233)

    def test_power_z2(self):
        step = WorkoutStepDTO(power={"low": 116, "high": 151, "units": "watts"})
        assert estimate_step_zone(step, self.RIDE) == 2  # ~57% FTP

    def test_power_z3(self):
        step = WorkoutStepDTO(power={"low": 180, "high": 210, "units": "watts"})
        assert estimate_step_zone(step, self.RIDE) == 3  # ~84% FTP

    def test_power_z4(self):
        step = WorkoutStepDTO(power={"low": 210, "high": 245, "units": "watts"})
        assert estimate_step_zone(step, self.RIDE) == 4  # ~98% FTP

    def test_run_step_without_synced_zones(self):
        """The example of #557: the old table of 5 zones returned Z3."""
        step = WorkoutStepDTO(hr={"low": 144, "high": 151, "units": "bpm"})
        assert estimate_step_zone(step, self.RUN) == 2

    def test_ride_step_without_synced_zones(self):
        step = WorkoutStepDTO(hr={"low": 144, "high": 151, "units": "bpm"})
        assert estimate_step_zone(step, self.RIDE) == 3  # 86.8% LTHR, Z3 of the bike table is 83-94%

    @pytest.mark.parametrize("sport", ["Run", "Ride", "Swim"])
    def test_synced_zones_win(self, sport):
        ctx = StepZoneContext(sport=sport, lthr=170, hr_zones=[150, 160, 170, 180, 190])
        assert estimate_step_zone(WorkoutStepDTO(hr={"low": 144, "high": 151, "units": "bpm"}), ctx) == 1

    @pytest.mark.parametrize(
        "target, zone",
        [
            ({"start": 84, "end": 90, "units": "%lthr"}, 2),  # 147.03 bpm
            ({"low": 147, "high": 148, "units": "bpm"}, 2),  # 147.5 bpm
            ({"start": 87, "end": 88, "units": "%lthr"}, 3),  # 147.9 bpm
        ],
    )
    def test_fraction_of_a_beat_at_the_zone_limit(self, target, zone):
        """`get_zones` shows Z2 up to 147 and Z3 from 148."""
        ctx = StepZoneContext(sport="Run", lthr=169, hr_zones=[130, 147, 155, 165, 185])
        assert estimate_step_zone(WorkoutStepDTO(hr=target), ctx) == zone

    def test_fallback_z2_starts_at_85_pct(self):
        assert estimate_step_zone(WorkoutStepDTO(hr={"value": 85, "units": "%lthr"}), self.RUN) == 2

    @pytest.mark.parametrize("hr_zones", [None, HR_ZONES_7])
    def test_pct_lthr_equals_the_same_range_in_bpm(self, hr_zones):
        ctx = StepZoneContext(sport="Run", lthr=170, hr_zones=hr_zones)
        pct = WorkoutStepDTO(hr={"start": 85, "end": 89, "units": "%lthr"})
        bpm = WorkoutStepDTO(hr={"low": 144.5, "high": 151.3, "units": "bpm"})
        assert estimate_step_zone(pct, ctx) == estimate_step_zone(bpm, ctx) == 2

    @pytest.mark.parametrize(
        "target, zone",
        [
            ({"start": 85, "end": 89, "units": "%lthr"}, 2),
            ({"start": 92, "units": "%lthr"}, 3),
            ({"value": 92, "units": "%lthr"}, 3),
            ({"value": 85, "end": 93, "units": "%lthr"}, 2),  # old range, the end alone is Z3
            ({"target": "hr", "value": 92, "units": "%lthr"}, 3),
            ({"start": 75, "end": 80, "units": "%hr"}, 2),  # 147 bpm
            ({"value": 4, "units": "hr_zone"}, 4),
            ({"start": 2, "end": 3, "units": "hr_zone"}, 2),
            ({"start": 85, "end": 89, "units": "new_unit"}, None),
            ({"units": "%lthr"}, None),
        ],
    )
    def test_hr_target_forms_and_units(self, target, zone):
        assert estimate_step_zone(WorkoutStepDTO(hr=target), self.RUN) == zone

    @pytest.mark.parametrize(
        "target, zone",
        [
            ({"start": 65, "end": 78, "units": "%ftp"}, 2),
            ({"value": 95, "units": "%ftp"}, 4),
            ({"value": 70, "end": 78, "units": "%ftp"}, 2),  # old range, the end alone is Z3
            ({"value": 200, "units": "w"}, 3),
            ({"start": 120, "end": 190, "units": "w"}, 2),
            ({"value": 3, "units": "power_zone"}, 3),
            ({"value": 200, "units": "new_unit"}, None),
        ],
    )
    def test_power_target_forms_and_units(self, target, zone):
        assert estimate_step_zone(WorkoutStepDTO(power=target), self.RIDE) == zone

    @pytest.mark.parametrize(
        "step",
        [
            WorkoutStepDTO(hr={"value": 100, "units": "%lthr"}),
            WorkoutStepDTO(hr={"value": 95, "units": "%hr"}),
            WorkoutStepDTO(hr={"value": 180, "units": "bpm"}),
            WorkoutStepDTO(power={"value": 300, "units": "w"}),
        ],
    )
    def test_no_threshold_no_zone(self, step):
        assert estimate_step_zone(step, StepZoneContext(sport="Run")) is None

    def test_pace_only_and_no_target_are_z2(self):
        assert estimate_step_zone(WorkoutStepDTO(pace={"value": 120, "units": "%pace"}), self.RUN) == 2
        assert estimate_step_zone(WorkoutStepDTO(text="Rest"), self.RUN) == 2

    def test_workout_max_zone(self):
        steps = parse_humango_description(BIKE_DESCRIPTION)
        max_z = estimate_workout_max_zone(steps, self.RIDE)
        assert max_z >= 2  # warmup is Z2, intervals Z2-Z3

    def test_context_from_settings(self):
        row = SimpleNamespace(lthr=170, max_hr=190, ftp=250, hr_zones=HR_ZONES_7)
        assert StepZoneContext.from_settings("Run", row) == StepZoneContext("Run", 170, 190, 250, HR_ZONES_7)
        assert StepZoneContext.from_settings("Other", None) == StepZoneContext(sport="Other")


class TestStepsForAdaptationCheck:
    HARD = {"hr": {"units": "%lthr", "start": 95, "end": 99}}
    EASY = {"hr": {"units": "%lthr", "start": 70, "end": 80}}

    def test_workout_doc_without_humango_text(self):
        steps = steps_for_adaptation_check(None, {"steps": [self.EASY, self.HARD]})
        assert [s.hr for s in steps] == [self.EASY["hr"], self.HARD["hr"]]

    def test_workout_doc_wins_over_the_text(self):
        steps = steps_for_adaptation_check(BIKE_DESCRIPTION, {"steps": [self.EASY]})
        assert [s.hr for s in steps] == [self.EASY["hr"]]

    @pytest.mark.parametrize("workout_doc", [None, {}, {"steps": []}])
    def test_humango_text_without_steps(self, workout_doc):
        assert steps_for_adaptation_check(BIKE_DESCRIPTION, workout_doc) == parse_humango_description(BIKE_DESCRIPTION)

    def test_nested_repeat_group_is_counted(self):
        steps = steps_for_adaptation_check("", {"steps": [self.EASY, {"reps": 4, "steps": [self.HARD, self.EASY]}]})
        assert estimate_workout_max_zone(steps, StepZoneContext(sport="Run", lthr=170)) == 4

    def test_step_with_duration_and_distance(self):
        steps = steps_for_adaptation_check("", {"steps": [{**self.HARD, "duration": 300, "distance": 1000}]})
        assert steps[0].hr == self.HARD["hr"]

    @pytest.mark.parametrize("raw", [["text"], [{"hr": "Z2"}], 5])
    def test_invalid_steps_are_skipped(self, raw):
        with patch("data.workout_adapter.logger.warning") as mock_warning:
            assert steps_for_adaptation_check(BIKE_DESCRIPTION, {"steps": raw}) == []
        mock_warning.assert_called_once()


# ---------------------------------------------------------------------------
# Constraint computation tests
# ---------------------------------------------------------------------------


class TestComputeConstraints:
    def _recovery(self, score, category):
        return RecoveryScoreDTO(score=score, category=category, recommendation="")

    def test_excellent_green_no_constraints(self):
        z, f = compute_constraints(self._recovery(90, "excellent"), "green", tsb=5)
        assert z == 5
        assert f == 1.0

    def test_good_green_no_constraints(self):
        z, f = compute_constraints(self._recovery(75, "good"), "green", tsb=0)
        assert z == 5
        assert f == 1.0

    def test_good_yellow_capped(self):
        z, f = compute_constraints(self._recovery(75, "good"), "yellow", tsb=0)
        assert z <= 3
        assert f <= 0.90

    def test_moderate_capped_z2(self):
        z, f = compute_constraints(self._recovery(55, "moderate"), "green", tsb=-5)
        assert z <= 2
        assert f <= 0.85

    def test_low_recovery_capped(self):
        z, f = compute_constraints(self._recovery(30, "low"), "red", tsb=-10)
        assert z <= 2
        assert f <= 0.75

    def test_tsb_override(self):
        # 5-band model: Z2-cap fires only in the `risk` zone (TSB < -30).
        # TSB = -35 is strictly below the boundary; -30 itself would map to
        # `optimal` and skip the cap.
        z, f = compute_constraints(self._recovery(85, "excellent"), "green", tsb=-35)
        assert z <= 2  # TSB < -30 caps at Z2

    def test_ra_decline_additional_reduction(self):
        z, f = compute_constraints(self._recovery(75, "good"), "green", tsb=0, ra=-8)
        assert z < 5 or f < 1.0


# ---------------------------------------------------------------------------
# Adaptation tests
# ---------------------------------------------------------------------------


class TestNeedsAdaptation:
    RIDE = StepZoneContext(sport="Ride", ftp=233)
    RUN = StepZoneContext(sport="Run", lthr=170)

    def test_z3_workout_needs_adaptation_at_z2_cap(self):
        steps = [
            WorkoutStepDTO(text="Interval", duration=600, power={"low": 200, "high": 220, "units": "watts"}),
        ]
        assert needs_adaptation(steps, 2, self.RIDE)

    def test_z2_workout_ok_at_z2_cap(self):
        steps = [
            WorkoutStepDTO(text="Easy", duration=1800, power={"low": 116, "high": 151, "units": "watts"}),
        ]
        assert not needs_adaptation(steps, 2, self.RIDE)

    def test_limit_5_means_no_limit(self):
        steps = [WorkoutStepDTO(hr={"value": 110, "units": "%lthr"})]
        assert estimate_workout_max_zone(steps, self.RUN) == 7
        assert not needs_adaptation(steps, 5, self.RUN)
        assert needs_adaptation(steps, 3, self.RUN)

    def test_no_threshold_no_warning(self):
        steps = [WorkoutStepDTO(hr={"low": 136, "high": 150, "units": "bpm"})]
        assert not needs_adaptation(steps, 2, StepZoneContext(sport="Other"))


# ---------------------------------------------------------------------------
# HumanGo enrichment (docs/HUMANGO_ENRICHMENT_SPEC.md)
# ---------------------------------------------------------------------------


class TestIsHumangoEvent:
    """Detection guard — must accept only HumanGo events with parseable
    structure and no existing steps."""

    def test_accepts_humango_description_with_structure(self):
        assert is_humango_event(BIKE_DESCRIPTION, None) is True

    def test_accepts_humango_with_empty_workout_doc(self):
        assert is_humango_event(BIKE_DESCRIPTION, {}) is True
        assert is_humango_event(BIKE_DESCRIPTION, {"steps": []}) is True

    def test_rejects_non_humango_description(self):
        # Generic description without HumanGo signature.
        assert is_humango_event("Easy 30 min Z2 run", None) is False

    def test_rejects_humango_rest_day_no_structure(self):
        # HumanGo «rest day» — has View link but no separator.
        assert is_humango_event("View on HumanGo: https://app.humango.ai/...\n\nRest day", None) is False

    def test_rejects_event_already_enriched(self):
        # Idempotency: we (or anyone) already wrote steps.
        wd = {"steps": [{"duration": 300, "hr": {"units": "%lthr", "start": 70, "end": 80}}]}
        assert is_humango_event(BIKE_DESCRIPTION, wd) is False

    def test_rejects_empty_description(self):
        assert is_humango_event(None, None) is False
        assert is_humango_event("", None) is False

    def test_accepts_aug2026_signature_casing(self):
        # HumanGo changed «View on HumanGo» → «View on HumanGO» in Aug 2026;
        # detection must be case-insensitive.
        assert is_humango_event(RUN_DESCRIPTION_AUG2026, None) is True


def _thresholds(**kwargs) -> AthleteThresholdsDTO:
    """Build an AthleteThresholdsDTO with override kwargs."""
    return AthleteThresholdsDTO(**kwargs)


class TestHumangoToIntervalsStepsRoundTrip:
    """Round-trip math: ``%X × threshold ≈ HumanGo's original absolute`` (±1
    unit rounding). Watches see the original HumanGo corridor verbatim."""

    def test_run_hr_round_trip(self):
        run_desc = (
            "View on HumanGo: https://app.humango.ai/myday?date=2026-05-14\n\n"
            "==============================\n\n"
            "warmup\n\nduration: 10 min\n\nheart rate:\n\nlow: 130 bpm\n\nhigh: 150 bpm\n\n"
            "==============================\n"
        )
        thresholds = _thresholds(lthr_run=160)
        steps = humango_to_intervals_steps(run_desc, "Run", thresholds)
        assert steps and len(steps) == 1

        hr = steps[0].hr
        assert hr["units"] == "%lthr"
        # Round-trip: pct × LTHR ≈ original bpm
        assert abs(round(hr["start"] * 160 / 100) - 130) <= 1
        assert abs(round(hr["end"] * 160 / 100) - 150) <= 1

    def test_ride_power_round_trip(self):
        # First step from the production BIKE_DESCRIPTION fixture.
        thresholds = _thresholds(ftp=200)
        steps = humango_to_intervals_steps(BIKE_DESCRIPTION, "Ride", thresholds)
        assert steps

        warmup = steps[0]
        assert warmup.power and warmup.power["units"] == "%ftp"
        # HumanGo warmup: 116-151 W against FTP=200
        assert abs(round(warmup.power["start"] * 200 / 100) - 116) <= 1
        assert abs(round(warmup.power["end"] * 200 / 100) - 151) <= 1

    def test_run_pace_round_trip(self):
        """HumanGo Run with pace-per-km targets (verified empirically 2026-05-16
        on event 109976490 — caused target-less push before the fix)."""
        run_desc = (
            "View on HumanGo: https://app.humango.ai/myday?date=2026-05-16\n\n"
            "==============================\n\n"
            "warmup\n\nduration: 5 min\n\npace:\n\nlow: 8:11 per km\n\nhigh: 6:33 per km\n\n"
            "==============================\n\n"
            "interval\n\nduration: 15 min\n\npace:\n\nlow: 6:33 per km\n\nhigh: 5:46 per km\n\n"
            "==============================\n\n"
            "cooldown\n\nduration: 5 min\n\npace:\n\nlow: 8:11 per km\n\nhigh: 6:33 per km\n\n"
            "==============================\n"
        )
        # threshold_pace_run = 5:30/km = 330 sec/km
        thresholds = _thresholds(threshold_pace_run=330.0)
        steps = humango_to_intervals_steps(run_desc, "Run", thresholds)
        assert steps and len(steps) == 3

        interval = steps[1]
        assert interval.pace and interval.pace["units"] == "%pace"
        # HumanGo: low=6:33 (393s/km), high=5:46 (346s/km). Threshold=330s/km.
        # %pace = threshold/target × 100 (velocity ratio).
        assert abs(round(330 / interval.pace["start"] * 100) - 393) <= 1
        assert abs(round(330 / interval.pace["end"] * 100) - 346) <= 1
        assert interval.pace["start"] < interval.pace["end"]  # slower < faster

    def test_run_pace_only_description_with_hr_only_threshold_returns_none(self):
        """Fail-closed: athlete has LTHR but no threshold_pace_run, HumanGo
        emits pace-only Run blocks → cold-start guard passes (LTHR > 0) but
        each step's pace converter fails (no threshold) → step emitted with
        all-null targets. Without the post-build guard, those would be pushed
        and lock out future re-enrichment via `is_humango_event` idempotency.

        Symmetric case (pace threshold only, HR-only description) is the
        same failure mode — covered by the second assertion below.
        """
        run_pace_desc = (
            "==============================\n\n"
            "interval\n\nduration: 10 min\n\npace:\n\nlow: 6:33 per km\n\nhigh: 5:46 per km\n\n"
            "==============================\n"
        )
        # LTHR set, pace threshold absent → must return None, not target-less steps.
        assert humango_to_intervals_steps(run_pace_desc, "Run", _thresholds(lthr_run=160)) is None

        # Symmetric: pace threshold set, HR-only description → also None.
        run_hr_desc = (
            "==============================\n\n"
            "interval\n\nduration: 10 min\n\nheart rate:\n\nlow: 130 bpm\n\nhigh: 150 bpm\n\n"
            "==============================\n"
        )
        assert humango_to_intervals_steps(run_hr_desc, "Run", _thresholds(threshold_pace_run=330.0)) is None

    def test_run_pace_cold_start_returns_none(self):
        """Run with pace targets but missing threshold_pace_run → skip entirely.

        Previously cold-start only checked lthr_run, so a pace-only run with
        threshold_pace=None silently produced target-less steps. After the
        fix, the guard accepts either threshold; absence of BOTH skips.
        """
        run_desc = (
            "==============================\n\n"
            "interval\n\nduration: 10 min\n\npace:\n\nlow: 6:33 per km\n\nhigh: 5:46 per km\n\n"
            "==============================\n"
        )
        # Neither LTHR nor threshold_pace_run set → cold-start skip.
        assert humango_to_intervals_steps(run_desc, "Run", _thresholds()) is None
        # With ONLY threshold_pace_run → must work.
        steps = humango_to_intervals_steps(run_desc, "Run", _thresholds(threshold_pace_run=330.0))
        assert steps and steps[0].pace and steps[0].pace["units"] == "%pace"

    def test_swim_pace_round_trip(self):
        # CSS = 110 sec/100m (slower than HumanGo's «low»).
        thresholds = _thresholds(css=110.0)
        steps = humango_to_intervals_steps(SWIM_DESCRIPTION, "Swim", thresholds)
        assert steps

        # Drill down to the inner warmup (HumanGo wraps in a repeat group).
        first = steps[0]
        warmup = first.steps[0] if first.reps else first
        assert warmup.pace and warmup.pace["units"] == "%pace"

        # HumanGo: low=2:55 (175s), high=2:39 (159s). CSS=110s.
        # %pace is velocity ratio: start = css/low_sec, end = css/high_sec.
        # Round-trip: css/pct × 100 ≈ original sec.
        assert abs(round(110 / warmup.pace["start"] * 100) - 175) <= 1
        assert abs(round(110 / warmup.pace["end"] * 100) - 159) <= 1
        # Velocity corridor: start < end (slower < faster).
        assert warmup.pace["start"] < warmup.pace["end"]


class TestHumangoToIntervalsStepsColdStart:
    """Cold-start fallback — return ``None`` so caller skips the enrichment push."""

    def test_run_missing_lthr_returns_none(self):
        run_desc = (
            "View on HumanGo: https://app.humango.ai/...\n\n"
            "==============================\n\nwarmup\n\nduration: 10 min\n\n"
            "heart rate:\n\nlow: 130 bpm\n\nhigh: 150 bpm\n\n=========================\n"
        )
        assert humango_to_intervals_steps(run_desc, "Run", _thresholds()) is None

    def test_ride_missing_ftp_and_lthr_returns_none(self):
        # Ride needs at least one of {ftp, lthr_bike}.
        assert humango_to_intervals_steps(BIKE_DESCRIPTION, "Ride", _thresholds()) is None

    def test_ride_with_only_lthr_works_for_hr_steps(self):
        # Some HumanGo rides emit HR not power — LTHR is enough.
        ride_hr_desc = (
            "View on HumanGo: https://app.humango.ai/...\n\n"
            "==============================\n\nwarmup\n\nduration: 5 min\n\n"
            "heart rate:\n\nlow: 110 bpm\n\nhigh: 135 bpm\n\n=========================\n"
        )
        steps = humango_to_intervals_steps(ride_hr_desc, "Ride", _thresholds(lthr_bike=150))
        assert steps and steps[0].hr and steps[0].hr["units"] == "%lthr"

    def test_swim_missing_css_returns_none(self):
        assert humango_to_intervals_steps(SWIM_DESCRIPTION, "Swim", _thresholds()) is None

    def test_unsupported_sport_returns_none(self):
        assert humango_to_intervals_steps(BIKE_DESCRIPTION, "WeightTraining", _thresholds(ftp=200)) is None
        assert humango_to_intervals_steps(BIKE_DESCRIPTION, "Other", _thresholds(ftp=200)) is None

    def test_zero_threshold_treated_as_missing(self):
        """A corrupted DB row with ``ftp=0`` must not divide-by-zero — same skip path."""
        assert humango_to_intervals_steps(BIKE_DESCRIPTION, "Ride", _thresholds(ftp=0)) is None


class TestHumangoToIntervalsStepsEdgeCases:
    """Edge cases the actor-side `is_humango_event` gate normally filters out,
    but the converter must remain defensive in case it's invoked directly."""

    def test_description_without_separators_returns_none(self):
        """Defense-in-depth: if ``is_humango_event`` is bypassed and a flat-text
        description reaches the converter, it must return ``None`` (no steps
        to push) — not an empty list that the caller might still try to push."""
        desc = "View on HumanGo: https://app.humango.ai/...\n\nRest day — no workout planned."
        result = humango_to_intervals_steps(desc, "Run", _thresholds(lthr_run=160))
        assert result is None

    def test_leading_trailing_whitespace_tolerated(self):
        """Padded description should parse the same as the unpadded version —
        ``_split_into_blocks`` already ``.strip()``s each block."""
        desc = (
            "   \n\n"
            "View on HumanGo: https://app.humango.ai/...\n\n"
            "==============================\n\n"
            "warmup\n\nduration: 10 min\n\nheart rate:\n\nlow: 130 bpm\n\nhigh: 150 bpm\n\n"
            "==============================\n   \n\n"
        )
        steps = humango_to_intervals_steps(desc, "Run", _thresholds(lthr_run=160))
        assert steps and len(steps) == 1
        assert steps[0].text == "Warm-up"

    def test_sport_mismatch_returns_none(self):
        """A Ride-power-only block fed in as 'Run' produces zero targets per
        step (Run branch only looks at HR/pace). The post-build fail-closed
        guard then drops the whole workout to None instead of emitting
        target-less steps — pushing target-less would lock out future
        re-enrichment via `is_humango_event` idempotency.
        """
        ride_power_desc = (
            "View on HumanGo: https://app.humango.ai/...\n\n"
            "==============================\n\n"
            "warmup\n\nduration: 5 min\n\npower:\n\nlow: 100 W\n\nhigh: 130 W\n\n"
            "==============================\n"
        )
        # Run looks at HR + pace only — finds neither in a power-only block.
        # All steps target-less → fail-closed guard returns None.
        assert humango_to_intervals_steps(ride_power_desc, "Run", _thresholds(lthr_run=160)) is None


class TestHumangoToIntervalsStepsRepeatGroup:
    """HumanGo's ``repeat N times`` blocks must lift to ``WorkoutStepDTO(reps=N, steps=[…])``."""

    def test_bike_repeat_group_preserved(self):
        # BIKE_DESCRIPTION has «repeat 8 times» around interval+recovery.
        steps = humango_to_intervals_steps(BIKE_DESCRIPTION, "Ride", _thresholds(ftp=200))
        assert steps
        repeat_step = next((s for s in steps if s.reps), None)
        assert repeat_step is not None
        assert repeat_step.reps == 8
        assert repeat_step.steps and len(repeat_step.steps) >= 2  # interval + recovery
        # Inner steps carry corridor schema, not legacy `value/low/high`.
        for sub in repeat_step.steps:
            target = sub.hr or sub.power or sub.pace
            if target:
                assert "start" in target and "end" in target
                assert "value" not in target  # explicit guard against schema regression

    def test_single_rep_group_flattens(self):
        """HumanGo occasionally wraps a single interval+recovery pair in
        ``repeat 1 times`` — that adds no value in the UI / watch view, so
        the converter must inline the sub-steps as plain sequential entries
        rather than emitting a ``1x`` repeat group."""
        desc = (
            "View on HumanGo: https://app.humango.ai/...\n\n"
            "==============================\n\n"
            "warmup\n\nduration: 5 min\n\npower:\n\nlow: 100 W\n\nhigh: 130 W\n\n"
            "==============================\n\n"
            "======= repeat 1 times =====\n\n"
            "==============================\n\n"
            "interval\n\nduration: 8 min\n\npower:\n\nlow: 120 W\n\nhigh: 150 W\n\n"
            "==============================\n\n"
            "recovery\n\nduration: 2 min\n\npower:\n\nlow: 80 W\n\nhigh: 100 W\n\n"
            "==============================\n\n"
            "cooldown\n\nduration: 5 min\n\npower:\n\nlow: 80 W\n\nhigh: 100 W\n\n"
        )
        steps = humango_to_intervals_steps(desc, "Ride", _thresholds(ftp=200))
        assert steps

        # No step in the top-level list should be a repeat group: the
        # single-rep one must have been flattened, and the rest are plain.
        assert all(
            s.reps is None for s in steps
        ), f"expected no repeat groups (single-rep should flatten), got reps={[s.reps for s in steps]}"
        # Sequence: warmup, interval (flattened), recovery (flattened), cooldown
        assert [s.text for s in steps] == ["Warm-up", "Interval", "Recovery", "Cool-down"]

    def test_active_recovery_bridge_not_swallowed_into_repeat(self):
        """Regression: HumanGo Threshold-25s swim sessions emit an «active
        recovery» interval as the BRIDGE between two repeat groups (e.g. a
        200m PB pull-buoy easy effort between two 10× 25m threshold sets).
        Pre-fix the parser greedily folded the bridge into the prior repeat
        and multiplied it 10× — overcounting workout distance by 1800m
        (2.06×). Mirrors event 112634380 (user 1, 2026-05-31 Swim
        «Threshold 25s-2»).
        """
        desc = (
            "View on HumanGo: https://app.humango.ai/...\n\n"
            "total distance: 1700 meters\n\n"
            "==============================\n\n"
            "warmup\n\ndistance: 200 meters\n\n"
            "pace:\n\nlow: 4:18 per 100 meters\n\nhigh: 2:36 per 100 meters\n\n"
            "==============================\n\n"
            "======= repeat 10 times =====\n\n"
            "==============================\n\n"
            "interval\n\ndistance: 25 meters\n\n"
            "pace:\n\nlow: 2:18 per 100 meters\n\nhigh: 2:11 per 100 meters\n\n"
            "==============================\n\n"
            "rest\n\nduration: 0 min 20 sec\n\n"
            "==============================\n\n"
            "interval\n\nPB (Pull Buoy) Active recovery\n\ndistance: 200 meters\n\n"
            "pace:\n\nlow: 2:42 per 100 meters\n\nhigh: 2:27 per 100 meters\n\n"
            "==============================\n\n"
            "rest\n\nduration: 0 min 40 sec\n\n"
            "==============================\n\n"
            "======= repeat 10 times =====\n\n"
            "==============================\n\n"
            "interval\n\ndistance: 25 meters\n\n"
            "pace:\n\nlow: 2:18 per 100 meters\n\nhigh: 2:11 per 100 meters\n\n"
            "==============================\n\n"
            "rest\n\nduration: 0 min 20 sec\n\n"
            "==============================\n\n"
            "cooldown\n\ndistance: 300 meters\n\n"
            "pace:\n\nlow: 3:22 per 100 meters\n\nhigh: 2:42 per 100 meters\n\n"
        )
        steps = humango_to_intervals_steps(desc, "Swim", _thresholds(css=140.0))
        assert steps

        repeats = [s for s in steps if s.reps == 10]
        assert len(repeats) == 2, f"expected 2 repeat-10 groups, got {[s.reps for s in steps]}"

        # Each repeat body must hold ONLY interval (25m) + rest (20s) — not
        # the 200m bridge nor the 40s long rest.
        for rep in repeats:
            assert [sub.text for sub in rep.steps] == ["Interval", "Rest"], rep.steps
            assert rep.steps[0].distance == 25
            assert rep.steps[1].duration == 20

        # The 200m bridge interval and the 40s rest after it live at the
        # outer level, not multiplied by 10.
        bridge = [s for s in steps if s.text == "Interval" and s.distance == 200]
        assert len(bridge) == 1, [(s.text, s.distance) for s in steps]
        outer_long_rests = [s for s in steps if s.text == "Rest" and s.duration == 40]
        assert len(outer_long_rests) == 1, [(s.text, s.duration) for s in steps]

        # Final assembly: WU 200 + 10×25 + 200 bridge + 10×25 + CD 300 = 1200m
        # (minimal fixture omits the 6×50 + 4×50 build sets from the real
        # event for brevity — full production payload sums to 1700m, see
        # SPEC §7 row «Active-recovery bridge»). Pre-fix this would have
        # multiplied the 200m bridge 10× and yielded ≥ 3000m.
        assert _sum_swim_distance(steps) == 1200

    def test_inter_set_rest_not_swallowed_into_repeat(self):
        """Regression: HumanGo swim sets often emit `interval + short rest +
        long rest` inside a `repeat N times` block, where the long Rest is
        actually the rest **between sets**, not part of the repeat body.
        Pre-fix parser multiplied that long Rest by N, inflating duration.
        Mirrors event 111913346 (user 1, 2026-05-24) which leaked ~9 min.
        """
        desc = (
            "View on HumanGo: https://app.humango.ai/...\n\n"
            "==============================\n\n"
            "======= repeat 4 times =====\n\n"
            "==============================\n\n"
            "interval\n\ndistance: 200 meters\n\n"
            "pace:\n\nlow: 2:00 per 100 meters\n\nhigh: 1:50 per 100 meters\n\n"
            "==============================\n\n"
            "rest\n\nduration: 0 min 15 sec\n\n"
            "==============================\n\n"
            "rest\n\nduration: 1 min 0 sec\n\n"
            "==============================\n\n"
            "======= repeat 4 times =====\n\n"
            "==============================\n\n"
            "interval\n\ndistance: 150 meters\n\n"
            "pace:\n\nlow: 2:00 per 100 meters\n\nhigh: 1:50 per 100 meters\n\n"
            "==============================\n\n"
            "rest\n\nduration: 0 min 15 sec\n\n"
            "==============================\n\n"
            "rest\n\nduration: 1 min 0 sec\n\n"
        )
        steps = humango_to_intervals_steps(desc, "Swim", _thresholds(css=110.0))
        assert steps

        # Two repeat groups + two outer Rests between/after them.
        repeats = [s for s in steps if s.reps == 4]
        assert len(repeats) == 2, f"expected 2 repeat-4 groups, got {[s.reps for s in steps]}"
        # Each repeat body holds Interval + short Rest only — the long Rest
        # must NOT have been absorbed.
        for rep in repeats:
            assert [sub.text for sub in rep.steps] == ["Interval", "Rest"], rep.steps
            assert rep.steps[1].duration == 15  # short rest stays inside

        # The long Rest blocks live at the outer level (not multiplied by 4).
        outer_long_rests = [s for s in steps if s.text == "Rest" and s.duration == 60]
        assert len(outer_long_rests) == 2, [(s.text, s.duration) for s in steps]

    def test_active_recovery_in_run_workout_stays_in_repeat(self):
        """Sport-scope guard: the bridge heuristic is Swim-only (per Copilot
        review on PR #425). A distance-based Run repeat like `400m hard +
        200m active recovery` is a legitimate inner-rep composition — the
        recovery 200m belongs INSIDE the repeat, not de-scoped to outer
        level. Symmetric coverage for Ride.
        """
        desc = (
            "View on HumanGo: https://app.humango.ai/...\n\n"
            "==============================\n\n"
            "======= repeat 5 times =====\n\n"
            "==============================\n\n"
            "interval\n\ndistance: 400 meters\n\n"
            "pace:\n\nlow: 5:46 per km\n\nhigh: 5:15 per km\n\n"
            "==============================\n\n"
            "interval\n\nactive recovery jog\n\ndistance: 200 meters\n\n"
            "pace:\n\nlow: 7:00 per km\n\nhigh: 6:33 per km\n\n"
            "==============================\n\n"
            "cooldown\n\nduration: 5 min\n\n"
            "pace:\n\nlow: 7:00 per km\n\nhigh: 6:33 per km\n\n"
        )
        steps = humango_to_intervals_steps(desc, "Run", _thresholds(threshold_pace_run=330.0))
        assert steps
        repeat = next((s for s in steps if s.reps == 5), None)
        assert repeat is not None
        # Both intervals (hard 400m + active recovery 200m) stay INSIDE the
        # repeat — heuristic is Swim-only and must NOT have fired on Run.
        assert len(repeat.steps) == 2, [s.text for s in repeat.steps]
        assert repeat.steps[0].distance == 400
        assert repeat.steps[1].distance == 200

    def test_active_recovery_with_duration_stays_in_repeat(self):
        """Narrowing guard: the bridge heuristic requires `distance:` AND no
        `duration:`. A duration-driven interval that happens to mention
        «active recovery» in its prose is treated as a legit inner-rep step
        (e.g. a Ride workout where a coach annotates a 2min easy spin as
        «active recovery» inside a tabata-style repeat).
        """
        desc = (
            "View on HumanGo: https://app.humango.ai/...\n\n"
            "==============================\n\n"
            "======= repeat 3 times =====\n\n"
            "==============================\n\n"
            "interval\n\nduration: 1 min\n\n"
            "power:\n\nlow: 200 W\n\nhigh: 240 W\n\n"
            "==============================\n\n"
            "interval\n\nactive recovery spin\n\nduration: 2 min\n\n"
            "power:\n\nlow: 100 W\n\nhigh: 130 W\n\n"
            "==============================\n\n"
            "cooldown\n\nduration: 5 min\n\n"
            "power:\n\nlow: 80 W\n\nhigh: 100 W\n\n"
        )
        steps = humango_to_intervals_steps(desc, "Ride", _thresholds(ftp=200))
        assert steps
        repeat = next((s for s in steps if s.reps == 3), None)
        assert repeat is not None
        # Both intervals stay INSIDE — heuristic must NOT have fired on the
        # 2-min «active recovery» block because it's duration-based.
        assert len(repeat.steps) == 2, [s.text for s in repeat.steps]

    def test_active_recovery_as_first_sub_step_does_not_trigger(self):
        """Guard: `sub_steps` empty check means the heuristic never fires on
        the FIRST sub-step of a repeat. Protects the «active recovery is the
        legit opener of a repeat» edge case from being misclassified as a
        bridge — distance-based or not.
        """
        desc = (
            "View on HumanGo: https://app.humango.ai/...\n\n"
            "==============================\n\n"
            "======= repeat 3 times =====\n\n"
            "==============================\n\n"
            "interval\n\nactive recovery prep\n\ndistance: 100 meters\n\n"
            "pace:\n\nlow: 2:55 per 100 meters\n\nhigh: 2:39 per 100 meters\n\n"
            "==============================\n\n"
            "interval\n\ndistance: 50 meters\n\n"
            "pace:\n\nlow: 2:18 per 100 meters\n\nhigh: 2:11 per 100 meters\n\n"
            "==============================\n\n"
            "rest\n\nduration: 0 min 30 sec\n\n"
        )
        steps = humango_to_intervals_steps(desc, "Swim", _thresholds(css=140.0))
        assert steps
        repeat = next((s for s in steps if s.reps == 3), None)
        assert repeat is not None
        # All three blocks stay INSIDE — first sub-step is the «active
        # recovery» 100m, guard prevented it from breaking the repeat.
        assert len(repeat.steps) == 3, [s.text for s in repeat.steps]

    def test_multiple_bridges_each_terminates_its_repeat(self):
        """Multi-set workout: 3 repeat groups separated by 2 bridges. Each
        bridge must terminate ONLY its own repeat — outer loop then opens a
        new repeat group on the next marker."""
        desc = (
            "View on HumanGo: https://app.humango.ai/...\n\n"
            "==============================\n\n"
            "======= repeat 5 times =====\n\n"
            "==============================\n\n"
            "interval\n\ndistance: 50 meters\n\n"
            "pace:\n\nlow: 2:18 per 100 meters\n\nhigh: 2:11 per 100 meters\n\n"
            "==============================\n\n"
            "rest\n\nduration: 0 min 20 sec\n\n"
            "==============================\n\n"
            "interval\n\nactive recovery\n\ndistance: 100 meters\n\n"
            "pace:\n\nlow: 2:55 per 100 meters\n\nhigh: 2:39 per 100 meters\n\n"
            "==============================\n\n"
            "======= repeat 5 times =====\n\n"
            "==============================\n\n"
            "interval\n\ndistance: 50 meters\n\n"
            "pace:\n\nlow: 2:18 per 100 meters\n\nhigh: 2:11 per 100 meters\n\n"
            "==============================\n\n"
            "rest\n\nduration: 0 min 20 sec\n\n"
            "==============================\n\n"
            "interval\n\nactive recovery\n\ndistance: 100 meters\n\n"
            "pace:\n\nlow: 2:55 per 100 meters\n\nhigh: 2:39 per 100 meters\n\n"
            "==============================\n\n"
            "======= repeat 5 times =====\n\n"
            "==============================\n\n"
            "interval\n\ndistance: 50 meters\n\n"
            "pace:\n\nlow: 2:18 per 100 meters\n\nhigh: 2:11 per 100 meters\n\n"
            "==============================\n\n"
            "rest\n\nduration: 0 min 20 sec\n\n"
        )
        steps = humango_to_intervals_steps(desc, "Swim", _thresholds(css=140.0))
        assert steps

        repeats = [s for s in steps if s.reps == 5]
        assert len(repeats) == 3, f"expected 3 repeat-5 groups, got {[s.reps for s in steps]}"

        # Each repeat must contain only (Interval 50m + Rest 20s).
        for rep in repeats:
            assert [sub.text for sub in rep.steps] == ["Interval", "Rest"], rep.steps
            assert rep.steps[0].distance == 50

        # Two 100m bridges at the outer level.
        bridges = [s for s in steps if s.text == "Interval" and s.distance == 100]
        assert len(bridges) == 2, [(s.text, s.distance) for s in steps]

    def test_swim_without_total_distance_header_no_warning(self):
        """Defensive: HumanGo descriptions without a `total distance: N` header
        must still enrich cleanly. Sanity log skips silently (no divide-by-
        None, no false warning).
        """
        desc = (
            "View on HumanGo: https://app.humango.ai/...\n\n"
            "==============================\n\n"
            "warmup\n\ndistance: 100 meters\n\n"
            "pace:\n\nlow: 2:55 per 100 meters\n\nhigh: 2:39 per 100 meters\n\n"
            "==============================\n\n"
            "cooldown\n\ndistance: 100 meters\n\n"
            "pace:\n\nlow: 2:55 per 100 meters\n\nhigh: 2:39 per 100 meters\n\n"
        )
        with patch("data.workout_adapter.logger.warning") as mock_warning:
            steps = humango_to_intervals_steps(desc, "Swim", _thresholds(css=140.0))
        assert steps and len(steps) == 2
        # No «exceeds announced» warning fired because announced header is absent.
        assert not any(
            "exceeds announced" in (call.args[0] if call.args else "") for call in mock_warning.call_args_list
        )

    def test_swim_overshoot_warning_fires(self):
        """Sanity log: if the parsed structure (somehow) overshoots HumanGo's
        announced total by >20%, a WARNING surfaces in logs so drift is
        visible even if the bridge heuristic doesn't catch the pattern.
        Constructed by under-reporting `total distance` in the description
        relative to a structure that has zero «active recovery» annotation
        (so the heuristic doesn't trigger).

        We patch ``logger.warning`` directly instead of using ``caplog`` —
        the latter silently drops records in some class-scoped pytest
        contexts here (root cause unknown; smoke tests in the same dir
        capture cleanly). Mock-based assertion is robust regardless.
        """
        # 4× (200m + rest) = 800m parsed, but announce 500m → +60% overshoot.
        desc = (
            "View on HumanGo: https://app.humango.ai/...\n\n"
            "total distance: 500 meters\n\n"
            "==============================\n\n"
            "======= repeat 4 times =====\n\n"
            "==============================\n\n"
            "interval\n\ndistance: 200 meters\n\n"
            "pace:\n\nlow: 2:18 per 100 meters\n\nhigh: 2:11 per 100 meters\n\n"
            "==============================\n\n"
            "rest\n\nduration: 0 min 20 sec\n\n"
        )
        with patch("data.workout_adapter.logger.warning") as mock_warning:
            steps = humango_to_intervals_steps(desc, "Swim", _thresholds(css=140.0))
        assert steps
        assert mock_warning.called
        call_msg = mock_warning.call_args.args[0]
        assert "exceeds announced" in call_msg, call_msg

    def test_shrink_reconciles_tempo_pb3_pattern(self):
        """Distance reconciliation: «Tempo PB-3» pattern (event 112656655, user 1,
        2026-06-07) where TWO repeat groups each greedily collect post-repeat
        standalone blocks. Greedy parse: 3400m. Announced: 2300m. Both
        repeats need shrinking — `2x` from 8 sub-steps → 2 (drops 6 to
        outer), `3x` from 4 sub-steps → 2 (drops 2 to outer). Final parsed
        total must match announced within 20% tolerance.
        """
        desc = (
            "sport: swimming\n\n"
            "total distance: 2300 meters\n\n"
            "View on HumanGo: https://app.humango.ai/...\n\n"
            # repeat 2x (warmup set) — greedy will eat 4 warmups + 4 rests
            "==============================\n\n"
            "======= repeat 2 times =====\n\n"
            "==============================\n\n"
            "warmup\n\ndistance: 100 meters\n\n"
            "pace:\n\nlow: 2:42 per 100 meters\n\nhigh: 2:27 per 100 meters\n\n"
            "==============================\n\n"
            "rest\n\nduration: 0 min 10 sec\n\n"
            "==============================\n\n"
            "warmup\n\nstroke choice\n\ndistance: 100 meters\n\n"
            "pace:\n\nlow: 2:42 per 100 meters\n\nhigh: 2:27 per 100 meters\n\n"
            "==============================\n\n"
            "rest\n\nduration: 0 min 10 sec\n\n"
            "==============================\n\n"
            "warmup\n\ndrill choice\n\ndistance: 100 meters\n\n"
            "pace:\n\nlow: 2:42 per 100 meters\n\nhigh: 2:27 per 100 meters\n\n"
            "==============================\n\n"
            "rest\n\nduration: 0 min 10 sec\n\n"
            "==============================\n\n"
            "warmup\n\nalternate drill\n\ndistance: 100 meters\n\n"
            "pace:\n\nlow: 2:42 per 100 meters\n\nhigh: 2:27 per 100 meters\n\n"
            "==============================\n\n"
            "rest\n\nduration: 0 min 10 sec\n\n"
            "==============================\n\n"
            # repeat 3x (main set) — greedy will eat 2 intervals + 2 rests
            "======= repeat 3 times =====\n\n"
            "==============================\n\n"
            "interval\n\ndistance: 400 meters\n\n"
            "pace:\n\nlow: 2:27 per 100 meters\n\nhigh: 2:18 per 100 meters\n\n"
            "==============================\n\n"
            "rest\n\nduration: 0 min 30 sec\n\n"
            "==============================\n\n"
            "interval\n\ndistance: 400 meters\n\n"
            "pace:\n\nlow: 2:18 per 100 meters\n\nhigh: 2:11 per 100 meters\n\n"
            "==============================\n\n"
            "rest\n\nduration: 0 min 45 sec\n\n"
            "==============================\n\n"
            "cooldown\n\ndistance: 200 meters\n\n"
            "pace:\n\nlow: 3:22 per 100 meters\n\nhigh: 2:42 per 100 meters\n\n"
        )
        steps = humango_to_intervals_steps(desc, "Swim", _thresholds(css=140.0))
        assert steps

        # Parsed distance must land within 20% of announced 2300m (the
        # shrink algorithm's tolerance).
        parsed = _sum_swim_distance(steps)
        assert abs(parsed - 2300) / 2300 <= 0.20, f"parsed={parsed}, announced=2300"

        # Both repeat groups must have shrunk to 2 sub-steps (interval+rest).
        repeats = [s for s in steps if s.reps]
        assert len(repeats) == 2, [s.reps for s in repeats]
        for rep in repeats:
            assert len(rep.steps) == 2, (rep.reps, [sub.text for sub in rep.steps])

        # Standalone warmups + standalone finisher interval must have surfaced
        # at outer level (lifted from inside the over-greedy repeats).
        outer_warmups = [s for s in steps if s.text == "Warm-up" and s.distance == 100]
        assert len(outer_warmups) == 3, [(s.text, s.distance) for s in steps]
        outer_finisher = [s for s in steps if s.text == "Interval" and s.distance == 400 and s.reps is None]
        assert len(outer_finisher) == 1, [(s.text, s.distance, s.reps) for s in steps]

    def test_shrink_leaves_legit_multi_block_repeat_alone(self):
        """No-regression: a legit 6-sub-step repeat (drill-style HumanGo
        sessions like 2026-05-29 Catch Work) where greedy parse matches
        announced total within tolerance must NOT be shrunk."""
        desc = (
            "sport: swimming\n\n"
            "total distance: 500 meters\n\n"
            "View on HumanGo: https://app.humango.ai/...\n\n"
            "==============================\n\n"
            "warmup\n\ndistance: 50 meters\n\n"
            "pace:\n\nlow: 3:00 per 100 meters\n\nhigh: 2:40 per 100 meters\n\n"
            "==============================\n\n"
            "======= repeat 2 times =====\n\n"
            "==============================\n\n"
            "interval\n\ndistance: 50 meters\n\n"
            "pace:\n\nlow: 2:30 per 100 meters\n\nhigh: 2:15 per 100 meters\n\n"
            "==============================\n\n"
            "rest\n\nduration: 0 min 5 sec\n\n"
            "==============================\n\n"
            "interval\n\nclosed fist drill\n\ndistance: 50 meters\n\n"
            "pace:\n\nlow: 3:00 per 100 meters\n\nhigh: 2:40 per 100 meters\n\n"
            "==============================\n\n"
            "rest\n\nduration: 0 min 5 sec\n\n"
            "==============================\n\n"
            "interval\n\ndistance: 50 meters\n\n"
            "pace:\n\nlow: 2:30 per 100 meters\n\nhigh: 2:15 per 100 meters\n\n"
            "==============================\n\n"
            "rest\n\nduration: 0 min 30 sec\n\n"
            "==============================\n\n"
            "cooldown\n\ndistance: 50 meters\n\n"
            "pace:\n\nlow: 3:00 per 100 meters\n\nhigh: 2:40 per 100 meters\n\n"
        )
        # 50 WU + 2× (3 intervals × 50 = 150m) + 50 CD = 400m parsed.
        # Announced 500m. Drift = 20% — at boundary, shrink shouldn't fire.
        steps = humango_to_intervals_steps(desc, "Swim", _thresholds(css=140.0))
        assert steps

        repeat = next((s for s in steps if s.reps == 2), None)
        assert repeat is not None
        # Greedy preserved all 6 sub-steps in the repeat (interval+rest×3).
        assert len(repeat.steps) == 6, [s.text for s in repeat.steps]

    def test_shrink_unable_to_reconcile_keeps_greedy_and_warns(self):
        """When shrink can't bring drift within tolerance (e.g. the
        overshoot is in the outer level, not a repeat), keep greedy and
        log warning instead of silently emitting a misleading shrink."""
        # All outer-level — no repeats to shrink. 4 × 200m = 800m, announced 300m.
        desc = (
            "sport: swimming\n\n"
            "total distance: 300 meters\n\n"
            "View on HumanGo: https://app.humango.ai/...\n\n"
            "==============================\n\n"
            "warmup\n\ndistance: 200 meters\n\n"
            "pace:\n\nlow: 2:55 per 100 meters\n\nhigh: 2:39 per 100 meters\n\n"
            "==============================\n\n"
            "interval\n\ndistance: 200 meters\n\n"
            "pace:\n\nlow: 2:30 per 100 meters\n\nhigh: 2:15 per 100 meters\n\n"
            "==============================\n\n"
            "interval\n\ndistance: 200 meters\n\n"
            "pace:\n\nlow: 2:30 per 100 meters\n\nhigh: 2:15 per 100 meters\n\n"
            "==============================\n\n"
            "cooldown\n\ndistance: 200 meters\n\n"
            "pace:\n\nlow: 2:55 per 100 meters\n\nhigh: 2:39 per 100 meters\n\n"
        )
        with patch("data.workout_adapter.logger.warning") as mock_warning:
            steps = humango_to_intervals_steps(desc, "Swim", _thresholds(css=140.0))
        assert steps
        # No repeats present → shrink can't apply → warning fires.
        assert mock_warning.called
        call_msg = mock_warning.call_args.args[0]
        assert "exceeds announced" in call_msg
        assert "no shrinkable repeat groups" in call_msg or "shrink could not reconcile" in call_msg

    def test_shrink_helper_returns_unchanged_when_within_tolerance(self):
        """Unit-level: `_humango_shrink_repeats_to_announced` is a no-op
        when drift already within tolerance, regardless of repeat shape."""
        steps = [
            WorkoutStepDTO(text="Warm-up", distance=100, pace={"units": "%pace", "start": 80, "end": 90}),
            WorkoutStepDTO(
                text="4x",
                reps=4,
                steps=[
                    WorkoutStepDTO(text="Interval", distance=100, pace={"units": "%pace", "start": 95, "end": 105}),
                    WorkoutStepDTO(text="Rest", duration=20),
                    WorkoutStepDTO(text="Interval", distance=50, pace={"units": "%pace", "start": 95, "end": 105}),
                    WorkoutStepDTO(text="Rest", duration=20),
                ],
            ),
            WorkoutStepDTO(text="Cool-down", distance=100, pace={"units": "%pace", "start": 70, "end": 85}),
        ]
        # Parsed = 100 + 4×(100+50) + 100 = 800. Announced = 800 → drift 0%.
        out, applied = _humango_shrink_repeats_to_announced(steps, announced=800)
        assert applied is False
        assert out is steps

    def test_shrink_skips_odd_length_repeat_bodies(self):
        """Pair-invariant guard: when a repeat has an odd number of sub-steps,
        shrinking would lift a partial pair (lone interval or lone rest) to
        outer level, breaking the [interval, rest] structural contract.
        The algorithm must skip such repeats entirely, even if they're the
        cause of overshoot. Caller will then log the «no shrinkable repeat
        groups» warning.

        Per Copilot review on PR #427.
        """
        # 3-sub-step repeat (interval + rest + interval) — odd length, must
        # not be shrunk. Construct an overshoot directly to bypass parsing.
        steps = [
            WorkoutStepDTO(
                text="4x",
                reps=4,
                steps=[
                    WorkoutStepDTO(text="Interval", distance=200, pace={"units": "%pace", "start": 95, "end": 105}),
                    WorkoutStepDTO(text="Rest", duration=20),
                    WorkoutStepDTO(text="Interval", distance=100, pace={"units": "%pace", "start": 80, "end": 90}),
                ],
            ),
        ]
        # Parsed = 4 × (200+100) = 1200. Announced = 500 → drift 140%.
        out, applied = _humango_shrink_repeats_to_announced(steps, announced=500)
        # Skipped odd-length repeat → no shrink applied even though drift > tolerance.
        assert applied is False
        assert out is steps

    def test_shrink_handles_km_units_in_announced(self):
        """`total distance: N km` path: announcer may use km instead of meters
        (BIKE_DESCRIPTION fixture uses km; Swim historically meters, but
        the parser is unit-agnostic). km → multiplied by 1000 internally.
        """
        # km input should be converted.
        desc_km = "sport: swimming\n\ntotal distance: 2.3 km\n\nView on HumanGo: x\n"
        assert _humango_announced_total_meters(desc_km) == 2300

        # Plain integer km too.
        desc_int_km = "sport: swimming\n\ntotal distance: 3 km\n\nView on HumanGo: x\n"
        assert _humango_announced_total_meters(desc_int_km) == 3000

        # Sanity: meter path unchanged.
        desc_m = "sport: swimming\n\ntotal distance: 1700 meters\n\nView on HumanGo: x\n"
        assert _humango_announced_total_meters(desc_m) == 1700


class TestHumangoAug2026Format:
    """Aug-2026 HumanGo export changes: «HumanGO» casing, per-step km
    distances, hour-based step durations (see RUN_DESCRIPTION_AUG2026)."""

    def test_run_km_distances_preserved_in_enrichment(self):
        thresholds = _thresholds(lthr_run=170)
        steps = humango_to_intervals_steps(RUN_DESCRIPTION_AUG2026, "Run", thresholds)
        assert steps and len(steps) == 3

        warmup, group, cooldown = steps
        assert warmup.text == "Warm-up" and warmup.duration == 900
        assert cooldown.text == "Cool-down" and cooldown.duration == 600
        # Intro `total distance: 6.12 km` must not leak into a step distance.
        assert warmup.distance is None
        assert cooldown.distance is None

        assert group.reps == 2 and len(group.steps) == 2
        interval, recovery = group.steps
        assert interval.distance == 1000
        assert recovery.distance == 500

        # Round-trip: %lthr × LTHR ≈ HumanGo's original bpm corridor.
        assert abs(round(interval.hr["start"] * 170 / 100) - 155) <= 1
        assert abs(round(interval.hr["end"] * 170 / 100) - 162) <= 1

    def test_run_km_distances_in_legacy_parser(self):
        steps = parse_humango_description(RUN_DESCRIPTION_AUG2026)
        assert len(steps) == 3
        group = steps[1]
        assert group.reps == 2
        # Legacy parser folds distance into estimated duration (distance // 2).
        assert group.steps[0].duration == 500

    def test_step_duration_with_hours(self):
        # Long-ride main block (production event 129162167): `2 hr 50 min`.
        desc = (
            "View on HumanGO: https://app.humango.ai/myday?date=2026-08-22\n\n"
            "==============================\n\n"
            "interval\n\nduration: 2 hr 50 min \n\npower:\n\nlow: 101 W\n\nhigh: 126 W\n\n"
            "==============================\n\n"
            "cooldown\n\nduration: 10 min \n\npower:\n\nlow: 101 W\n\nhigh: 126 W\n"
        )
        thresholds = _thresholds(ftp=200)
        steps = humango_to_intervals_steps(desc, "Ride", thresholds)
        assert steps and len(steps) == 2
        assert steps[0].duration == 2 * 3600 + 50 * 60
        assert steps[1].duration == 600

    def test_hrs_plural_duration(self):
        # Defensive: plural `hrs` must not swallow the minutes group.
        assert _step_duration_seconds("duration: 2 hrs 5 min") == 7500
        assert _step_duration_seconds("duration: 1 hr") == 3600

    def test_header_total_lines_do_not_leak_into_steps(self):
        # `total distance:` / `total duration:` are workout headers, not step
        # fields — the line-start anchor must reject them even inside a block.
        block = "interval\ntotal distance: 22.32 km\ntotal duration: 50 min"
        assert _step_distance_meters(block) == 0
        assert _step_duration_seconds(block) == 0

    def test_unrecognized_distance_unit_logs_drift_canary(self):
        # Next silent format drift must be visible in logs, not a quiet zero.
        with patch("data.workout_adapter.logger") as mock_logger:
            assert _step_distance_meters("distance: 100 metres") == 0
        assert mock_logger.warning.called
        # Recognized units stay silent.
        with patch("data.workout_adapter.logger") as mock_logger:
            assert _step_distance_meters("distance: 100 meters") == 100
        assert not mock_logger.warning.called

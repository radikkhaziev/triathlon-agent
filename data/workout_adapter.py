"""Workout adaptation engine (ATP Phase 2).

Parses HumanGo workout descriptions, evaluates adaptation constraints,
and produces modified PlannedWorkout for Intervals.icu.
"""

import logging
import math
import re
from dataclasses import dataclass

from data.db import AthleteSettings, AthleteThresholdsDTO
from data.intervals.dto import RecoveryScoreDTO, WorkoutStepDTO
from data.utils import FALLBACK_BIKE_HR_ZONES, FRIEL_RUN_HR_ZONES

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Parser: HumanGo description → WorkoutStep list
# ---------------------------------------------------------------------------

_SEPARATOR = re.compile(r"={10,}")
_REPEAT = re.compile(r"repeat\s+(\d+)\s+times", re.IGNORECASE)
# Long-ride main blocks carry hours (`duration: 2 hr 50 min`, Aug-2026 format).
# Anchored to line start so the workout-header `total duration:` never matches
# (the intro block is dropped only by the step-type gate, not by the splitter).
_DURATION_FULL = re.compile(
    r"(?m)^\s*duration:\s*(?:(\d+)\s*hrs?)?(?:\s*(\d+)\s*min)?(?:\s*(\d+)\s*sec)?", re.IGNORECASE
)
# Run/Ride steps switched to km (`distance: 1.00 km`) in Aug 2026; Swim keeps meters.
# Anchored to line start so the workout-header `total distance:` never matches.
_DISTANCE = re.compile(r"(?m)^\s*distance:\s*([\d.]+)\s*(km|meters?)\b", re.IGNORECASE)
# Canary for the next silent format drift: a `distance:` line exists but the unit
# is unrecognized (the Aug-2026 drift ran unnoticed for ~12 days on exactly this).
_DISTANCE_ANY = re.compile(r"(?m)^\s*distance:\s*\S", re.IGNORECASE)
_POWER_LOW = re.compile(r"low:\s*([\d.]+)\s*W", re.IGNORECASE)
_POWER_HIGH = re.compile(r"high:\s*([\d.]+)\s*W", re.IGNORECASE)
_HR_LOW = re.compile(r"low:\s*([\d.]+)\s*bpm", re.IGNORECASE)
_HR_HIGH = re.compile(r"high:\s*([\d.]+)\s*bpm", re.IGNORECASE)
_PACE_LOW = re.compile(r"low:\s*(\d+):(\d+)\s*per\s*100\s*meters", re.IGNORECASE)
_PACE_HIGH = re.compile(r"high:\s*(\d+):(\d+)\s*per\s*100\s*meters", re.IGNORECASE)
# Run pace — HumanGo emits sec/km for run intervals (e.g. `low: 6:33 per km`).
# Distinct regex from Swim (`per 100 meters`) to avoid cross-sport false matches.
# Word boundary after `km` excludes false positives like `per kmh` (theoretical
# but HumanGo never emits this; defensive only).
_PACE_LOW_KM = re.compile(r"low:\s*(\d+):(\d+)\s*per\s*km\b", re.IGNORECASE)
_PACE_HIGH_KM = re.compile(r"high:\s*(\d+):(\d+)\s*per\s*km\b", re.IGNORECASE)

STEP_TYPES = {"warmup", "interval", "recovery", "cooldown", "rest"}


def _step_duration_seconds(text: str) -> int:
    """Parse ``duration: [N hr] [N min] [N sec]`` from block text → seconds (0 when absent)."""
    m = _DURATION_FULL.search(text)
    if not m:
        return 0
    hrs, mins, secs = (int(g or 0) for g in m.groups())
    return hrs * 3600 + mins * 60 + secs


def _step_distance_meters(text: str) -> int:
    """Parse ``distance: N meters`` / ``distance: N.NN km`` from block text → meters (0 when absent)."""
    m = _DISTANCE.search(text)
    if not m:
        if _DISTANCE_ANY.search(text):
            logger.warning("HumanGo distance present but unit unrecognized — format drift? %r", text[:120])
        return 0
    val = float(m.group(1))
    if m.group(2).lower() == "km":
        val *= 1000
    return int(round(val))


def parse_humango_description(description: str) -> list[WorkoutStepDTO]:
    """Parse HumanGo workout description into structured WorkoutStep list.

    HumanGo format uses ====== separators between steps, with:
    - Step type: warmup/interval/recovery/cooldown/rest
    - Duration or distance
    - Target: power (W), heart rate (bpm), or pace (per 100m)
    - Optional repeat groups: "======= repeat N times ====="
    """
    if not description:
        return []

    # Split into blocks by separator lines
    blocks = _split_into_blocks(description)

    # Parse blocks into steps, handling repeat groups
    steps: list[WorkoutStepDTO] = []
    i = 0
    while i < len(blocks):
        block = blocks[i]

        # Check for repeat marker
        repeat_match = _REPEAT.search(block)
        if repeat_match:
            reps = int(repeat_match.group(1))
            # Collect interval + recovery steps (not warmup/cooldown)
            sub_steps: list[WorkoutStepDTO] = []
            i += 1
            while i < len(blocks):
                if _REPEAT.search(blocks[i]):
                    break
                step = _parse_block(blocks[i])
                if step:
                    # cooldown after repeat belongs to outer level
                    step_type = step.text.lower().replace("-", "")
                    if step_type in ("cooldown", "cool down"):
                        break
                    sub_steps.append(step)
                i += 1
            if sub_steps:
                first_type = sub_steps[0].text if sub_steps else "Intervals"
                steps.append(
                    WorkoutStepDTO(
                        text=f"{reps}x {first_type}",
                        reps=reps,
                        steps=sub_steps,
                    )
                )
            continue

        step = _parse_block(block)
        if step:
            steps.append(step)
        i += 1

    return steps


def _split_into_blocks(description: str) -> list[str]:
    """Split description by ====== separators, returning non-empty blocks."""
    # Remove everything before first separator (intro text, HumanGo link)
    parts = _SEPARATOR.split(description)
    blocks = []
    for part in parts:
        text = part.strip()
        if text and not text.lower().startswith(_HUMANGO_SIGNATURE):
            blocks.append(text)
    return blocks


def _parse_block(block: str) -> WorkoutStepDTO | None:
    """Parse a single block into a WorkoutStep."""
    lines = [line.strip() for line in block.split("\n") if line.strip()]
    if not lines:
        return None

    # Find step type from first meaningful line
    step_type = ""
    for line in lines:
        low = line.lower()
        if low in STEP_TYPES:
            step_type = low
            break

    if not step_type:
        # No recognized step type — skip (could be intro text)
        return None

    text_block = "\n".join(lines)

    duration = _step_duration_seconds(text_block)
    distance = _step_distance_meters(text_block)

    # Parse targets
    hr = _parse_hr_target(text_block)
    power = _parse_power_target(text_block)
    pace = _parse_pace_target(text_block)

    # Map step type to display name
    display_names = {
        "warmup": "Warm-up",
        "interval": "Interval",
        "recovery": "Recovery",
        "cooldown": "Cool-down",
        "rest": "Rest",
    }

    step = WorkoutStepDTO(
        text=display_names.get(step_type, step_type.capitalize()),
        duration=duration if duration > 0 else (distance // 2 if distance else 0),
        hr=hr,
        power=power,
        pace=pace,
    )
    return step


def _parse_hr_target(text: str) -> dict | None:
    """Parse heart rate target from block text."""
    if "heart rate:" not in text.lower():
        return None
    low_m = _HR_LOW.search(text)
    high_m = _HR_HIGH.search(text)
    if low_m and high_m:
        low = float(low_m.group(1))
        high = float(high_m.group(1))
        mid = int((low + high) / 2)
        return {"units": "bpm", "value": mid, "low": int(low), "high": int(high)}
    return None


def _parse_power_target(text: str) -> dict | None:
    """Parse power target from block text."""
    if "power:" not in text.lower():
        return None
    low_m = _POWER_LOW.search(text)
    high_m = _POWER_HIGH.search(text)
    if low_m and high_m:
        low = float(low_m.group(1))
        high = float(high_m.group(1))
        mid = int((low + high) / 2)
        return {"units": "watts", "value": mid, "low": int(low), "high": int(high)}
    return None


def _parse_pace_target(text: str) -> dict | None:
    """Parse swim pace target from block text."""
    if "pace:" not in text.lower():
        return None
    low_m = _PACE_LOW.search(text)
    high_m = _PACE_HIGH.search(text)
    if low_m and high_m:
        # low pace = slower, high pace = faster (confusing but HumanGo convention)
        low_secs = int(low_m.group(1)) * 60 + int(low_m.group(2))
        high_secs = int(high_m.group(1)) * 60 + int(high_m.group(2))
        mid_secs = (low_secs + high_secs) // 2
        return {"units": "sec_per_100m", "value": mid_secs, "low": low_secs, "high": high_secs}
    return None


# ---------------------------------------------------------------------------
# Zone estimation of workout steps
# ---------------------------------------------------------------------------

_FALLBACK_HR_ZONES = {"Run": FRIEL_RUN_HR_ZONES, "Ride": FALLBACK_BIKE_HR_ZONES}

# `compute_constraints` returns this limit when the athlete has no restrictions today.
_NO_LIMIT_ZONE = 5


@dataclass(frozen=True)
class StepZoneContext:
    """Thresholds and synced zones of the athlete for the sport of one workout."""

    sport: str | None = None
    lthr: int | None = None
    max_hr: int | None = None
    ftp: int | None = None
    hr_zones: list | None = None  # bpm, each value is the top of its zone

    @classmethod
    def from_settings(cls, sport: str | None, s: AthleteSettings | None) -> "StepZoneContext":
        if s is None:
            return cls(sport=sport)
        return cls(sport=sport, lthr=s.lthr, max_hr=s.max_hr, ftp=s.ftp, hr_zones=s.hr_zones)


def hr_zone_for_bpm(bpm: int, *, sport: str | None, lthr: int | None, hr_zones: list | None) -> int | None:
    """Zone number of a whole heart rate, the same as in `get_zones`. None if the zones are unknown.

    The synced zones win. Without them, runs and rides use the shared fallback table. A value in
    a gap of the table (the Friel zones have them) or in two zones belongs to the lower zone.
    """
    if hr_zones:
        # The last boundary is the max HR, not a limit: the top zone opens upward.
        return next((i for i, top in enumerate(hr_zones[:-1], 1) if bpm <= top), len(hr_zones))

    table = _FALLBACK_HR_ZONES.get(sport or "")
    if not table or not lthr:
        return None
    for i, (_, _, high) in enumerate(table[:-1]):
        if bpm <= int(lthr * high) or bpm < int(lthr * table[i + 1][1]):
            return i + 1
    return len(table)


def _power_pct_to_zone(pct: float) -> int:
    """Zone from % of FTP: the standard 7-zone model simplified to 5."""
    if pct <= 55:
        return 1
    if pct <= 75:
        return 2
    if pct <= 90:
        return 3
    if pct <= 105:
        return 4
    return 5


def _target_mid(target: dict) -> float | None:
    """Middle of a step target: `{low, high}` (HumanGo text), `{start, end}`, `{start}` or `{value}`.

    Our workouts from before 2026-05-12 have the range as `{value, end}`: `value` is the low limit.
    """
    low = target.get("low", target.get("start", target.get("value")))
    high = target.get("high", target.get("end"))
    low = high if low is None else low
    high = low if high is None else high
    if not isinstance(low, (int, float)) or not isinstance(high, (int, float)):
        return None
    return (low + high) / 2


def _round_half_down(value: float) -> int:
    """Nearest whole number. A middle between two bpm or two zones counts as the lower one."""
    return math.ceil(value - 0.5)


def _hr_target_zone(target: dict, ctx: StepZoneContext) -> int | None:
    mid = _target_mid(target)
    if mid is None:
        return None
    units = target.get("units")
    if units == "hr_zone":
        return max(1, _round_half_down(mid))
    if units == "bpm":
        bpm = mid
    elif units == "%lthr" and ctx.lthr:
        bpm = mid * ctx.lthr / 100
    elif units == "%hr" and ctx.max_hr:
        bpm = mid * ctx.max_hr / 100
    else:
        return None
    # Zone limits are whole bpm, so 147.03 must count as 147.
    return hr_zone_for_bpm(_round_half_down(bpm), sport=ctx.sport, lthr=ctx.lthr, hr_zones=ctx.hr_zones)


def _power_target_zone(target: dict, ctx: StepZoneContext) -> int | None:
    mid = _target_mid(target)
    if mid is None:
        return None
    units = target.get("units")
    if units == "power_zone":
        return max(1, _round_half_down(mid))
    if units == "%ftp":
        return _power_pct_to_zone(mid)
    if units in ("w", "watts") and ctx.ftp:
        return _power_pct_to_zone(mid / ctx.ftp * 100)
    return None


def estimate_step_zone(step: WorkoutStepDTO, ctx: StepZoneContext) -> int | None:
    """Training zone of a step by the middle of its target. None if the zone cannot be computed."""
    if step.power:
        return _power_target_zone(step.power, ctx)
    if step.hr:
        return _hr_target_zone(step.hr, ctx)
    # No target or pace-only — assume Z2
    return 2


def estimate_workout_max_zone(steps: list[WorkoutStepDTO], ctx: StepZoneContext) -> int:
    """Highest zone of a workout. Steps without a known zone are not counted."""
    max_zone = 1
    for step in steps:
        zone = estimate_workout_max_zone(step.steps, ctx) if step.steps else estimate_step_zone(step, ctx)
        max_zone = max(max_zone, zone or 1)
    return max_zone


def _targets_only(raw_steps: list[dict]) -> list[WorkoutStepDTO]:
    """Steps of a `workout_doc` with their targets only.

    Steps from other sources can have both a duration and a distance, and `WorkoutStepDTO`
    rejects that. The zone does not depend on them, so they are left out.
    """
    return [
        WorkoutStepDTO(
            hr=s.get("hr"),
            power=s.get("power"),
            pace=s.get("pace"),
            steps=_targets_only(s["steps"]) if s.get("steps") else None,
        )
        for s in raw_steps
    ]


def steps_for_adaptation_check(description: str | None, workout_doc: dict | None) -> list[WorkoutStepDTO]:
    """Steps from `workout_doc`, or from the HumanGo text when the workout has no steps there."""
    raw_steps = (workout_doc or {}).get("steps")
    if not raw_steps:
        return parse_humango_description(description or "")
    try:
        return _targets_only(raw_steps)
    except (AttributeError, TypeError, ValueError) as e:  # ValidationError is a ValueError
        logger.warning("Adaptation check skipped, unexpected workout_doc steps: %s", type(e).__name__)
        return []


# ---------------------------------------------------------------------------
# Adaptation constraints
# ---------------------------------------------------------------------------


def compute_constraints(
    recovery: RecoveryScoreDTO,
    hrv_status: str,
    tsb: float,
    ra: float | None = None,
) -> tuple[int, float]:
    """Compute max allowed zone and duration factor based on athlete state.

    Returns (max_zone, duration_factor) where:
    - max_zone: 1-5, highest allowed training zone
    - duration_factor: 0.75-1.0, multiplier for workout duration
    """
    max_zone = 5
    duration_factor = 1.0

    score = recovery.score
    category = recovery.category

    # TSB override — strongest constraint. Fires only in the `risk` zone
    # (TSB < -30) per the 5-band model; see `data/utils.py:tsb_zone`.
    if tsb < -30:
        max_zone = min(max_zone, 2)
        duration_factor = min(duration_factor, 0.80)

    # HRV yellow/red
    if hrv_status == "red":
        max_zone = min(max_zone, 2)
        duration_factor = min(duration_factor, 0.75)
    elif hrv_status == "yellow":
        max_zone = min(max_zone, 3)
        duration_factor = min(duration_factor, 0.90)

    # Recovery category
    if category == "low" or score < 40:
        max_zone = min(max_zone, 2)
        duration_factor = min(duration_factor, 0.75)
    elif category == "moderate" or score < 70:
        max_zone = min(max_zone, 2)
        duration_factor = min(duration_factor, 0.85)
    elif category == "good" and hrv_status != "green":
        max_zone = min(max_zone, 3)
        duration_factor = min(duration_factor, 0.90)
    # excellent + green → no constraints (max_zone=5, factor=1.0)

    # Ra consecutive decline
    if ra is not None and ra < -5:
        max_zone = min(max_zone, max_zone - 1) if max_zone > 1 else 1
        duration_factor = min(duration_factor, duration_factor - 0.05)

    return max_zone, max(duration_factor, 0.50)  # floor at 50%


# ---------------------------------------------------------------------------
# Adaptation decision
# ---------------------------------------------------------------------------


def needs_adaptation(steps: list[WorkoutStepDTO], max_zone: int, ctx: StepZoneContext) -> bool:
    """Check if the workout exceeds the zone limit of the day.

    The limit is compared with the zone number of the athlete. The limit 5 means "no limit",
    so Z6 and Z7 of a 7-zone athlete are allowed too.
    """
    if max_zone >= _NO_LIMIT_ZONE:
        return False
    return estimate_workout_max_zone(steps, ctx) > max_zone


# ---------------------------------------------------------------------------
# HumanGo → Intervals.icu structured-steps enrichment
# (see docs/HUMANGO_ENRICHMENT_SPEC.md)
# ---------------------------------------------------------------------------

# Compared case-insensitively: HumanGo silently changed the link text casing
# («View on HumanGo» → «View on HumanGO», Aug 2026) and may drift again.
_HUMANGO_SIGNATURE = "view on humango"

# Matches HumanGo's «active recovery» annotation on an interval block — empirically
# only appears on between-sets bridge intervals (e.g. «PB (Pull Buoy) Active recovery»
# in Threshold-25s swim sessions). Used as a structural cue to terminate the
# surrounding repeat scope; see SPEC §7 row «Active-recovery bridge».
_HUMANGO_ACTIVE_RECOVERY = re.compile(r"active\s+recovery", re.IGNORECASE)

# Matches HumanGo's workout-level «total distance: N meters» (or «N km») header.
# Used as a post-build sanity log — if parsed structure overshoots announced
# total by a wide margin we surface a warning so repeat-scope drift is visible
# in logs even when no «active recovery» label is present.
_HUMANGO_TOTAL_DISTANCE = re.compile(
    r"total\s+distance:\s*([\d.]+)\s*(km|meters?)",
    re.IGNORECASE,
)


def _humango_is_active_recovery_interval(block_text: str) -> bool:
    """Detect a HumanGo «active recovery» interval block.

    HumanGo emits these as the bridge between two repeat groups (e.g. a 200m
    PB pull-buoy active recovery sandwiched between two 10× 25m threshold
    sets). The raw plain-text export has no explicit «end of repeat scope»
    marker, so without this cue the parser folds the bridge into the prior
    repeat and multiplies it ``N`` times — overcounting workout distance by
    ``(N-1) ×`` the bridge.

    Three AND'd checks — all must hold:

    1. Step type is ``interval`` (not ``recovery`` / ``rest`` / ``cooldown``).
    2. Block text contains the phrase «active recovery».
    3. Block has ``distance:`` but no ``duration:`` — narrowing guard against
       false positives where HumanGo describes a duration-based inner-rep
       step using «active recovery» in its prose. Empirically every observed
       bridge is distance-driven (200m PB pull-buoy, 100m easy, etc.);
       duration-driven «active recovery» blocks would belong inside repeats.
    """
    lines = [line.strip().lower() for line in block_text.split("\n") if line.strip()]
    if "interval" not in lines:
        return False
    if not _HUMANGO_ACTIVE_RECOVERY.search(block_text):
        return False
    has_distance = bool(_DISTANCE.search(block_text))
    # _DURATION_FULL matches even on the literal "duration:" prefix with empty
    # values, so require a non-zero parsed duration.
    has_duration = _step_duration_seconds(block_text) > 0
    return has_distance and not has_duration


def _humango_announced_total_meters(description: str) -> int | None:
    """Parse HumanGo's «total distance: N meters/km» workout header."""
    m = _HUMANGO_TOTAL_DISTANCE.search(description)
    if not m:
        return None
    val = float(m.group(1))
    if m.group(2).lower() == "km":
        val *= 1000
    return int(round(val))


def _sum_swim_distance(steps: list[WorkoutStepDTO]) -> float:
    """Recursive sum of swim distance across steps and repeat groups.

    Returns ``float`` because ``WorkoutStepDTO.distance`` is ``float | None``.
    """
    total: float = 0.0
    for s in steps:
        if s.reps and s.steps:
            total += s.reps * _sum_swim_distance(s.steps)
        elif s.distance:
            total += s.distance
    return total


def _humango_shrink_repeats_to_announced(
    steps: list[WorkoutStepDTO],
    announced: int,
    tolerance: float = 0.20,
    max_iter: int = 10,
) -> tuple[list[WorkoutStepDTO], bool]:
    """Iteratively shrink overshooting repeat groups by lifting trailing
    sub-step pairs to outer level so parsed swim distance converges toward
    HumanGo's announced total.

    Why this exists: HumanGo's plain-text export has **no explicit «end of
    repeat scope» marker**. The parser greedily collects every block after a
    ``repeat N times`` marker until the next marker, but real HumanGo
    workouts can have standalone post-repeat blocks (extra warmups, finisher
    intervals) intended for **outer** level. Without a structural cue
    («Active recovery» label, double-rest, etc.) we cannot distinguish those
    from legit multi-block repeats. HumanGo *does* include
    ``total distance: N meters`` in the header — we use that as ground
    truth: if parsed overshoots, walk back the greedy decisions.

    Algorithm: iteratively pick the single shrink (one repeat group, one
    candidate ``keep`` count) that reduces drift the most. Shrink ``keep``
    is always even (interval+rest pairs) — to preserve the pair invariant
    we **skip odd-length repeat bodies entirely**, since dropping a partial
    pair would lift either a lone interval or a lone rest to the outer
    level, breaking the rendered workout structure.

    Loop terminates when: no improving shrink exists OR ``max_iter``
    iterations elapsed. **Does NOT stop at ``tolerance``** — keeps
    iterating while drift improves. Empirically «Tempo PB-3» (event
    112656655, user 1, 2026-06-07) needs TWO shrinks: the first lands at
    ~13% drift (within 20% tolerance) but the second can drop drift to 0%.
    Stopping at tolerance leaves residual over-grouping that's still wrong
    even if «good enough» by the threshold. The caller (``humango_to_intervals_steps``)
    decides whether to use the shrunk result based on a separate
    ``drift_after <= tolerance`` check.

    Returns ``(steps, shrunk_applied)``. ``shrunk_applied=False`` when the
    function returns the input unchanged (no overshoot, or no improving
    shrink was found in the first iteration).

    ``tolerance`` only gates the **early-exit** at function entry (``drift
    ≤ tolerance`` → no-op). It does not gate loop termination.

    Empirically: «Tempo PB-3» needs two shrinks — repeat-2x WU group from
    8 sub-steps → 2, and repeat-3x interval group from 4 sub-steps → 2 —
    to converge to 0% drift vs the announced 2300m. «May 29 drill» (legit
    multi-block repeat) parses cleanly under tolerance with no shrink.
    """
    if announced <= 0:
        return steps, False
    drift = abs(_sum_swim_distance(steps) - announced) / announced
    if drift <= tolerance:
        return steps, False

    applied = False
    for _ in range(max_iter):
        best_steps = None
        best_drift = drift

        for i, s in enumerate(steps):
            # Skip non-shrinkable groups: not a repeat, no sub-steps, ≤ 2
            # sub-steps (already at minimum), or odd-length body (would
            # require dropping a partial pair — see docstring).
            if not (s.reps and s.steps):
                continue
            if len(s.steps) <= 2 or len(s.steps) % 2 != 0:
                continue
            # Try keeping 2, 4, 6, ... sub-steps (interval+rest pairs).
            # `range` stops at ``len(s.steps)`` exclusive, so the loop never
            # tries ``keep=0`` (which would dissolve the repeat) — the
            # parser-side `repeat 1 times → flatten` rule (see line 686)
            # handles the "no sub-steps" degenerate case upstream.
            for keep in range(2, len(s.steps), 2):
                kept = s.steps[:keep]
                dropped = s.steps[keep:]
                shrunk = WorkoutStepDTO(text=s.text, reps=s.reps, steps=kept)
                candidate = steps[:i] + [shrunk] + dropped + steps[i + 1 :]
                cand_drift = abs(_sum_swim_distance(candidate) - announced) / announced
                if cand_drift < best_drift:
                    best_drift = cand_drift
                    best_steps = candidate

        if best_steps is None:
            break  # no improving shrink — converged
        steps = best_steps
        drift = best_drift
        applied = True

    return steps, applied


def is_humango_event(description: str | None, workout_doc: dict | None) -> bool:
    """Decide whether a calendar event came from HumanGo and is ready for enrichment.

    Three AND'd checks; any negative → caller must skip the event:

    1. ``View on HumanGo`` signature in the description, case-insensitive —
       HumanGo changed the casing to «HumanGO» in Aug 2026 (unique to their
       shared-calendar push; no other integration writes this string).
    2. ``==========`` separator present — defensive: HumanGo's «rest day» /
       RPE-only entries carry the View-link but no structured blocks, so
       parsing would yield an empty step list.
    3. ``workout_doc.steps`` empty / absent — idempotency. If we (or anyone)
       already populated structured steps, don't overwrite.
    """
    if not description or _HUMANGO_SIGNATURE not in description.lower():
        return False
    if "==========" not in description:
        return False
    if workout_doc and workout_doc.get("steps"):
        return False
    return True


def _humango_hr_pct(low_bpm: float, high_bpm: float, lthr: int) -> dict | None:
    """Convert HumanGo absolute HR (bpm low/high) to ``%lthr`` corridor.

    Round-trip: pushed ``%lthr`` × athlete's LTHR ≈ HumanGo's original bpm
    (within ±1 bpm rounding). Watches see the original corridor verbatim
    after Intervals.icu FIT export.
    """
    if not lthr or lthr <= 0:
        return None
    start = round(low_bpm / lthr * 100)
    end = round(high_bpm / lthr * 100)
    return {"units": "%lthr", "start": start, "end": end}


def _humango_power_pct(low_w: float, high_w: float, ftp: int) -> dict | None:
    """Convert HumanGo absolute power (W low/high) to ``%ftp`` corridor."""
    if not ftp or ftp <= 0:
        return None
    start = round(low_w / ftp * 100)
    end = round(high_w / ftp * 100)
    return {"units": "%ftp", "start": start, "end": end}


def _humango_pace_pct(low_sec: int, high_sec: int, threshold_sec: float) -> dict | None:
    """Convert a HumanGo pace corridor (low=slower / high=faster) to ``%pace``.

    Unit-agnostic — caller passes matching units (Swim: sec/100m vs CSS;
    Run: sec/km vs threshold_pace_run). Intervals' ``%pace`` is a velocity
    ratio (100 = threshold velocity, faster = higher %). HumanGo's «low»
    pace is slower (more sec per unit distance), so it maps to the LOWER
    velocity-ratio bound; «high» pace is faster, maps to the HIGHER bound.
    Result: ``start < end`` preserves the corridor direction.
    """
    if not threshold_sec or threshold_sec <= 0:
        return None
    if not low_sec or not high_sec:
        return None
    start = round(threshold_sec / low_sec * 100)  # slower → lower velocity %
    end = round(threshold_sec / high_sec * 100)  # faster → higher velocity %
    return {"units": "%pace", "start": start, "end": end}


def _humango_target_for_step(
    text_block: str,
    sport: str,
    thresholds: AthleteThresholdsDTO,
) -> tuple[str | None, dict | None]:
    """Pick the right target type for a HumanGo step block based on sport + content.

    Returns ``(target_key, target_dict)`` where ``target_key`` is one of
    ``"hr"``/``"power"``/``"pace"`` or ``None`` when no parseable target is
    found OR the relevant threshold is missing. ``target_dict`` follows the
    ``{units: "%X", start, end}`` schema validated in
    ``WORKOUT_ABSOLUTE_TARGETS_SPEC.md`` §12 Attempt 3b.
    """
    if sport == "Ride":
        low_m = _POWER_LOW.search(text_block)
        high_m = _POWER_HIGH.search(text_block)
        if low_m and high_m:
            # Audit: if a Ride block ever carries BOTH power and HR, prefer
            # power but log the existence so we can sample real frequency.
            if _HR_LOW.search(text_block) and _HR_HIGH.search(text_block):
                logger.info("HumanGo Ride block has both power and HR targets — preferring power")
            target = _humango_power_pct(float(low_m.group(1)), float(high_m.group(1)), thresholds.ftp or 0)
            return ("power", target) if target else (None, None)
        # Fall through to HR (some HumanGo rides emit HR, not power)

    if sport in ("Run", "Ride"):
        low_m = _HR_LOW.search(text_block)
        high_m = _HR_HIGH.search(text_block)
        if low_m and high_m:
            lthr = thresholds.lthr_run if sport == "Run" else thresholds.lthr_bike
            target = _humango_hr_pct(float(low_m.group(1)), float(high_m.group(1)), lthr or 0)
            return ("hr", target) if target else (None, None)

    # Run pace targets — HumanGo regularly emits run intervals with sec/km
    # corridors (e.g. tempo / threshold sessions). Without this branch, such
    # blocks come through target-less and watches alert on nothing. The
    # `%pace` schema is the same as Swim — only the threshold differs
    # (`threshold_pace_run` is sec/km, not sec/100m). HR check above takes
    # precedence when both signals are present in the block (HR is the more
    # universal Run target; pace breaks when GPS is poor or treadmill).
    if sport == "Run":
        low_m = _PACE_LOW_KM.search(text_block)
        high_m = _PACE_HIGH_KM.search(text_block)
        if low_m and high_m:
            low_sec = int(low_m.group(1)) * 60 + int(low_m.group(2))
            high_sec = int(high_m.group(1)) * 60 + int(high_m.group(2))
            target = _humango_pace_pct(low_sec, high_sec, thresholds.threshold_pace_run or 0)
            return ("pace", target) if target else (None, None)

    if sport == "Swim":
        low_m = _PACE_LOW.search(text_block)
        high_m = _PACE_HIGH.search(text_block)
        if low_m and high_m:
            low_sec = int(low_m.group(1)) * 60 + int(low_m.group(2))
            high_sec = int(high_m.group(1)) * 60 + int(high_m.group(2))
            target = _humango_pace_pct(low_sec, high_sec, thresholds.css or 0)
            return ("pace", target) if target else (None, None)

    return None, None


def _humango_parse_block_for_enrichment(
    block: str, sport: str, thresholds: AthleteThresholdsDTO
) -> WorkoutStepDTO | None:
    """Parse a single HumanGo block into a corridor-schema ``WorkoutStepDTO``.

    Mirrors ``_parse_block`` for step-type / duration / distance extraction
    but emits the production ``{units, start, end}`` target shape instead of
    the legacy ``{units, value, low, high}`` shape used by compliance code.
    """
    lines = [line.strip() for line in block.split("\n") if line.strip()]
    if not lines:
        return None

    step_type = ""
    for line in lines:
        low = line.lower()
        if low in STEP_TYPES:
            step_type = low
            break
    if not step_type:
        return None

    text_block = "\n".join(lines)

    duration = _step_duration_seconds(text_block)
    distance = _step_distance_meters(text_block)

    target_key, target = _humango_target_for_step(text_block, sport, thresholds)

    display_names = {
        "warmup": "Warm-up",
        "interval": "Interval",
        "recovery": "Recovery",
        "cooldown": "Cool-down",
        "rest": "Rest",
    }

    return WorkoutStepDTO(
        text=display_names.get(step_type, step_type.capitalize()),
        duration=duration if duration > 0 else 0,
        distance=distance if distance > 0 else None,
        hr=target if target_key == "hr" else None,
        power=target if target_key == "power" else None,
        pace=target if target_key == "pace" else None,
    )


def humango_to_intervals_steps(
    description: str,
    sport: str,
    thresholds: AthleteThresholdsDTO,
) -> list[WorkoutStepDTO] | None:
    """Parse a HumanGo workout description and emit Intervals.icu-ready steps.

    Returns ``None`` when the caller must skip pushing — either the converter
    cannot run, or it ran but found nothing pushable:
    - Sport not in ``{Run, Ride, Swim}`` (HumanGo doesn't push these structured).
    - Threshold for the sport is missing / zero (LTHR or threshold_pace_run for
      Run, FTP or LTHR for Ride, CSS for Swim) — cold-start athlete, see SPEC §6.
    - Description parsed cleanly but yielded zero steps (defensive — in the
      normal call path ``is_humango_event`` already gates on the ``==========``
      separator, so empty-but-valid is unreachable from the actor).

    A non-empty ``list[WorkoutStepDTO]`` is returned only when there's actually
    something to push.
    """
    if sport not in ("Run", "Ride", "Swim"):
        logger.info("HumanGo enrichment skipped: sport=%s not in {Run, Ride, Swim}", sport)
        return None

    # Cold-start guard: each sport needs at least one usable threshold.
    # Run accepts either LTHR (for HR-driven blocks) or threshold_pace_run
    # (for pace-driven blocks) — empirically HumanGo emits one or the other
    # per workout, not both.
    if sport == "Run" and not (
        (thresholds.lthr_run and thresholds.lthr_run > 0)
        or (thresholds.threshold_pace_run and thresholds.threshold_pace_run > 0)
    ):
        logger.info("HumanGo enrichment skipped: missing LTHR and threshold_pace for Run")
        return None
    if sport == "Ride" and not (
        (thresholds.ftp and thresholds.ftp > 0) or (thresholds.lthr_bike and thresholds.lthr_bike > 0)
    ):
        logger.info("HumanGo enrichment skipped: missing FTP and LTHR for Ride")
        return None
    if sport == "Swim" and not (thresholds.css and thresholds.css > 0):
        logger.info("HumanGo enrichment skipped: missing CSS for Swim")
        return None

    blocks = _split_into_blocks(description)
    steps: list[WorkoutStepDTO] = []
    i = 0
    while i < len(blocks):
        block = blocks[i]
        repeat_match = _REPEAT.search(block)
        if repeat_match:
            reps = int(repeat_match.group(1))
            sub_steps: list[WorkoutStepDTO] = []
            i += 1
            while i < len(blocks):
                if _REPEAT.search(blocks[i]):
                    break
                # «Active recovery» interval block signals end of repeat
                # scope — HumanGo emits these as the bridge between two
                # repeat groups (see SPEC §7 row «Active-recovery bridge»).
                # Check BEFORE parsing so ``i`` stays pointed at the bridge
                # block and the outer loop picks it up as a standalone step
                # instead of multiplying it ``reps`` times. **Swim-only**:
                # the bridge pattern was observed empirically on Swim
                # threshold sessions; distance-based Run/Ride workouts like
                # `400m hard + 200m active recovery` are a legitimate
                # repeat-body composition and must NOT be de-scoped (per
                # Copilot review on PR #425).
                if sport == "Swim" and sub_steps and _humango_is_active_recovery_interval(blocks[i]):
                    break
                sub = _humango_parse_block_for_enrichment(blocks[i], sport, thresholds)
                if sub:
                    step_kind = sub.text.lower().replace("-", "")
                    if step_kind in ("cooldown", "cool down"):
                        break  # cooldown belongs to outer level
                    # Two consecutive Rest blocks → the second one is the
                    # rest between sets, not part of the repeat body. Leave
                    # ``i`` pointing at it so the outer loop picks it up as
                    # an outer-level step instead of multiplying it ``reps``
                    # times inside the group. Case-insensitive — label
                    # capitalization may drift in future variants.
                    if step_kind == "rest" and sub_steps and (sub_steps[-1].text or "").lower() == "rest":
                        break
                    sub_steps.append(sub)
                i += 1
            if sub_steps:
                # HumanGo sometimes emits `repeat 1 times` to wrap a single
                # interval+recovery pair. A single-rep group adds zero value
                # in the Intervals UI / Garmin watch view — flatten it to
                # plain sequential steps so the calendar reads cleanly.
                if reps == 1:
                    steps.extend(sub_steps)
                else:
                    first_kind = sub_steps[0].text
                    steps.append(WorkoutStepDTO(text=f"{reps}x {first_kind}", reps=reps, steps=sub_steps))
            continue

        step = _humango_parse_block_for_enrichment(block, sport, thresholds)
        if step:
            steps.append(step)
        i += 1

    if not steps:
        return None

    # Fail-closed guard: cold-start check at function entry verifies «at least
    # one threshold present», but a mismatched-pair case can still produce
    # target-less steps — e.g. athlete has `lthr_run` set but HumanGo emits
    # pace-only Run blocks (or symmetric: only `threshold_pace_run` set,
    # description carries HR). The granular threshold check inside
    # `_humango_target_for_step` returns `None` for the missing pair, but the
    # step still gets emitted (with `hr=power=pace=None`). Pushing such steps
    # would lock out future re-enrichment via `is_humango_event`'s idempotency
    # guard (which only checks `workout_doc.steps` non-empty, not target presence).
    # Drop the whole workout so the next sync tick can retry once thresholds
    # are updated.
    if all(_step_is_target_less(s) for s in steps):
        logger.info(
            "HumanGo enrichment skipped: parsed %d step(s) but none carry "
            "hr/power/pace — likely description/threshold sport-target mismatch",
            len(steps),
        )
        return None

    # Distance reconciliation for Swim: HumanGo's plain-text export has no
    # explicit «end of repeat scope» marker. The active-recovery-bridge
    # heuristic catches one canonical case (SPEC §7), but other patterns —
    # warmup sets bleeding into a `repeat 2x` warmup group, finisher
    # intervals bleeding into the main `repeat 3x` set — have no semantic
    # marker. HumanGo *does* emit `total distance: N meters` in the header,
    # which we use as ground truth: shrink overshooting repeat groups by
    # lifting trailing sub-steps to outer level until parsed total matches.
    # If shrink can't land within tolerance, keep greedy parse and log a
    # warning (we'd rather push slightly-wrong steps than fall back to a
    # watch-unfriendly flat description).
    if sport == "Swim":
        announced = _humango_announced_total_meters(description)
        if announced:
            parsed_before = _sum_swim_distance(steps)
            if parsed_before > announced * 1.2:
                shrunk, applied = _humango_shrink_repeats_to_announced(steps, announced)
                if applied:
                    parsed_after = _sum_swim_distance(shrunk)
                    drift_after = abs(parsed_after - announced) / announced
                    # Binary good-enough-or-nothing: a partial shrink that
                    # halves drift but stays >20% is discarded in favour of
                    # the greedy parse. Rationale: an athlete glancing at a
                    # 2.5km vs 2.0km swim card can't tell which is closer to
                    # truth, but they CAN tell something is off when the
                    # warning log surfaces. Half-shrunk pushes would launder
                    # the wrongness behind a structured-looking workout.
                    if drift_after <= 0.20:
                        logger.debug(
                            "HumanGo enrichment: shrank repeat scopes to within 20%% of "
                            "announced %d (greedy parse was %d, shrunk to %d)",
                            announced,
                            int(round(parsed_before)),
                            int(round(parsed_after)),
                        )
                        steps = shrunk
                    else:
                        logger.warning(
                            "HumanGo enrichment: parsed swim distance %d exceeds announced "
                            "%d by >20%% and shrink could not reconcile (best %d) — keeping "
                            "greedy parse",
                            int(round(parsed_before)),
                            announced,
                            int(round(parsed_after)),
                        )
                else:
                    logger.warning(
                        "HumanGo enrichment: parsed swim distance %d exceeds announced %d "
                        "by >20%% — no shrinkable repeat groups",
                        int(round(parsed_before)),
                        announced,
                    )

    return steps


def _step_is_target_less(s: WorkoutStepDTO) -> bool:
    """A step has no actionable target. For repeat groups, check sub-steps."""
    if s.reps and s.steps:
        return all(_step_is_target_less(sub) for sub in s.steps)
    return s.hr is None and s.power is None and s.pace is None

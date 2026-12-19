"""Load progression — «what exactly grew this week», per sport.

Pure formulas, no DB IO. Ramp rate, monotony and ACWR watch how much total load
the athlete carries; this module watches which axis of it grew. Rule of thumb:
progress one axis at a time.

Axes (Run and Ride only), each compared with the MAX of the previous 4 weeks, so
that a week after a rest week or an illness is not reported as growth:

    frequency — number of sessions
    duration  — longest session
    intensity — TSS per hour

Weekly hours are deliberately not an axis: one extra session raises them by
itself, so a single change would count twice.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Sequence

BACKGROUND_WEEKS = 4
FLAG_SPORTS = ("Run", "Ride")
MIN_AXES_FOR_FLAG = 2

FREQUENCY_MIN_GROWTH = 1  # sessions
DURATION_GROWTH = 1.10
DURATION_MIN_GROWTH_SECS = 15 * 60
INTENSITY_GROWTH = 1.10
# Shorter sessions (commute, warm-up before a race or a long run) are not axes.
MIN_SESSION_SECS = 20 * 60


@dataclass(frozen=True)
class SessionLoad:
    """One completed or planned session. `sport` is canonical (`normalize_sport`)."""

    day: date
    sport: str
    secs: int | None
    tss: float | None
    is_race: bool = False


@dataclass(frozen=True)
class SportAxes:
    """Axis values of one sport in one week. None — cannot be computed."""

    sessions: int
    longest_secs: int | None
    tss_per_hour: float | None


@dataclass(frozen=True)
class LoadProgression:
    hours_by_sport: dict[str, float | None]
    hours: float | None  # None — some session has no duration
    tss: float | None  # None — some Run / Ride / Swim session has no TSS
    hours_vs_avg_pct: int | None
    tss_vs_avg_pct: int | None
    # Sport → grown axes, for every sport that could be judged. None — the week
    # cannot be judged at all: a race in it, or less than 4 weeks of history.
    grown_axes: dict[str, list[str]] | None

    @property
    def flags(self) -> dict[str, list[str]]:
        """Sports where several axes grew at once."""
        return {s: axes for s, axes in (self.grown_axes or {}).items() if len(axes) >= MIN_AXES_FOR_FLAG}


def _relevant(sessions: Sequence[SessionLoad], sport: str) -> list[SessionLoad]:
    return [s for s in sessions if s.sport == sport and (s.secs is None or s.secs >= MIN_SESSION_SECS)]


def _tss_per_hour(sessions: Sequence[SessionLoad]) -> float | None:
    secs = sum(s.secs for s in sessions)
    return sum(s.tss for s in sessions) / secs * 3600 if secs else None


def _sport_axes(sessions: Sequence[SessionLoad], *, strict: bool) -> SportAxes:
    """`strict` (the judged week): one session without TSS voids the intensity.
    In the background such a session is skipped, so the week stays in the max."""
    # A race counts as a session, but its length and intensity are not training
    # progress: left in the background, it would mute the flag for 4 weeks.
    training = [s for s in sessions if not s.is_race]
    rated = [s for s in training if s.secs and s.tss is not None]
    return SportAxes(
        sessions=len(sessions),
        longest_secs=max((s.secs for s in training if s.secs), default=None),
        tss_per_hour=None if strict and len(rated) < len(training) else _tss_per_hour(rated),
    )


def _grown_axes(current: SportAxes, background: Sequence[SportAxes]) -> list[str]:
    grown = []
    if current.sessions >= max(b.sessions for b in background) + FREQUENCY_MIN_GROWTH:
        grown.append("frequency")

    longest = max((b.longest_secs for b in background if b.longest_secs is not None), default=None)
    if current.longest_secs is not None and longest is not None:
        growth_secs = current.longest_secs - longest
        if growth_secs >= DURATION_MIN_GROWTH_SECS and current.longest_secs / longest >= DURATION_GROWTH:
            grown.append("duration")

    intensity = max((b.tss_per_hour for b in background if b.tss_per_hour is not None), default=None)
    if current.tss_per_hour is not None and intensity:
        # Both values are quotients: rounding keeps an exact +10% from being lost to float noise.
        if round(current.tss_per_hour / intensity, 6) >= INTENSITY_GROWTH:
            grown.append("intensity")
    return grown


def _total(values: Sequence[float | None]) -> float | None:
    """Sum, or None if any value is missing — a partial total would mislead."""
    return None if any(v is None for v in values) else float(sum(values))


def _hours(sessions: Sequence[SessionLoad]) -> float | None:
    secs = _total([s.secs for s in sessions])
    return None if secs is None else round(secs / 3600, 1)


def _vs_avg_pct(current: float | None, background: Sequence[float]) -> int | None:
    if current is None:
        return None
    avg = sum(background) / len(background)
    return round((current / avg - 1) * 100) if avg else None


def compute_load_progression(
    week_start: date,
    week: Sequence[SessionLoad],
    background: Sequence[SessionLoad],
    history_start: date | None,
    *,
    race_week: bool = False,
) -> LoadProgression:
    """Compare the week of `week_start` (Monday) with the 4 weeks before it.

    `week` may be completed or planned sessions. `background` is completed ones;
    sessions outside the 4 weeks are ignored. `history_start` is the date of the
    athlete's first known activity. `race_week` marks a race that is not among
    the sessions of `week`: planned races live in `athlete_goals`.
    """
    background_start = week_start - timedelta(weeks=BACKGROUND_WEEKS)
    enough_history = history_start is not None and history_start <= background_start

    bg_weeks: list[list[SessionLoad]] = [[] for _ in range(BACKGROUND_WEEKS)]
    for s in background:
        if background_start <= s.day < week_start:
            bg_weeks[(s.day - background_start).days // 7].append(s)

    by_sport: dict[str, list[SessionLoad]] = defaultdict(list)
    for s in week:
        by_sport[s.sport].append(s)

    grown: dict[str, list[str]] | None = None
    if enough_history and not race_week and not any(s.is_race for s in week):
        grown = {}
        for sport in FLAG_SPORTS:
            bg_axes = [_sport_axes(own, strict=False) for w in bg_weeks if (own := _relevant(w, sport))]
            current = _relevant(week, sport)
            if current and bg_axes:
                grown[sport] = _grown_axes(_sport_axes(current, strict=True), bg_axes)

    secs = _total([s.secs for s in week])
    # Planned yoga / stretching never carries TSS, it must not void the total.
    tss = _total([s.tss for s in week if s.tss is not None or s.sport != "Other"])
    # In the background a missing value counts as 0: one ride without TSS must
    # not switch the comparison off for 4 weeks.
    bg_secs = [sum(s.secs or 0 for s in w) for w in bg_weeks]
    bg_tss = [sum(s.tss or 0 for s in w) for w in bg_weeks]
    return LoadProgression(
        hours_by_sport={sport: _hours(own) for sport, own in by_sport.items()},
        hours=_hours(week),
        tss=None if tss is None else round(tss, 1),
        hours_vs_avg_pct=_vs_avg_pct(secs, bg_secs) if enough_history else None,
        tss_vs_avg_pct=_vs_avg_pct(tss, bg_tss) if enough_history else None,
        grown_axes=grown,
    )

"""Tests for data/load_progression.py — which axis of load grew, per sport."""

from datetime import date, timedelta

import pytest

from data.load_progression import SessionLoad, compute_load_progression

WEEK = date(2026, 6, 1)  # Monday
LONG_AGO = date(2025, 1, 1)


def _s(weeks_ago: int = 0, *, sport="Run", minutes: int | None = 60, tss: float | None = 50, race=False, day=0):
    return SessionLoad(
        day=WEEK - timedelta(weeks=weeks_ago) + timedelta(days=day),
        sport=sport,
        secs=None if minutes is None else minutes * 60,
        tss=tss,
        is_race=race,
    )


def _background(sport="Run", sessions=3, **kw):
    return [_s(w, sport=sport, day=d, **kw) for w in range(1, 5) for d in range(sessions)]


def _compute(week, background=None, history_start=LONG_AGO):
    return compute_load_progression(WEEK, week, _background() if background is None else background, history_start)


def test_same_week_grows_nothing():
    res = _compute([_s(), _s(), _s()])
    assert res.grown_axes == {"Run": []}
    assert res.flags == {}
    assert (res.hours, res.tss, res.hours_vs_avg_pct, res.tss_vs_avg_pct) == (3.0, 150.0, 0, 0)


def test_extra_session_is_one_axis_despite_more_hours():
    res = _compute([_s()] * 4)
    assert res.hours_vs_avg_pct == 33
    assert res.grown_axes == {"Run": ["frequency"]}
    assert res.flags == {}


def test_two_axes_raise_flag():
    res = _compute([_s(), _s(), _s(), _s(minutes=90, tss=75)])
    assert res.flags == {"Run": ["frequency", "duration"]}


@pytest.mark.parametrize(
    "base_min, week_min, grew",
    [(60, 74, False), (60, 75, True), (200, 219, False), (200, 220, True)],
)
def test_duration_needs_both_relative_and_absolute_growth(base_min, week_min, grew):
    week = [_s(minutes=week_min, tss=week_min)]
    res = _compute(week, _background(sessions=1, minutes=base_min, tss=base_min))
    assert ("duration" in res.grown_axes["Run"]) is grew


@pytest.mark.parametrize("tss, grew", [(54, False), (55, True), (56, True)])
def test_intensity_threshold(tss, grew):
    res = _compute([_s(tss=tss)] * 3)
    assert ("intensity" in res.grown_axes["Run"]) is grew


@pytest.mark.parametrize("minutes", range(20, 241, 20))
def test_exact_intensity_growth_is_not_lost_to_float_noise(minutes):
    week = [_s(minutes=minutes, tss=55 * minutes / 60)]
    assert "intensity" in _compute(week, _background(sessions=1)).grown_axes["Run"]


def test_week_after_rest_is_compared_with_max():
    background = [_s(4, minutes=90, tss=90)] + [_s(w, minutes=60, tss=50) for w in (1, 2, 3)]
    # Above the average of every axis (67.5 min, 52.5 TSS/h), below its max.
    assert _compute([_s(minutes=85, tss=84)], background).grown_axes == {"Run": []}


def test_race_week_is_not_judged_but_totals_stay():
    res = _compute([_s(), _s(race=True)])
    assert res.grown_axes is None
    assert res.flags == {}
    assert res.hours == 2.0


def test_background_race_does_not_mute_growth():
    background = _background() + [_s(2, minutes=110, tss=160, race=True)]
    res = _compute([_s(), _s(), _s(minutes=90, tss=100)], background)
    assert res.flags == {"Run": ["duration", "intensity"]}


def test_short_history():
    res = _compute([_s()], history_start=WEEK - timedelta(weeks=4) + timedelta(days=1))
    assert res.grown_axes is None
    assert res.hours_vs_avg_pct is None
    assert _compute([_s()], history_start=None).grown_axes is None


def test_new_sport_and_other_sports_are_not_judged():
    res = _compute([_s(), _s(sport="Ride"), _s(sport="Swim")])
    assert set(res.grown_axes) == {"Run"}
    assert res.hours_by_sport == {"Run": 1.0, "Ride": 1.0, "Swim": 1.0}


def test_missing_planned_tss_voids_tss_but_not_hours():
    res = _compute([_s(), _s(tss=None)])
    assert res.tss is None and res.tss_vs_avg_pct is None
    assert res.hours == 2.0
    assert "intensity" not in res.grown_axes["Run"]


def test_other_without_tss_keeps_total():
    assert _compute([_s(), _s(sport="Other", tss=None)]).tss == 50.0


def test_background_session_without_tss_keeps_comparison():
    assert _compute([_s()] * 3, _background() + [_s(1, tss=None)]).tss_vs_avg_pct == 0


def test_missing_duration_voids_hours():
    res = _compute([_s(), _s(minutes=None)])
    assert res.hours is None and res.hours_vs_avg_pct is None
    assert res.hours_by_sport == {"Run": None}


def test_background_week_with_missing_tss_stays_in_intensity_max():
    background = _background(sessions=2) + [_s(1, tss=65, day=3), _s(1, tss=None, day=4)]
    background = [s for s in background if s.day < WEEK - timedelta(weeks=1) or s.tss != 50]
    assert _compute([_s(tss=60)] * 2, background).grown_axes == {"Run": []}


def test_race_week_argument():
    assert _compute([_s(minutes=200, tss=400)] * 5, _background()).flags
    res = compute_load_progression(WEEK, [_s(minutes=200, tss=400)] * 5, _background(), LONG_AGO, race_week=True)
    assert res.grown_axes is None


def test_empty_week():
    res = _compute([])
    assert res.grown_axes == {}
    assert (res.hours, res.hours_vs_avg_pct) == (0.0, -100)


def test_sessions_outside_background_are_ignored():
    background = _background() + [_s(5, minutes=300), _s(0, minutes=300)]
    assert "duration" in _compute([_s(minutes=90, tss=75)], background).grown_axes["Run"]


def test_short_sessions_are_not_an_axis_but_count_in_hours():
    week = [_s()] * 3 + [_s(minutes=15, tss=30), _s(minutes=15, tss=30)]
    res = _compute(week)
    assert res.grown_axes == {"Run": []}
    assert res.hours == 3.5

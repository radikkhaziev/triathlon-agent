"""Tests for data/bike_readiness.py — signal status and verdict, mirror of `BikeReadinessCard`."""

import re
from pathlib import Path

import pytest

from data.bike_readiness import BIKE_TARGETS, DEFAULT_DISTANCE, RATIO_GREEN, RATIO_YELLOW, assess_bike_readiness

_CARD = Path(__file__).parents[2] / "webapp/src/pages/DashboardLoadTab.tsx"


def _assess(ctl=50.0, ride=3.0, status="green", n=5, distance="70.3"):
    return assess_bike_readiness(
        distance, ctl_bike=ctl, longest_ride_hours=ride, decoupling_status=status, decoupling_n=n
    )


@pytest.mark.parametrize(
    ("ctl", "expected"),
    [(50.0, "green"), (49.99, "yellow"), (40.0, "yellow"), (39.99, "red"), (0.0, "red"), (None, "insufficient")],
)
def test_volume_signal_boundaries(ctl, expected):
    """49.99 is shown as 100% but is still yellow: the ratio is not rounded."""
    assert _assess(ctl=ctl).volume == expected


@pytest.mark.parametrize(
    ("ride", "expected"),
    [(3.0, "green"), (2.99, "yellow"), (2.41, "yellow"), (2.4, "red"), (None, "insufficient")],
)
def test_long_ride_signal_boundaries(ride, expected):
    """2.4 / 3.0 is 0.7999999999999999 in floating point, on the card as well, so it is red."""
    assert _assess(ride=ride).long_ride == expected


@pytest.mark.parametrize(
    ("status", "n", "expected"),
    [("yellow", 1, "yellow"), ("green", 0, "insufficient"), (None, 0, "insufficient"), (None, 3, "insufficient")],
)
def test_durability_signal(status, n, expected):
    assert _assess(status=status, n=n).durability == expected


@pytest.mark.parametrize(
    ("kwargs", "verdict", "on_track", "available"),
    [
        ({}, "ready", 3, 3),
        ({"ride": None}, "ready", 2, 2),
        ({"ctl": 45.0}, "almost", 2, 3),
        ({"ctl": 45.0, "ride": 2.5, "status": "yellow"}, "almost", 0, 3),
        ({"ctl": 45.0, "ride": None}, "almost", 1, 2),
        # One red is enough. A yellow counts as on track here, as on the card.
        ({"ctl": 45.0, "ride": 1.0}, "building", 2, 3),
        ({"ctl": 0.0, "ride": 1.0, "status": "red"}, "building", 0, 3),
        ({"ctl": 0.0, "ride": None}, "building", 1, 2),
        # Two signals without data win over a red one.
        ({"ctl": 0.0, "ride": None, "status": None, "n": 0}, "insufficient_data", None, 1),
        ({"ctl": None, "ride": None, "status": None, "n": 0}, "insufficient_data", None, 0),
    ],
)
def test_verdict(kwargs, verdict, on_track, available):
    res = _assess(**kwargs)
    assert (res.verdict, res.signals_on_track, res.signals_available) == (verdict, on_track, available)


def test_targets_depend_on_the_distance():
    assert _assess(ctl=36.0, ride=1.5, distance="Olympic").verdict == "ready"
    assert _assess(ctl=36.0, ride=1.5, distance="70.3").verdict == "building"
    assert _assess(ctl=80.0, ride=5.0, distance="IM").verdict == "ready"


def test_constants_match_the_webapp_card():
    """The card and the chat have their own copy of the table. This test finds a change of only one of them."""
    src = _CARD.read_text(encoding="utf-8")
    table = src[src.index("const BR_TARGETS") : src.index("const BR_RATIO_GREEN")]
    rows = re.findall(r"'?([\w.]+)'?: \{ ctl: ([\d.]+), longRideH: ([\d.]+) \}", table)
    assert {name: (float(ctl), float(ride)) for name, ctl, ride in rows} == {
        name: (t.ctl, t.long_ride_hours) for name, t in BIKE_TARGETS.items()
    }
    assert float(re.search(r"BR_RATIO_GREEN = ([\d.]+)", src)[1]) == RATIO_GREEN
    assert float(re.search(r"BR_RATIO_YELLOW = ([\d.]+)", src)[1]) == RATIO_YELLOW
    assert f"useState<BRDistance>('{DEFAULT_DISTANCE}')" in src

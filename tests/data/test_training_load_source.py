"""Tests for ``training_load_source`` — what the TSS of an activity is based on (issue #532)."""

import pytest

from data.db import Activity
from data.utils import training_load_source


def _source(tss: float | None, load_order: str | None = None, **loads: int) -> str | None:
    return training_load_source(Activity(id="i1", icu_training_load=tss, **loads), load_order)


@pytest.mark.parametrize(
    ("loads", "expected"),
    [
        ({"power_load": 41, "hr_load": 38}, "power"),
        ({"power_load": 38, "hr_load": 41}, "hr"),
        ({"hr_load": 33, "pace_load": 41}, "pace"),
    ],
)
def test_the_load_equal_to_the_tss_is_the_source(loads, expected):
    assert _source(41.0, **loads) == expected


@pytest.mark.parametrize(
    ("load_order", "expected"),
    [(None, "power"), ("POWER_HR_PACE", "power"), ("HR_POWER_PACE", "hr"), ("PACE_HR_POWER", "hr")],
)
def test_load_order_decides_between_equal_power_and_hr(load_order, expected):
    assert _source(41.0, load_order, power_load=41, hr_load=41) == expected


@pytest.mark.parametrize(("load_order", "expected"), [(None, "power"), ("PACE_HR_POWER", "pace")])
def test_load_order_decides_between_three_equal_loads(load_order, expected):
    assert _source(41.0, load_order, power_load=41, hr_load=41, pace_load=41) == expected


def test_load_order_does_not_override_the_equal_load():
    assert _source(41.0, "HR_POWER_PACE", power_load=41, hr_load=38) == "power"


@pytest.mark.parametrize("loads", [{}, {"power_load": 52, "hr_load": 50}])
def test_no_equal_load_is_unknown(loads):
    """No fields (an old row) or a TSS edited by hand."""
    assert _source(32.0, **loads) == "unknown"


@pytest.mark.parametrize("tss", [None, 0.0])
def test_no_tss_has_no_source(tss):
    assert _source(tss, hr_load=0) is None

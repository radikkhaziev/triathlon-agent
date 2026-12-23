"""Tests for ``hrv_analysis_status`` — the stored status or the reason why there is no analysis."""

import pytest

from data.db import Activity, ActivityHrv
from data.utils import hrv_analysis_status


@pytest.mark.parametrize("status", ["processed", "no_rr_data", "too_short", "low_quality", "no_fit_file", "error"])
def test_stored_status_wins(status):
    row = ActivityHrv(activity_id="i1", activity_type="Run", processing_status=status)

    assert hrv_analysis_status(Activity(id="i1", type="Run", moving_time=60), row) == status


@pytest.mark.parametrize(
    ("sport", "moving_time", "expected"),
    [
        ("Other", 3600, "unsupported_type"),
        ("Swim", 60, "unsupported_type"),
        (None, 3600, "unsupported_type"),
        ("Run", None, "activity_too_short"),
        ("Run", 899, "activity_too_short"),
        ("Run", 900, "not_processed"),
        ("Ride", 3600, "not_processed"),
    ],
)
def test_reason_without_row(sport, moving_time, expected):
    assert hrv_analysis_status(Activity(id="i1", type=sport, moving_time=moving_time), None) == expected

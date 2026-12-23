"""Tests for dominant_zone() — actual_max_zone_time in training_log."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from data.metrics import dominant_zone

# Not from `tasks.utils`: it and `tasks.actors` import each other, and `tasks.actors` must load first.
from tasks.actors.training_log import compute_max_zone_sync

HR = [60, 1800, 600, 120, 30]


@pytest.mark.parametrize(
    "sport, zone_times, expected",
    [
        ("Run", {"hr": HR}, "Z2"),
        ("Run", {"hr": [1800, 600, 300, 120, 60, 30, 10]}, "Z1"),
        ("Run", {"hr": [0, 10, 20, 30, 40, 50, 2000]}, "Z7"),
        ("Run", {"hr": HR, "power": [9000, 0, 0, 0, 0, 0]}, "Z2"),
        ("Ride", {"power": [120, 300, 1200, 600, 60, 0, 0, 5000], "hr": HR}, "Z3"),
        ("Ride", {"power": [120, 300, 600, 1200, 60, 5000], "hr": HR}, "Z4"),
        ("Ride", {"hr": HR}, "Z2"),
        ("Swim", {"pace": [200, 400, 800, 100, 0, 0, 900], "hr": HR}, "Z7"),
        ("Swim", {"hr": HR}, "Z2"),
        (None, {"hr": HR}, "Z2"),
    ],
    ids=[
        "hr-5-zones",
        "hr-7-zones-first",
        "hr-7-zones-last",
        "run-ignores-power",
        "power-7-zones-and-sweet-spot",
        "power-5-zones-and-sweet-spot",
        "ride-without-power",
        "swim-pace-7-zones",
        "swim-without-pace",
        "no-sport",
    ],
)
def test_label_is_the_zone_number_of_the_athlete(sport, zone_times, expected):
    result = dominant_zone(sport, zone_times.get("hr"), zone_times.get("power"), zone_times.get("pace"))
    assert result == expected


def test_tie_takes_lower_zone():
    assert dominant_zone("Run", [0, 100, 500, 200, 500, 50, 0], None, None) == "Z3"


@pytest.mark.parametrize("hr", [None, [], [0] * 7, [None] * 5, [100, 200, 300]])
def test_no_label_without_usable_zones(hr):
    assert dominant_zone("Run", hr, None, None) is None


def test_missing_seconds_count_as_zero():
    assert dominant_zone("Run", [None, 100, None, 0, 0], None, None) == "Z2"


@pytest.mark.parametrize("found", [True, False])
def test_compute_max_zone_sync_reads_the_activity_detail(found):
    detail = SimpleNamespace(hr_zone_times=HR, power_zone_times=[0, 0, 0, 100, 0, 900], pace_zone_times=None)
    ctx = MagicMock()
    ctx.__enter__.return_value.get.return_value = detail if found else None
    with patch("tasks.utils.get_sync_session", return_value=ctx):
        assert compute_max_zone_sync("a1", sport="Ride") == ("Z4" if found else None)

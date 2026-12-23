"""Tests for the one-off script `scripts/recalc_max_zone.py` (#533)."""

import pytest
from sqlalchemy import select

from data.db import Activity, ActivityDetail, TrainingLog
from data.db.common import get_sync_session
from scripts.recalc_max_zone import main, recalc_max_zone

HR7 = [100, 1800, 600, 120, 30, 0, 0]

# id: (sport, stored label, detail fields or None, label after the script)
ROWS = {
    "run-shifted": ("Run", "Z1", {"hr_zone_times": HR7}, "Z2"),
    "run-5-zones": ("Run", "Z2", {"hr_zone_times": HR7[:5]}, "Z2"),
    "run-empty": ("Run", None, {"hr_zone_times": HR7}, "Z2"),
    "run-no-zones": ("Run", "Z3", {}, "Z3"),
    "run-no-detail": ("Run", "Z3", None, "Z3"),
    "ride-sweet-spot": ("Ride", "Z5", {"power_zone_times": [10, 20, 300, 20, 0, 900], "hr_zone_times": HR7}, "Z3"),
    "no-type": (None, "Z1", {"hr_zone_times": HR7}, "Z2"),
    "swim-shifted": ("Swim", "Z1", {"pace_zone_times": HR7}, "Z2"),
}


@pytest.fixture
def rows():
    with get_sync_session() as session:
        for aid, (sport, _, _, _) in ROWS.items():
            session.add(Activity(id=aid, user_id=1, start_date_local="2026-04-01", type=sport))
        session.flush()
        for aid, (sport, label, fields, _) in ROWS.items():
            if fields is not None:
                session.add(ActivityDetail(activity_id=aid, **fields))
            session.add(
                TrainingLog(
                    user_id=1,
                    date="2026-04-01",
                    sport=sport or "Other",
                    source="none",
                    actual_activity_id=aid,
                    actual_max_zone_time=label,
                )
            )
        session.commit()


def _stored() -> dict[str, str | None]:
    with get_sync_session() as session:
        stmt = select(TrainingLog.actual_activity_id, TrainingLog.actual_max_zone_time)
        return dict(session.execute(stmt).all())


def test_dry_run_counts_and_writes_nothing(rows):
    before = _stored()
    assert recalc_max_zone() == {
        ("Run", "Z1", "Z2"): 1,
        ("Run", None, "Z2"): 1,
        ("Ride", "Z5", "Z3"): 1,
        ("Swim", "Z1", "Z2"): 1,
        (None, "Z1", "Z2"): 1,
    }
    assert _stored() == before


def test_apply_writes_zone_numbers_and_is_idempotent(rows):
    recalc_max_zone(apply=True)
    assert _stored() == {aid: expected for aid, (_, _, _, expected) in ROWS.items()}
    assert not recalc_max_zone(apply=True)


def test_report_lists_every_change(rows, monkeypatch, capsys):
    """`Activity.type` can be NULL, and the report must still be printed."""
    monkeypatch.setattr("sys.argv", ["recalc_max_zone"])
    main()
    assert [line.strip() for line in capsys.readouterr().out.splitlines()] == [
        "1  no type: Z1 -> Z2",
        "1  Ride: Z5 -> Z3",
        "1  Run: empty -> Z2",
        "1  Run: Z1 -> Z2",
        "1  Swim: Z1 -> Z2",
        "Wrong labels: 4. Empty labels with zone times: 1.",
        "Dry run, nothing written. Add --apply to write.",
    ]

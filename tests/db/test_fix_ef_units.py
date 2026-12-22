"""Tests for the one-off script `scripts/fix_ef_units.py` (#534)."""

import pytest
from sqlalchemy import select

from data.db import Activity, ActivityDetail
from data.db.common import get_sync_session
from scripts.fix_ef_units import fix_ef_units

# id: (sport, average HR, detail fields, EF after the fix)
ROWS = {
    "ride-power": ("Ride", 140, {"pace": 8.0, "normalized_power": 200, "efficiency_factor": 1.43}, 1.43),
    "ride-speed": ("Ride", 150, {"pace": 8.0, "efficiency_factor": 3.2}, None),
    "ride-both": ("Ride", 150, {"pace": 8.0, "normalized_power": 200, "efficiency_factor": 3.2}, None),
    "ride-odd": ("Ride", 150, {"pace": 8.0, "efficiency_factor": 1.7}, 1.7),
    "ride-empty": ("Ride", 150, {"pace": 8.0}, None),
    "run-power": ("Run", 150, {"gap": 3.0, "pace": 2.5, "normalized_power": 300, "efficiency_factor": 2.0}, 1.2),
    "run-speed": ("Run", 150, {"pace": 3.0, "efficiency_factor": 1.2}, 1.2),
    "run-no-hr": ("Run", None, {"pace": 3.0, "efficiency_factor": 2.0}, None),
    "run-empty": ("Run", 150, {"pace": 3.0}, 1.2),
    "swim": ("Swim", 120, {"pace": 1.0, "efficiency_factor": 0.5}, None),
    "other": ("Other", 100, {"pace": 1.5, "efficiency_factor": 0.9}, None),
}


@pytest.fixture
def rows():
    with get_sync_session() as session:
        for aid, (sport, avg_hr, _, _) in ROWS.items():
            session.add(Activity(id=aid, user_id=1, start_date_local="2026-04-01", type=sport, average_hr=avg_hr))
        session.flush()
        for aid, (_, _, fields, _) in ROWS.items():
            session.add(ActivityDetail(activity_id=aid, **fields))
        session.commit()


def _stored() -> dict[str, float | None]:
    with get_sync_session() as session:
        return dict(session.execute(select(ActivityDetail.activity_id, ActivityDetail.efficiency_factor)).all())


def test_dry_run_counts_and_writes_nothing(rows):
    before = _stored()
    report = fix_ef_units()
    assert report.counts == {
        "Ride: cleared": 2,
        "Run: recalculated": 1,
        "Run: cleared": 1,
        "Run: filled": 1,
        "Swim: cleared": 1,
        "Other: cleared": 1,
    }
    assert report.run_values == [1.2, 1.2]
    assert report.kept_without_power == [("ride-odd", 1.7)]
    assert _stored() == before


def test_apply_leaves_one_unit_per_sport_and_is_idempotent(rows):
    fix_ef_units(apply=True)
    assert _stored() == {aid: expected for aid, (_, _, _, expected) in ROWS.items()}
    assert not fix_ef_units(apply=True).counts

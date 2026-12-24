"""Tests for the one-off script `scripts/strip_sweet_spot.py` (#556)."""

import pytest
from sqlalchemy import select

from data.db import Activity, ActivityDetail
from data.db.common import get_sync_session
from scripts.strip_sweet_spot import main, strip_sweet_spot

LIMITS7 = [55, 75, 90, 105, 120, 150, 999]
LIMITS5 = [55, 75, 90, 105, 999]
SECS7 = [1619, 556, 1027, 92, 4, 1, 8]
SECS5 = [600, 900, 300, 60, 10]

# id: (power_zone_times, power_zones, power_zone_times after the script)
ROWS = {
    "7-zones": ([*SECS7, 211], LIMITS7, SECS7),
    "5-zones": ([*SECS5, 120], LIMITS5, SECS5),
    "clean": (SECS7, LIMITS7, SECS7),
    "no-limits": ([*SECS7, 211], None, [*SECS7, 211]),
    "no-times": (None, LIMITS7, None),
}


@pytest.fixture
def rows():
    with get_sync_session() as session:
        for aid in ROWS:
            session.add(Activity(id=aid, user_id=1, start_date_local="2026-04-01", type="Ride"))
        session.flush()
        for aid, (times, limits, _) in ROWS.items():
            session.add(ActivityDetail(activity_id=aid, power_zone_times=times, power_zones=limits))
        session.commit()


def _stored() -> dict[str, list | None]:
    with get_sync_session() as session:
        return dict(session.execute(select(ActivityDetail.activity_id, ActivityDetail.power_zone_times)).all())


def test_dry_run_counts_and_writes_nothing(rows):
    before = _stored()
    report = strip_sweet_spot()
    assert report.counts == {(8, 7): 1, (6, 5): 1}
    assert report.skipped == [("no-limits", 8, 0)]
    assert _stored() == before


def test_apply_leaves_only_the_zones_and_is_idempotent(rows):
    strip_sweet_spot(apply=True)
    assert _stored() == {aid: expected for aid, (_, _, expected) in ROWS.items()}
    assert not strip_sweet_spot(apply=True).counts


def test_report(rows, monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["strip_sweet_spot"])
    main()
    assert [line.strip() for line in capsys.readouterr().out.splitlines()] == [
        "1  6 -> 5 values",
        "1  8 -> 7 values",
        "Rows with a sweet spot value: 2",
        "Rows that do not fit the rule, not changed: 1",
        "no-limits  8 values, 0 zones",
        "Dry run, nothing written. Add --apply to write.",
    ]

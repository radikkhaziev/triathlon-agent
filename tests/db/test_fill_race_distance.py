"""Tests for the one-off script `scripts/fill_race_distance.py` (#579)."""

import pytest
from sqlalchemy import select

from data.db import Activity, ActivityDetail, Race
from data.db.common import get_sync_session
from scripts.fill_race_distance import fill_race_distance, main

# activity: (moving time, stored (distance, pace), detail fields or None, (distance, pace) after the script)
ROWS = {
    "empty": (5400, (None, None), {"distance": 21230.0}, (21230.0, 254.4)),
    "empty-no-time": (None, (None, None), {"distance": 1500.0}, (1500.0, None)),
    "athlete": (5400, (21097.0, 256.0), {"distance": 21230.0}, (21097.0, 256.0)),
    "no-detail": (5400, (None, None), None, (None, None)),
    "detail-empty": (5400, (None, None), {}, (None, None)),
    "detail-zero": (5400, (None, None), {"distance": 0.0}, (None, None)),
}


@pytest.fixture
def races():
    with get_sync_session() as session:
        for aid, (moving_time, _, _, _) in ROWS.items():
            session.add(Activity(id=aid, user_id=1, start_date_local="2026-04-01", type="Run", moving_time=moving_time))
        session.flush()
        for aid, (_, (distance, pace), fields, _) in ROWS.items():
            if fields is not None:
                session.add(ActivityDetail(activity_id=aid, **fields))
            session.add(Race(user_id=1, activity_id=aid, name=aid, distance_m=distance, avg_pace_sec_km=pace))
            session.flush()  # the ids follow the order of ROWS
        session.commit()


def _stored() -> dict[str, tuple[float | None, float | None]]:
    with get_sync_session() as session:
        rows = session.execute(select(Race.activity_id, Race.distance_m, Race.avg_pace_sec_km)).all()
    return {aid: (distance, pace) for aid, distance, pace in rows}


def test_dry_run_reports_and_writes_nothing(races):
    before = _stored()
    assert [r[2:] for r in fill_race_distance()] == [("empty", 21230.0, 254.4), ("empty-no-time", 1500.0, None)]
    assert _stored() == before


def test_apply_fills_empty_distances_and_is_idempotent(races):
    assert len(fill_race_distance(apply=True)) == 2
    assert _stored() == {aid: expected for aid, (_, _, _, expected) in ROWS.items()}
    assert fill_race_distance(apply=True) == []


@pytest.mark.parametrize(
    "args, last_line, written",
    [([], "Dry run, nothing written. Add --apply to write.", False), (["--apply"], "Written.", True)],
)
def test_report_lists_every_record(races, monkeypatch, capsys, args, last_line, written):
    ids = {r.activity_id: r.race_id for r in fill_race_distance()}
    monkeypatch.setattr("sys.argv", ["fill_race_distance", *args])
    main()
    assert (_stored()["empty"] == (21230.0, 254.4)) is written
    assert capsys.readouterr().out.splitlines() == [
        f"race {ids['empty']}  user 1  activity empty: 21230 m, 254.4 s/km",
        f"race {ids['empty-no-time']}  user 1  activity empty-no-time: 1500 m, no pace",
        "Race records without a distance that can be filled: 2.",
        last_line,
    ]

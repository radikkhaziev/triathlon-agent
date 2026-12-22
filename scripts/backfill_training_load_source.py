"""Backfill the load fields of old activities, so that they show the TSS source (issue #532).

The list endpoint returns `power_load`, `hr_load` and the other fields, so one request covers
a year of one athlete. Only stored activities are updated. The script starts no actors and
sends no messages. It is safe to run it again: a row that is already equal is not changed.

The TSS is updated together with the loads. An old row can keep a TSS that Intervals.icu
calculated again later, and such a TSS is equal to no load. `new TSS` counts these rows.

Usage (in docker):

    docker compose run --rm api python scripts/backfill_training_load_source.py [--user-id 1]
"""

import argparse
import time
from datetime import date, timedelta

import httpx
from sqlalchemy import func, select

from data.db import Activity, get_sync_session
from data.intervals.client import IntervalsAccessError, IntervalsRateLimitError, IntervalsSyncClient
from data.intervals.dto import ActivityDTO

_WINDOW = timedelta(days=365)
_PAUSE_SEC = 0.2  # the API allows 10 requests per second for one IP


def _periods(user_id: int | None) -> list[tuple[int, date, date]]:
    """(user_id, oldest, newest) of the activities that have a TSS."""
    query = (
        select(Activity.user_id, func.min(Activity.start_date_local), func.max(Activity.start_date_local))
        .where(Activity.icu_training_load > 0)
        .group_by(Activity.user_id)
        .order_by(Activity.user_id)
    )
    if user_id is not None:
        query = query.where(Activity.user_id == user_id)
    with get_sync_session() as session:
        return [
            (uid, date.fromisoformat(oldest), date.fromisoformat(newest))
            for uid, oldest, newest in session.execute(query)
        ]


def _update(user_id: int, activities: list[ActivityDTO]) -> tuple[int, int, float]:
    """Returns the number of changed rows, the number of rows with a new TSS, and the change of the TSS sum."""
    # A record without any load is a stub, see `Activity.save_bulk`.
    incoming = {a.id: a for a in activities if (a.power_load, a.hr_load, a.pace_load) != (None, None, None)}
    changed = new_tss = 0
    tss_delta = 0.0
    with get_sync_session() as session:
        rows = session.scalars(select(Activity).where(Activity.user_id == user_id, Activity.id.in_(incoming)))
        for row in rows:
            a = incoming[row.id]
            if a.icu_training_load is not None and a.icu_training_load != row.icu_training_load:
                new_tss += 1
                tss_delta += a.icu_training_load - (row.icu_training_load or 0)
                row.icu_training_load = a.icu_training_load
            for name in Activity.LOAD_SOURCE_FIELDS:
                setattr(row, name, getattr(a, name))
            changed += session.is_modified(row)
        session.commit()
    return changed, new_tss, tss_delta


def _backfill_user(user_id: int, oldest: date, newest: date) -> tuple[int, int, float]:
    totals = (0, 0, 0.0)
    with IntervalsSyncClient.for_user(user_id) as client:
        while oldest <= newest:
            end = min(oldest + _WINDOW, newest)
            counts = _update(user_id, client.get_activities(oldest=oldest, newest=end))
            totals = tuple(map(sum, zip(totals, counts)))
            oldest = end + timedelta(days=1)
            time.sleep(_PAUSE_SEC)
    return totals


def backfill(user_id: int | None = None) -> None:
    for uid, oldest, newest in _periods(user_id):
        try:
            changed, new_tss, tss_delta = _backfill_user(uid, oldest, newest)
        except IntervalsRateLimitError as e:
            print(f"user {uid}: rate limit, stopped. Run the script again later: {e}")
            return
        except (IntervalsAccessError, httpx.HTTPError) as e:
            print(f"user {uid}: skipped: {e}")
            continue
        print(f"user {uid}: {oldest}..{newest}, updated {changed}, new TSS {new_tss} (sum {tss_delta:+.0f})")


def main() -> None:
    parser = argparse.ArgumentParser(description="Backfill the load fields of activities from Intervals.icu")
    parser.add_argument("--user-id", type=int, default=None, help="one user (default: all users)")
    backfill(parser.parse_args().user_id)


if __name__ == "__main__":
    main()

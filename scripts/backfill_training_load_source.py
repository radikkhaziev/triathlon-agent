"""Backfill the load fields of old activities, so that they show the TSS source (issue #532).

The list endpoint returns `power_load`, `hr_load` and the other fields, so one request covers
a year of one athlete. Only stored activities without any load are updated. The script starts
no actors and sends no messages. It is safe to run it again.

The stored TSS is not changed. `other TSS` counts the updated rows whose TSS in Intervals.icu is
now different: their source can stay unknown.

Usage (in docker):

    docker compose run --rm api python scripts/backfill_training_load_source.py [--user-id 1]
"""

import argparse
import time
from datetime import date, timedelta

import httpx
from sqlalchemy import func, select, update

from data.db import Activity, get_sync_session
from data.intervals.client import IntervalsAccessError, IntervalsRateLimitError, IntervalsSyncClient
from data.intervals.dto import ActivityDTO

_WINDOW = timedelta(days=365)
_PAUSE_SEC = 0.2  # the API allows 10 requests per second for one IP
_WITHOUT_LOADS = (Activity.power_load.is_(None), Activity.hr_load.is_(None), Activity.pace_load.is_(None))


def _periods(user_id: int | None) -> list[tuple[int, date, date]]:
    """(user_id, oldest, newest) of the activities that have a TSS and no loads."""
    query = (
        select(Activity.user_id, func.min(Activity.start_date_local), func.max(Activity.start_date_local))
        .where(Activity.icu_training_load > 0, *_WITHOUT_LOADS)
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


def _update(user_id: int, activities: list[ActivityDTO]) -> tuple[int, int]:
    """Returns the number of updated rows, and how many of them have another TSS in Intervals.icu."""
    updated = other_tss = 0
    with get_sync_session() as session:
        for a in activities:
            if a.power_load is None and a.hr_load is None and a.pace_load is None:
                continue
            stored_tss = session.execute(
                update(Activity)
                .where(Activity.id == a.id, Activity.user_id == user_id, *_WITHOUT_LOADS)
                .values({name: getattr(a, name) for name in Activity.LOAD_SOURCE_FIELDS})
                .returning(Activity.icu_training_load)
            ).all()
            updated += len(stored_tss)
            other_tss += sum(tss != a.icu_training_load for (tss,) in stored_tss)
        session.commit()
    return updated, other_tss


def _backfill_user(user_id: int, oldest: date, newest: date) -> tuple[int, int]:
    updated = other_tss = 0
    with IntervalsSyncClient.for_user(user_id) as client:
        while oldest <= newest:
            end = min(oldest + _WINDOW, newest)
            counts = _update(user_id, client.get_activities(oldest=oldest, newest=end))
            updated, other_tss = updated + counts[0], other_tss + counts[1]
            oldest = end + timedelta(days=1)
            time.sleep(_PAUSE_SEC)
    return updated, other_tss


def backfill(user_id: int | None = None) -> None:
    for uid, oldest, newest in _periods(user_id):
        try:
            updated, other_tss = _backfill_user(uid, oldest, newest)
        except IntervalsRateLimitError as e:
            print(f"user {uid}: rate limit, stopped. Run the script again later: {e}")
            return
        except (IntervalsAccessError, httpx.HTTPError) as e:
            print(f"user {uid}: skipped: {e}")
            continue
        print(f"user {uid}: {oldest}..{newest}, updated {updated}, other TSS {other_tss}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Backfill the load fields of activities from Intervals.icu")
    parser.add_argument("--user-id", type=int, default=None, help="one user (default: all users)")
    backfill(parser.parse_args().user_id)


if __name__ == "__main__":
    main()

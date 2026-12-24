"""One-off recalculation of stored `training_log.actual_max_zone_time` labels (#533).

Before #533 the label was one zone too low for an activity with 7 zones, and the sweet spot
counted as a power zone. This applies `dominant_zone` to the zone times in `activity_details`.
A row without usable zone times keeps its label.

Without `--apply` it only prints the report. The old values are not kept, so make a backup
first (`scripts/db_backup.sh`). Run it right after the deploy. A second run changes nothing.

Since #556, run `scripts.strip_sweet_spot --apply` first. Before it, stored power zone times can
still contain the sweet spot, and this script would count it as a zone.

    docker compose run --rm api python -m scripts.recalc_max_zone
    docker compose run --rm api python -m scripts.recalc_max_zone --apply
"""

import argparse
from collections import Counter

from sqlalchemy import select, update

from data.db import Activity, ActivityDetail, TrainingLog
from data.db.common import get_sync_session
from data.metrics import dominant_zone


def recalc_max_zone(apply: bool = False) -> Counter:
    """Count the changes by (sport, old label, new label); write them only with `apply`."""
    counts: Counter = Counter()
    changes: list[dict] = []
    stmt = (
        select(
            TrainingLog.id,
            Activity.type,
            TrainingLog.actual_max_zone_time,
            ActivityDetail.hr_zone_times,
            ActivityDetail.power_zone_times,
            ActivityDetail.pace_zone_times,
        )
        .join(Activity, Activity.id == TrainingLog.actual_activity_id)
        .join(ActivityDetail, ActivityDetail.activity_id == Activity.id)
    )
    if apply:  # a worker must not change the same row between the read and the write
        stmt = stmt.with_for_update(of=TrainingLog)

    with get_sync_session() as session:
        for log_id, sport, old, hr, power, pace in session.execute(stmt).all():
            new = dominant_zone(sport, hr, power, pace)
            if new is None or new == old:
                continue
            counts[(sport, old, new)] += 1
            changes.append({"id": log_id, "actual_max_zone_time": new})

        if apply and changes:
            session.execute(update(TrainingLog), changes)
            session.commit()
    return counts


def main() -> None:
    parser = argparse.ArgumentParser(description="Recalculate the stored labels of the dominant zone (#533)")
    parser.add_argument("--apply", action="store_true", help="write the changes (default: only print the report)")
    args = parser.parse_args()

    counts = recalc_max_zone(apply=args.apply)
    # The sport and the old label can be None.
    for (sport, old, new), n in sorted(counts.items(), key=lambda item: [part or "" for part in item[0]]):
        print(f"{n:6d}  {sport or 'no type'}: {old or 'empty'} -> {new}")
    filled = sum(n for (_, old, _), n in counts.items() if old is None)
    print(f"Wrong labels: {counts.total() - filled}. Empty labels with zone times: {filled}.")
    print("Written." if args.apply else "Dry run, nothing written. Add --apply to write.")


if __name__ == "__main__":
    main()

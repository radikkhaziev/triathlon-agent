"""One-off removal of the sweet spot from stored `activity_details.power_zone_times` (#556).

Before #556 the array had one value more than the athlete has power zones: the last value was
the sweet spot, and its time is already counted in the zones. This removes the last value where
`power_zone_times` is exactly one longer than `power_zones`. Other rows are not changed.

Without `--apply` it only prints the report. The old values are not kept, so make a backup
first (`scripts/db_backup.sh`). Run it right after the deploy, and before any run of
`scripts.recalc_max_zone`. A second run changes nothing.

    docker compose run --rm api python -m scripts.strip_sweet_spot
    docker compose run --rm api python -m scripts.strip_sweet_spot --apply
"""

import argparse
from collections import Counter
from dataclasses import dataclass, field

from sqlalchemy import select, update

from data.db import ActivityDetail
from data.db.common import get_sync_session


@dataclass
class Report:
    # (number of values before, after): rows
    counts: Counter = field(default_factory=Counter)
    # (activity_id, number of values, number of zones) of rows that do not fit the rule. Not changed.
    # As many values as zones is the correct state, so such a row is not listed.
    skipped: list[tuple[str, int, int]] = field(default_factory=list)


def strip_sweet_spot(apply: bool = False) -> Report:
    """Report the rows with a sweet spot value; remove it only with `apply`."""
    report = Report()
    changes: list[dict] = []
    stmt = select(ActivityDetail.activity_id, ActivityDetail.power_zone_times, ActivityDetail.power_zones)
    if apply:  # a worker must not save the same activity between the read and the write
        stmt = stmt.with_for_update()

    with get_sync_session() as session:
        for activity_id, times, zones in session.execute(stmt).all():
            if not times:
                continue
            n_times, n_zones = len(times), len(zones or [])
            if n_zones and n_times == n_zones + 1:
                report.counts[(n_times, n_zones)] += 1
                changes.append({"activity_id": activity_id, "power_zone_times": times[:-1]})
            elif n_times != n_zones:
                report.skipped.append((activity_id, n_times, n_zones))

        if apply and changes:
            session.execute(update(ActivityDetail), changes)
            session.commit()
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="Remove the sweet spot from the stored power zone times (#556)")
    parser.add_argument("--apply", action="store_true", help="write the changes (default: only print the report)")
    args = parser.parse_args()

    report = strip_sweet_spot(apply=args.apply)
    for (before, after), n in sorted(report.counts.items()):
        print(f"{n:6d}  {before} -> {after} values")
    print(f"Rows with a sweet spot value: {report.counts.total()}")
    print(f"Rows that do not fit the rule, not changed: {len(report.skipped)}")
    for activity_id, n_times, n_zones in report.skipped:
        print(f"        {activity_id}  {n_times} values, {n_zones} zones")
    print("Written." if args.apply else "Dry run, nothing written. Add --apply to write.")


if __name__ == "__main__":
    main()

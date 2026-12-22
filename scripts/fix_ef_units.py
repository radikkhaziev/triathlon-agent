"""One-off fix of stored `activity_details.efficiency_factor` values (#534).

Before #534 the column mixed two units: W/bpm from Intervals.icu and our speed / HR fallback,
which was written for every sport. This leaves one unit per sport, as `ActivityDetail.save` does:

- Ride: NULL if the value is speed / HR, otherwise not changed;
- Run: speed (GAP, else pace) / average HR, in m/min per beat;
- Swim, Other: NULL.

Without `--apply` it only prints the report. The old values are not kept, so make a backup
first (`scripts/db_backup.sh`). Run it right after the deploy. A second run changes nothing.

    docker compose run --rm api python -m scripts.fix_ef_units
    docker compose run --rm api python -m scripts.fix_ef_units --apply
"""

import argparse
from collections import Counter
from dataclasses import dataclass, field

from sqlalchemy import select, update

from data.db import Activity, ActivityDetail
from data.db.activity import run_efficiency_factor
from data.db.common import get_sync_session


@dataclass
class Report:
    counts: Counter = field(default_factory=Counter)
    # New values of runs: about 1.0-1.5 is usual. A value above 10 means a wrong unit of pace.
    run_values: list[float] = field(default_factory=list)
    # (activity_id, EF) of rides without power whose value is not speed / HR. Not changed.
    kept_without_power: list[tuple[str, float]] = field(default_factory=list)


def _differs(a: float | None, b: float | None) -> bool:
    if a is None or b is None:
        return a is not b
    return abs(a - b) > 1e-6


def fix_ef_units(apply: bool = False) -> Report:
    """Report the changes by sport; write them only with `apply`."""
    report = Report()
    changes: list[dict] = []
    stmt = select(
        ActivityDetail.activity_id,
        Activity.type,
        Activity.average_hr,
        ActivityDetail.gap,
        ActivityDetail.pace,
        ActivityDetail.normalized_power,
        ActivityDetail.efficiency_factor,
    ).join(Activity, Activity.id == ActivityDetail.activity_id)
    if apply:  # a worker must not save the same activity between the read and the write
        stmt = stmt.with_for_update(of=ActivityDetail)

    with get_sync_session() as session:
        for activity_id, sport, avg_hr, gap, pace, power, old in session.execute(stmt).all():
            speed_ef = run_efficiency_factor(gap, pace, avg_hr)
            if sport == "Run":
                new = speed_ef
            elif sport == "Ride" and _differs(old, speed_ef):
                new = old
                if old is not None and power is None:
                    report.kept_without_power.append((activity_id, old))
            else:
                new = None

            if not _differs(old, new):
                continue
            kind = "filled" if old is None else "cleared" if new is None else "recalculated"
            report.counts[f"{sport}: {kind}"] += 1
            if new is not None:
                report.run_values.append(new)
            changes.append({"activity_id": activity_id, "efficiency_factor": new})

        if apply and changes:
            session.execute(update(ActivityDetail), changes)
            session.commit()
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="Bring stored EF values to one unit per sport (#534)")
    parser.add_argument("--apply", action="store_true", help="write the changes (default: only print the report)")
    args = parser.parse_args()

    report = fix_ef_units(apply=args.apply)
    for name, n in sorted(report.counts.items()):
        print(f"{n:6d}  {name}")
    if report.run_values:
        print(f"New values of runs: min {min(report.run_values):.3f}, max {max(report.run_values):.3f}")
    print(f"Rides without power, value is not speed / HR, not changed: {len(report.kept_without_power)}")
    for activity_id, ef in report.kept_without_power:
        print(f"        {activity_id}  {ef}")
    print("Written." if args.apply else "Dry run, nothing written. Add --apply to write.")


if __name__ == "__main__":
    main()

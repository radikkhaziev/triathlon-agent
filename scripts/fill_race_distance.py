"""One-off fill of the race records that have no distance (#579).

Before #579 a race record created before the activity details stayed without a distance and an
average pace. This takes them from `activity_details` with `Race.fill_distance`. A record that
has a distance does not change.

Without `--apply` it only prints the report. The old values are empty, so keep the report: to
undo the change, clear the two fields of these records. A second run changes nothing.

    docker compose run --rm api python -m scripts.fill_race_distance
    docker compose run --rm api python -m scripts.fill_race_distance --apply
"""

import argparse
from typing import NamedTuple

from sqlalchemy import select

from data.db import Activity, ActivityDetail, Race
from data.db.common import get_sync_session


class FilledRace(NamedTuple):
    race_id: int
    user_id: int
    activity_id: str
    distance_m: float
    avg_pace_sec_km: float | None


def fill_race_distance(apply: bool = False) -> list[FilledRace]:
    """List the records that get a distance; write them only with `apply`."""
    stmt = (
        select(Race, Activity.moving_time, ActivityDetail.distance)
        .join(Activity, Activity.id == Race.activity_id)
        .join(ActivityDetail, ActivityDetail.activity_id == Activity.id)
        .where(Race.distance_m.is_(None), ActivityDetail.distance > 0)
        .order_by(Race.id)
    )
    if apply:  # the athlete must not set a distance between the read and the write
        stmt = stmt.with_for_update(of=Race)

    filled = []
    with get_sync_session() as session:
        for race, moving_time, distance in session.execute(stmt).all():
            if race.fill_distance(distance, moving_time):
                filled.append(
                    FilledRace(race.id, race.user_id, race.activity_id, race.distance_m, race.avg_pace_sec_km)
                )
        if apply:
            session.commit()
    return filled


def main() -> None:
    parser = argparse.ArgumentParser(description="Fill the race records that have no distance (#579)")
    parser.add_argument("--apply", action="store_true", help="write the changes (default: only print the report)")
    args = parser.parse_args()

    filled = fill_race_distance(apply=args.apply)
    for r in filled:
        pace = f"{r.avg_pace_sec_km} s/km" if r.avg_pace_sec_km is not None else "no pace"
        print(f"race {r.race_id}  user {r.user_id}  activity {r.activity_id}: {r.distance_m:.0f} m, {pace}")
    print(f"Race records without a distance that can be filled: {len(filled)}.")
    print("Written." if args.apply else "Dry run, nothing written. Add --apply to write.")


if __name__ == "__main__":
    main()

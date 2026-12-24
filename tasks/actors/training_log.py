"""Dramatiq actors — training log lifecycle: PRE + ACTUAL (same day), POST (next day)."""

import logging
from dataclasses import dataclass
from datetime import timedelta

import dramatiq
from pydantic import validate_call
from sqlalchemy import select
from sqlalchemy.orm import Session

from data.db import (
    Activity,
    ActivityDetail,
    ActivityHrv,
    AiWorkout,
    HrvAnalysis,
    Race,
    RhrAnalysis,
    ScheduledWorkout,
    TrainingLog,
    User,
    UserDTO,
    Wellness,
    get_sync_session,
)
from data.metrics import dominant_zone
from tasks.dto import DateDTO
from tasks.utils import detect_compliance

logger = logging.getLogger(__name__)


def _build_pre_kwargs(user_id: int, dt, wellness_row) -> dict:
    """Build pre-context kwargs from wellness/HRV/RHR data."""
    hrv_flatt = HrvAnalysis.get(user_id=user_id, dt=dt, algorithm="flatt_esco")
    rhr_row = RhrAnalysis.get(user_id=user_id, dt=dt)

    hrv_status = hrv_flatt.status if hrv_flatt else "insufficient_data"
    hrv_7d = hrv_flatt.rmssd_7d if hrv_flatt else 0
    hrv_today = float(wellness_row.hrv) if wellness_row.hrv else 0
    hrv_delta = ((hrv_today - hrv_7d) / hrv_7d * 100) if hrv_today and hrv_7d else 0.0
    tsb = (wellness_row.ctl - wellness_row.atl) if wellness_row.ctl is not None and wellness_row.atl is not None else 0

    yesterday = dt - timedelta(days=1)
    ra = None
    for h in ActivityHrv.get_for_date(user_id, yesterday):
        if h.ra_pct is not None:
            ra = h.ra_pct
            break

    return dict(
        pre_recovery_score=wellness_row.recovery_score,
        pre_recovery_category=wellness_row.recovery_category,
        pre_hrv_status=hrv_status,
        pre_hrv_delta_pct=round(hrv_delta, 1),
        pre_rhr_today=rhr_row.rhr_today if rhr_row else None,
        pre_rhr_status=rhr_row.status if rhr_row else None,
        pre_tsb=round(tsb, 1),
        pre_ctl=wellness_row.ctl,
        pre_atl=wellness_row.atl,
        pre_ra_pct=ra,
        pre_sleep_score=wellness_row.sleep_score,
    )


@dataclass
class _PlanSlot:
    """One planned workout of the day. At most one activity can take it."""

    sport: str | None
    event_ids: set[int]  # Intervals.icu events; empty for an AI workout without an event
    names: set[str | None]
    plan_kwargs: dict


def _match_adaptations(workouts: list[ScheduledWorkout], ai_workouts: list[AiWorkout]) -> dict[int, AiWorkout]:
    """Adapted AI workouts by the ID of the original event.

    An adaptation is a new event next to the original, and ``intervals_id`` is the new event. The
    link to the original is not stored: it is the first event of the sport, preferably without an
    AI workout. If there is none, the event of the adaptation is used as the original.
    """
    adapted = [a for a in ai_workouts if "adapted" in (a.rationale or "").lower()]
    own_events = {a.intervals_id for a in adapted}
    ai_events = {a.intervals_id for a in ai_workouts}
    originals = sorted((w for w in workouts if w.id not in own_events), key=lambda w: (w.id in ai_events, w.id))

    matched = {}
    for ai in adapted:
        own = [w for w in workouts if w.id == ai.intervals_id]
        original = next((w for w in originals + own if w.type == ai.sport and w.id not in matched), None)
        if original:
            matched[original.id] = ai
    return matched


def _build_slots(workouts: list[ScheduledWorkout], ai_workouts: list[AiWorkout]) -> list[_PlanSlot]:
    """One slot per calendar event, then one per AI workout that has no event on this day.

    An AI workout pushed to Intervals.icu is in both lists, so it shares the slot of its event.
    An adaptation shares the slot of the original workout, together with its own event.
    An event that is not in our calendar can be a late sync, so its AI workout has a slot. The slot
    keeps the event ID: the paired activity can come before the event.
    """
    workouts = sorted(workouts, key=lambda w: w.id)
    ai_workouts = sorted(ai_workouts, key=lambda a: a.id)
    adaptations = _match_adaptations(workouts, ai_workouts)
    merged_events = {a.intervals_id for event_id, a in adaptations.items() if a.intervals_id != event_id}
    event_names = {w.id: w.name for w in workouts}
    linked = {a.intervals_id: a for a in ai_workouts}

    slots = []
    for w in workouts:
        if w.id in merged_events:
            continue
        ai = linked.get(w.id)
        adapted = adaptations.get(w.id)
        slot = _PlanSlot(
            sport=w.type,
            event_ids={w.id},
            names={w.name},
            plan_kwargs=dict(
                source="adapted" if adapted else "humango",
                original_name=w.name,
                original_description=(w.description or "")[: TrainingLog.ORIGINAL_DESCRIPTION_MAX_LEN],
                original_duration_sec=w.moving_time,
                adapted_name=adapted.name if adapted else None,
                adapted_description=adapted.description if adapted else None,
                adapted_duration_sec=(adapted.duration_minutes * 60) if adapted and adapted.duration_minutes else None,
                adaptation_reason=adapted.rationale if adapted else None,
            ),
        )
        for a in (ai, adapted):
            if a:
                slot.names.add(a.name)
            if a and a.intervals_id:
                slot.event_ids.add(a.intervals_id)
            if a and a.intervals_id in event_names:
                slot.names.add(event_names[a.intervals_id])
        slots.append(slot)
    for a in ai_workouts:
        if a.intervals_id in event_names or a in adaptations.values():
            continue
        slots.append(
            _PlanSlot(
                sport=a.sport,
                event_ids={a.intervals_id} if a.intervals_id else set(),
                names={a.name},
                plan_kwargs=dict(
                    source="ai",
                    original_name=a.name,
                    original_duration_sec=(a.duration_minutes or 0) * 60,
                ),
            )
        )
    return slots


def _free_slots(slots: list[_PlanSlot], logs: list[TrainingLog], activities: list[Activity]) -> list[_PlanSlot]:
    """Slots that the existing log rows of the day do not hold.

    The log does not store the event ID. A row holds the slot with its sport and name; the
    paired events tell two workouts with the same name apart. If neither matches, the workout
    was renamed or deleted: only a row without a pairing then holds any slot of its sport.
    """
    paired = {a.id: a.paired_event_id for a in activities if a.paired_event_id}
    all_names = {(s.sport, name) for s in slots for name in s.names}
    free = list(slots)
    unmatched = []
    for log in logs:
        if log.source == "none":
            continue
        event_id = paired.get(log.actual_activity_id)
        other_events = {e for activity_id, e in paired.items() if activity_id != log.actual_activity_id}
        same_sport = [s for s in free if s.sport == log.sport]
        by_name = [s for s in same_sport if log.original_name in s.names]
        # Leave a workout to the activity that is paired with it.
        by_name.sort(key=lambda s: (event_id not in s.event_ids, bool(s.event_ids & other_events)))
        by_event = [s for s in same_sport if event_id in s.event_ids]
        match = next(iter(by_name + by_event), None)
        if match:
            free.remove(match)
        elif event_id is None and (log.sport, log.original_name) not in all_names:
            unmatched.append(log)
    for log in unmatched:
        slot = next((s for s in free if s.sport == log.sport), None)
        if slot:
            free.remove(slot)
    return free


def _assign_slots(
    new_activities: list[Activity], slots: list[_PlanSlot], free: list[_PlanSlot]
) -> dict[str, _PlanSlot]:
    """Give the free slots to the new activities. Returns {activity_id: slot}.

    An activity that Intervals.icu paired with an event of this day can take only that event:
    the second part of a ride must not take another planned ride. The other activities take
    any slot of their sport that is left. The longest activity goes first.
    """
    free = list(free)
    events = {(event_id, s.sport) for s in slots for event_id in s.event_ids}
    by_duration = sorted(new_activities, key=lambda a: a.moving_time or 0, reverse=True)
    paired = [a for a in by_duration if (a.paired_event_id, a.type) in events]
    others = [a for a in by_duration if (a.paired_event_id, a.type) not in events]

    assigned = {}
    for activity in paired + others:
        slot = next(
            (
                s
                for s in free
                if s.sport == activity.type and (activity in others or activity.paired_event_id in s.event_ids)
            ),
            None,
        )
        if slot:
            free.remove(slot)
            assigned[activity.id] = slot
    return assigned


def _zone_label(activity: Activity, detail: ActivityDetail | None) -> str | None:
    """Zone where the athlete spent the most time. None if there are no usable zone times (yet)."""
    if not detail:
        return None
    return dominant_zone(activity.type, detail.hr_zone_times, detail.power_zone_times, detail.pace_zone_times)


@dramatiq.actor(queue_name="default")
@validate_call
def actor_fill_training_log(user: UserDTO, dt: DateDTO):
    """Create a row with PRE + ACTUAL for each activity of the day that has no row yet.

    Runs for one day go one after another: each run locks the wellness row of the day. The activity
    that got the planned workout first keeps it. In an existing row only the zone label changes: the
    zone times can come after the row, and each change of the activity details starts a new run (#559).
    For the same reason a race record without a distance gets it from the details (#579). A day
    without a wellness row gets no new rows.

    All writes use the session that holds the locks: Postgres cannot detect a deadlock that
    goes through a second connection. The user row is locked first, as in ``erase_user_data``.
    """
    with get_sync_session() as session:
        session.execute(select(User.id).where(User.id == user.id).with_for_update(read=True, key_share=True))
        wellness_row = session.execute(
            select(Wellness).where(Wellness.user_id == user.id, Wellness.date == dt.isoformat()).with_for_update()
        ).scalar_one_or_none()
        count = _fill_training_log(user, dt, wellness_row, session)
        session.commit()
    if count:
        logger.info("Training log PRE+ACTUAL for user %d on %s: %d entries", user.id, dt, count)


def _fill_training_log(user: UserDTO, dt: DateDTO, wellness_row: Wellness | None, session: Session) -> int:
    """Add the missing rows of the day, update the zone labels and fill the empty race distances.

    Returns the number of new rows.
    """
    # The key share lock makes `Activity.delete_for_user` wait, so it also deletes the new row.
    activities = list(
        session.scalars(
            select(Activity)
            .where(Activity.user_id == user.id, Activity.start_date_local == dt.isoformat())
            .order_by(Activity.id)
            .with_for_update(read=True, key_share=True)
        )
    )
    activity_ids = [a.id for a in activities]
    details = {
        d.activity_id: d
        for d in session.scalars(select(ActivityDetail).where(ActivityDetail.activity_id.in_(activity_ids)))
    }
    # On any date: a row keeps the old date of a moved activity.
    logs = {
        log.actual_activity_id: log
        for log in session.scalars(
            select(TrainingLog).where(TrainingLog.user_id == user.id, TrainingLog.actual_activity_id.in_(activity_ids))
        )
    }

    new_activities = []
    for activity in activities:
        log = logs.get(activity.id)
        if log is None:
            new_activities.append(activity)
            continue
        label = _zone_label(activity, details.get(activity.id))
        if label:  # without usable zone times the row keeps its label
            log.actual_max_zone_time = label
    _fill_race_distances(user, activities, details, session)
    if not new_activities or not wellness_row:
        return 0

    pre_kwargs = _build_pre_kwargs(user.id, dt, wellness_row)
    slots = _build_slots(
        ScheduledWorkout.get_for_date(user.id, dt, session=session),
        AiWorkout.get_not_moved_for_date(user.id, dt, session=session),
    )
    free = _free_slots(slots, TrainingLog.get_for_date(user.id, dt, session=session), activities)
    assigned = _assign_slots(new_activities, slots, free)

    for activity in new_activities:
        slot = assigned.get(activity.id)
        plan_kwargs = slot.plan_kwargs if slot else dict(source="none")
        log = TrainingLog(
            user_id=user.id,
            date=dt.isoformat(),
            sport=activity.type,
            is_race=activity.is_race,
            race_id=_ensure_race_record(user, activity, wellness_row, session) if activity.is_race else None,
            actual_activity_id=activity.id,
            actual_sport=activity.type,
            actual_duration_sec=activity.moving_time,
            actual_avg_hr=activity.average_hr,
            actual_tss=activity.icu_training_load,
            actual_max_zone_time=_zone_label(activity, details.get(activity.id)),
            **plan_kwargs,
            **pre_kwargs,
        )
        log.compliance = detect_compliance(log, activity)
        session.add(log)
    return len(new_activities)


def _fill_race_distances(
    user: UserDTO, activities: list[Activity], details: dict[str, ActivityDetail], session: Session
) -> None:
    """Fill the race records of the day that have no distance.

    By activity, not by the log row: a record from `tag_race` has no link to the row. The lock
    keeps a distance that the athlete sets at the same time.
    """
    by_id = {a.id: a for a in activities}
    races = session.scalars(
        select(Race)
        .where(Race.user_id == user.id, Race.activity_id.in_(by_id), Race.distance_m.is_(None))
        .order_by(Race.id)  # the lock order of `scripts/fill_race_distance.py`
        .with_for_update()
    )
    for race in races:
        detail = details.get(race.activity_id)
        if detail:
            race.fill_distance(detail.distance, by_id[race.activity_id].moving_time)


def _ensure_race_record(user: UserDTO, activity: Activity, wellness_row: Wellness, session: Session) -> int:
    """Create Race record if not exists for a race activity. Returns race id."""
    existing = Race.get_by_activity(user.id, activity.id, session=session)
    if existing:
        return existing.id

    tsb = None
    if wellness_row and wellness_row.ctl is not None and wellness_row.atl is not None:
        tsb = round(wellness_row.ctl - wellness_row.atl, 1)

    race = Race(
        user_id=user.id,
        activity_id=activity.id,
        name=activity.type or "Race",
        race_type="C",
        finish_time_sec=activity.moving_time,
        race_day_ctl=wellness_row.ctl if wellness_row else None,
        race_day_atl=wellness_row.atl if wellness_row else None,
        race_day_tsb=tsb,
        race_day_recovery_score=wellness_row.recovery_score if wellness_row else None,
        race_day_weight=wellness_row.weight if wellness_row else None,
    )
    detail = session.get(ActivityDetail, activity.id)
    if detail:
        race.fill_distance(detail.distance, activity.moving_time)
    session.add(race)
    session.flush()

    logger.info("Race auto-created for user %d activity %s", user.id, activity.id)
    return race.id


@dramatiq.actor(queue_name="default")
@validate_call
def actor_fill_training_log_post(user: UserDTO, dt: DateDTO):
    """Fill POST outcome for yesterday's entries using today's wellness."""
    wellness_row = Wellness.get(user_id=user.id, dt=dt)
    if not wellness_row:
        return

    yesterday = dt - timedelta(days=1)
    targets = TrainingLog.get_unfilled_post(user_id=user.id, dt=yesterday)
    if not targets:
        return

    hrv_flatt = HrvAnalysis.get(user_id=user.id, dt=dt, algorithm="flatt_esco")
    rhr_row = RhrAnalysis.get(user_id=user.id, dt=dt)
    if not hrv_flatt or not rhr_row:
        return

    hrv_7d = hrv_flatt.rmssd_7d if hrv_flatt else 0
    hrv_today = float(wellness_row.hrv) if wellness_row.hrv else 0
    hrv_delta = ((hrv_today - hrv_7d) / hrv_7d * 100) if hrv_today and hrv_7d else 0.0

    post_ra = None
    for h in ActivityHrv.get_for_date(user.id, yesterday):
        if h.ra_pct is not None:
            post_ra = h.ra_pct
            break

    for log in targets:
        pre_score = log.pre_recovery_score or 0
        post_score = wellness_row.recovery_score or 0
        TrainingLog.update(
            user.id,
            log.id,
            post_recovery_score=post_score,
            post_hrv_delta_pct=round(hrv_delta, 1),
            post_rhr_today=rhr_row.rhr_today if rhr_row else None,
            post_sleep_score=wellness_row.sleep_score,
            post_ra_pct=post_ra,
            recovery_delta=round(post_score - pre_score, 1),
        )

    logger.info("Training log POST filled for user %d, yesterday=%s (%d entries)", user.id, yesterday, len(targets))

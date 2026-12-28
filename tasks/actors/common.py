"""Shared constants for actor modules."""

import functools
import inspect
import logging
from collections import defaultdict
from collections.abc import Callable
from datetime import date, timedelta
from typing import Literal

import dramatiq
import sentry_sdk
from dramatiq import group
from pydantic import validate_call
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from data.db import (
    Activity,
    AthleteSettings,
    AthleteThresholdsDTO,
    User,
    UserDTO,
    Wellness,
    WellnessLog,
    get_sync_session,
)
from data.intervals.dto import WellnessDTO
from data.metrics import calculate_banister_for_date, calculate_sport_load_series
from log_redaction import describe_error
from tasks.dto import DateDTO, local_today, use_timezone

from ._constants import NIGHT_DATA_LOOKBACK_DAYS
from .training_log import actor_fill_training_log, actor_fill_training_log_post

logger = logging.getLogger(__name__)


CATEGORY_TO_READINESS = {
    "excellent": "green",
    "good": "green",
    "moderate": "yellow",
    "low": "red",
}

# 5τ of the CTL EMA (τ=42), see docs/PER_SPORT_LOAD_SPEC.md
SPORT_LOAD_WINDOW_DAYS = 200

# First key of the per-user advisory lock in ``actor_recalc_sport_load``. Advisory
# keys are shared by the whole database, see also ``_FACTS_LOCK_NAMESPACE``.
_SPORT_LOAD_LOCK_NAMESPACE = 486


def user_local_day(fn: Callable) -> Callable:
    """Decorator for actors: ``local_today`` is the day in the time zone of ``user``.

    For the actors that a webhook or the user starts. The scheduled actors stay
    without it and count the day in ``settings.TIMEZONE``. Goes under
    ``@validate_call``. The row is read for each message, because ``UserDTO`` is a
    snapshot and forbids extra fields (a rollback would reject the queued messages).
    """
    signature = inspect.signature(fn)

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        user: UserDTO = signature.bind(*args, **kwargs).arguments["user"]
        with use_timezone(User.get_timezone(user.id)):
            return fn(*args, **kwargs)

    return wrapper


def is_user_dormant(user_id: int, actor_name: str) -> bool:
    """Single-source gate for webhook-driven actors against dormant accounts.

    Returns True (skip the actor) when the User row is missing or has
    ``is_active=False`` — Intervals.icu keeps pushing webhooks for dormant
    users (we intentionally don't filter at the webhook receiver so event
    history stays consistent), but running the expensive recompute / API
    fetch / Telegram push is wasted spend.

    Logs at INFO with a stable ``actor_name`` tag for grep'ability.
    `actor_name` is the caller's actor function name — pass `__name__`-style
    string literal, not the function object.

    APP_SCOPE_CHANGED is intentionally NOT gated by this helper — token
    clearing on revoke must always run, regardless of dormancy. Direct
    DB writes (ACTIVITY_UPLOADED row save) also bypass — they're cheap
    and we want to preserve activity history for a reactivating user.
    ``actor_user_wellness`` keeps the night fields of the webhook record in
    ``wellness_log`` after this gate (``log_inactive_wellness``).

    Cron / scheduler dispatch is filtered separately via `@with_athletes`
    (which calls `User.get_active_athletes`) and doesn't need this helper.
    """
    with get_sync_session() as session:
        user_row = session.get(User, user_id)
        if user_row is None:
            logger.info("%s skipped: user %d no longer exists", actor_name, user_id)
            return True
        if not user_row.is_active:
            logger.info("%s skipped: user %d is inactive", actor_name, user_id)
            return True
    return False


def night_data_ready(row: Wellness, *, session: Session) -> bool:
    """True if ``row`` has a recovery score and the data of a finished night.

    A sleep score means that the night is over. Sleep duration alone does not:
    Garmin can send a partial duration in the middle of the night, before the
    score. So duration counts only for a user whose watch sends no sleep score.
    """
    if row.recovery_score is None:
        return False
    if row.sleep_score is not None:
        return True
    if not row.sleep_secs:
        return False
    from_dt = date.fromisoformat(row.date) - timedelta(days=NIGHT_DATA_LOOKBACK_DAYS)
    return not Wellness.has_sleep_score_since(row.user_id, from_dt, session=session)


def today_vitals_missing(row: Wellness, *, session: Session) -> bool:
    """True if ``row`` has no HRV or no resting HR, but the watch of the user sends them.

    ``recovery_score`` does not show this: it uses the history, so it exists
    without the values of today. Not a part of ``night_data_ready``, because the
    compose actor must accept a report that is sent after ``VITALS_WAIT_SEC``.
    """
    if row.hrv and row.resting_hr:
        return False
    from_dt = date.fromisoformat(row.date) - timedelta(days=NIGHT_DATA_LOOKBACK_DAYS)
    sends_hrv, sends_rhr = Wellness.has_vitals_since(row.user_id, from_dt, session=session)
    return (sends_hrv and not row.hrv) or (sends_rhr and not row.resting_hr)


def log_wellness(user_id: int, row: Wellness, event: Literal["update", "report"]) -> None:
    """Add ``row`` to ``wellness_log``. An error must not stop the caller.

    After a failed ``actor_user_wellness`` the retry finds an unchanged row, so
    the recovery score and the morning report of the day would be lost.
    """
    try:
        WellnessLog.add(user_id, row, event)
    except Exception as e:
        sentry_sdk.capture_exception(e)
        logger.warning("Wellness log failed for user %d, event %s: %s", user_id, event, describe_error(e))


def log_inactive_wellness(user_id: int, wellness: WellnessDTO) -> None:
    """Add the webhook record of an inactive athlete to ``wellness_log``. An error must not stop the caller.

    ``actor_user_wellness`` saves nothing else for this athlete. Without these rows
    the cause of a partial night is not visible for an athlete who is inactive (#586).
    """
    try:
        WellnessLog.add_inactive(user_id, wellness)
    except Exception as e:
        sentry_sdk.capture_exception(e)
        logger.warning("Wellness log failed for user %d, event inactive: %s", user_id, describe_error(e))


@dramatiq.actor(queue_name="default")
@validate_call
@user_local_day
def actor_recalc_sport_load(
    user: UserDTO,
    from_dt: DateDTO,
    to_dt: DateDTO | None = None,
) -> None:
    """Recalculate per-sport CTL + ATL in wellness for ``from_dt..to_dt`` from the stored activities.

    An activity changes the load of its day and of each later day, so ``to_dt``
    defaults to today. Local math without API requests: runs for dormant users
    too, so their history is complete when they come back.
    """
    # The activity date is local to the athlete and can be ahead of our today.
    to_dt = to_dt or max(from_dt, local_today())

    with get_sync_session() as session:
        # One recalculation per user at a time, until commit. Otherwise a run that
        # read the activities before a new one was saved can write its result last.
        session.execute(select(func.pg_advisory_xact_lock(_SPORT_LOAD_LOCK_NAMESPACE, user.id)))
        activities = Activity.get_windowed(
            user.id,
            filters=(Activity.icu_training_load.isnot(None),),
            as_of=to_dt,
            days=(to_dt - from_dt).days + SPORT_LOAD_WINDOW_DAYS,
            session=session,
        )
        series = calculate_sport_load_series(activities, from_dt, to_dt, window_days=SPORT_LOAD_WINDOW_DAYS)
        changed = Wellness.update_sport_load_range(user.id, series, session=session)

    logger.info(
        "Sport load for user %d, %s..%s: %d day(s) changed (%d activities)",
        user.id,
        from_dt,
        to_dt,
        changed,
        len(activities),
    )


@dramatiq.actor(queue_name="default")
@validate_call
def _actor_update_banister_ess(
    user: UserDTO,
    dt: DateDTO,
):
    """Calculate Banister model and update wellness.banister_recovery + wellness.ess_today.

    Requires resting_hr to be already saved in the wellness row before calculation.
    """

    with get_sync_session() as session:
        activity_rows: list[Activity] = Activity.get_windowed(
            user.id,
            filters=(Activity.average_hr.isnot(None), Activity.average_hr > 0),
            as_of=dt,
            session=session,
        )
        if not activity_rows:
            logger.info("No activities found for Banister ESS calculation for user %s on %s", user.id, dt)
            return

        activities_by_date: dict[str, list] = defaultdict(list)
        for act in activity_rows:
            activities_by_date[act.start_date_local].append(act)

        _wellness_row = session.execute(
            select(Wellness).where(Wellness.user_id == user.id, Wellness.date == dt.isoformat())
        ).scalar_one_or_none()

        if _wellness_row is None or not _wellness_row.resting_hr:
            logger.warning(
                "Cannot update Banister ESS: Wellness row not found or resting_hr missing for user %s on %s",
                user.id,
                dt,
            )
            return

        thresholds: AthleteThresholdsDTO = AthleteSettings.get_thresholds(user.id, session=session)

        banister_r, ess_today = calculate_banister_for_date(
            activities_by_date=activities_by_date,
            dt=dt,
            hr_rest=_wellness_row.resting_hr,
            hr_max=thresholds.max_hr or 179,
            lthr=thresholds.lthr_run or 153,
        )

        _wellness_row.banister_recovery = banister_r
        _wellness_row.ess_today = ess_today
        session.commit()


@dramatiq.actor(queue_name="default")
@validate_call
def actor_after_activity_update(
    user: UserDTO,
    dt: DateDTO,
):
    """After updating an activity, recalculate per-sport load, Banister ESS and training log for the day."""
    g = group(
        [
            actor_recalc_sport_load.message(user=user, from_dt=dt, to_dt=dt),
            _actor_update_banister_ess.message(user=user, dt=dt),
            actor_fill_training_log.message(user=user, dt=dt),
            actor_fill_training_log_post.message(user=user, dt=dt),
        ]
    )
    g.run()

"""Dramatiq actors — wellness pipeline: HRV, RHR, Banister, recovery."""

import logging
import time
from datetime import date

import dramatiq
from dramatiq import group, pipeline
from pydantic import validate_call
from sqlalchemy import select

from data.db import AthleteSettings, HrvAnalysis, RhrAnalysis, UserDTO, Wellness, get_sync_session
from data.intervals.client import IntervalsAccessError, IntervalsSyncClient
from data.intervals.dto import RecoveryScoreDTO, RhrStatusDTO, RmssdStatusDTO, WellnessDTO
from data.metrics import combined_recovery_score, rhr_baseline, rmssd_flatt_esco
from tasks.dto import ORMDTO, DateDTO, local_today

from ._constants import MORNING_REPORT_DELAY_SEC, SETTINGS_SYNC_MAX_AGE, VITALS_WAIT_SEC
from .common import (
    CATEGORY_TO_READINESS,
    _actor_update_banister_ess,
    actor_after_activity_update,
    is_user_dormant,
    log_inactive_wellness,
    log_wellness,
    night_data_ready,
    today_vitals_missing,
    user_local_day,
)
from .endurance import actor_snapshot_endurance_scores
from .reports import actor_compose_user_morning_report

logger = logging.getLogger(__name__)


@dramatiq.actor(queue_name="default")
@validate_call
def _actor_calculate_rhr(
    user: UserDTO,
    dt: DateDTO,
) -> RhrStatusDTO:
    """Thin wrapper — delegates min-days handling to `data.metrics.rhr_baseline`."""
    rhr_rows: list[float] = Wellness.get_rhr_history(user_id=user.id, dt=dt)
    return rhr_baseline(rhr_rows)


@dramatiq.actor(queue_name="default")
@validate_call
def _actor_calculate_hrv(
    user: UserDTO,
    dt: DateDTO,
) -> RmssdStatusDTO:
    """Thin wrapper — delegates min-days handling to `data.metrics.rmssd_flatt_esco`.

    Returns a Pydantic model — Dramatiq's PydanticEncoder (tasks/middleware.py)
    auto-dumps it to JSON, and the next actor in the pipeline rehydrates via
    its own ``@validate_call`` annotation.
    """
    hrv_rows: list[float] = Wellness.get_hrv_history(user_id=user.id, dt=dt)
    return rmssd_flatt_esco(hrv_rows)


@dramatiq.actor(queue_name="default")
@validate_call
def _actor_update_rhr_analysis(
    prev: RhrStatusDTO,
    *,
    user: UserDTO,
    dt: DateDTO,
) -> RhrStatusDTO:
    """Persist RHR baseline result to rhr_analysis table (upsert)."""
    if prev.status == "insufficient_data":
        return prev  # no DB update if not enough data

    _dt = dt.isoformat()
    with get_sync_session() as session:
        _rhr_row = session.get(RhrAnalysis, (user.id, _dt))
        if _rhr_row is None:
            _rhr_row = RhrAnalysis(user_id=user.id, date=_dt)
            session.add(_rhr_row)

        _rhr_row.status = prev.status
        _rhr_row.rhr_today = prev.rhr_today
        _rhr_row.rhr_7d = prev.rhr_7d
        _rhr_row.rhr_sd_7d = prev.rhr_sd_7d
        _rhr_row.rhr_30d = prev.rhr_30d
        _rhr_row.rhr_sd_30d = prev.rhr_sd_30d
        _rhr_row.rhr_60d = prev.rhr_60d
        _rhr_row.rhr_sd_60d = prev.rhr_sd_60d
        _rhr_row.lower_bound = prev.lower_bound
        _rhr_row.upper_bound = prev.upper_bound
        _rhr_row.cv_7d = prev.cv_7d
        _rhr_row.days_available = prev.days_available
        if prev.trend:
            _rhr_row.trend_direction = prev.trend.direction
            _rhr_row.trend_slope = prev.trend.slope
            _rhr_row.trend_r_squared = prev.trend.r_squared
        session.commit()

    return prev


@dramatiq.actor(queue_name="default")
@validate_call
def _actor_update_hrv_analysis(
    prev: RmssdStatusDTO,
    *,
    user: UserDTO,
    dt: DateDTO,
) -> RmssdStatusDTO:
    """Persist Flatt/Esco HRV result to hrv_analysis table (upsert).

    Historical `algorithm='ai_endurance'` rows in the table are left untouched —
    we stopped writing them when the second algorithm was retired (issue #307);
    schema keeps `algorithm` in the PK so existing data stays addressable.
    """
    if prev.status == "insufficient_data":
        return prev  # no DB update if not enough data

    _dt = dt.isoformat()
    with get_sync_session() as session:
        _hrv_row = session.get(HrvAnalysis, (user.id, _dt, "flatt_esco"))
        if _hrv_row is None:
            _hrv_row = HrvAnalysis(user_id=user.id, date=_dt, algorithm="flatt_esco")
            session.add(_hrv_row)

        _hrv_row.status = prev.status
        _hrv_row.rmssd_7d = prev.rmssd_7d
        _hrv_row.rmssd_sd_7d = prev.rmssd_sd_7d
        _hrv_row.rmssd_60d = prev.rmssd_60d
        _hrv_row.rmssd_sd_60d = prev.rmssd_sd_60d
        _hrv_row.lower_bound = prev.lower_bound
        _hrv_row.upper_bound = prev.upper_bound
        _hrv_row.cv_7d = prev.cv_7d
        _hrv_row.swc = prev.swc
        _hrv_row.days_available = prev.days_available
        if prev.trend:
            _hrv_row.trend_direction = prev.trend.direction
            _hrv_row.trend_slope = prev.trend.slope
            _hrv_row.trend_r_squared = prev.trend.r_squared
        session.commit()

    return prev


@dramatiq.actor(queue_name="default")
@validate_call
@user_local_day
def _actor_update_recovery_score(
    user: UserDTO,
    dt: DateDTO,
    force: bool = False,
    dispatch_report: bool = False,
):
    """Compute + persist the recovery score for ``dt``.

    ``dispatch_report=True`` (webhook path, set by ``actor_user_wellness``)
    then schedules the morning report. The gate lives here, not in
    ``actor_user_wellness``: it needs ``recovery_score``, which only exists
    once this completion callback has committed. Bootstrap backfill calls the
    actor inline per historical day and keeps the default. No HRV/RHR analysis
    row (first 14 days) → no score → no report, same as before.
    """
    with get_sync_session() as session:
        _wellness_row = Wellness.get(user_id=user.id, dt=dt, session=session)
        _hrv_row = HrvAnalysis.get(user_id=user.id, dt=dt, algorithm="flatt_esco", session=session)
        _rhr_row = RhrAnalysis.get(user_id=user.id, dt=dt, session=session)

        if not _wellness_row or not _hrv_row or not _rhr_row:
            return

        recovery: RecoveryScoreDTO = combined_recovery_score(
            rmssd=_hrv_row,
            rhr=_rhr_row,
            banister_recovery=_wellness_row.banister_recovery,
            sleep_score=_wellness_row.sleep_score,
        )

        _wellness_row.recovery_score = recovery.score
        _wellness_row.recovery_category = recovery.category
        _wellness_row.recovery_recommendation = recovery.recommendation
        _wellness_row.readiness_score = int(recovery.score)  # legacy alias
        _wellness_row.readiness_level = CATEGORY_TO_READINESS.get(recovery.category, "yellow")

        session.commit()

    if dispatch_report:
        _dispatch_morning_report_if_ready(user, dt)


def process_wellness_analysis_sync(user: UserDTO, wellness: WellnessDTO) -> None:
    """Synchronous wellness analysis chain for contexts that need strict
    chronological ordering — specifically the OAuth bootstrap backfill.

    The normal ``actor_user_wellness`` actor dispatches the RHR / HRV / recovery
    work as a Dramatiq group which runs on workers in parallel. That's fine
    for daily cron (days arrive one at a time) but breaks during backfill where
    30 days from a single chunk are fanned out simultaneously — day N+5's HRV
    baseline reads a 7-day history that may not yet include day N's committed
    row.

    This helper runs the same computation inline in the caller's transaction
    order: save wellness → RHR → HRV → Banister ESS → recovery score. Everything
    commits before return, so the next day's call sees a fully-analyzed prior
    day. Post-activity enrichment (sport CTL, training_log) still fans out
    async — it has no cross-day ordering dependency.

    Deliberately no sport-settings sync here: settings are current state, not
    per-day data, and the OAuth fast-path already fetched them once. Syncing
    per historical day cost ~365 API calls per new user against the app-wide
    daily quota (2026-09-10 outage).
    """
    result: ORMDTO = Wellness.save(user_id=user.id, wellness=wellness)
    dt: date = date.fromisoformat(wellness.id) if wellness.id else local_today()

    if not result.is_changed:
        # Still trigger training_log recompute for the day so activities get
        # PRE/ACTUAL/POST filled in even when wellness hasn't changed between
        # retries. Fan-out — no ordering dep here.
        actor_after_activity_update.send(user=user, dt=dt)
        return

    rhr_status = _actor_calculate_rhr(user=user, dt=dt)
    _actor_update_rhr_analysis(rhr_status, user=user, dt=dt)

    hrv_status = _actor_calculate_hrv(user=user, dt=dt)
    _actor_update_hrv_analysis(hrv_status, user=user, dt=dt)

    _actor_update_banister_ess(user=user, dt=dt)
    _actor_update_recovery_score(user=user, dt=dt)

    actor_after_activity_update.send(user=user, dt=dt)


@dramatiq.actor(queue_name="default")
@validate_call
@user_local_day
def actor_user_wellness(
    user: UserDTO,
    dt: DateDTO | None = None,
    wellness: WellnessDTO | None = None,
    force: bool = False,
    force_inactive: bool = False,
):
    from .athlets import actor_sync_athlete_settings

    # Skip dormant accounts — the WELLNESS_UPDATED webhook keeps firing for
    # inactive users (we intentionally don't filter at the webhook layer so
    # event history stays consistent), but running HRV/RHR/Banister recalcs
    # + the Intervals.icu API call for someone who hasn't touched the bot in
    # 30+ days burns quota for no benefit. The morning-report compose actor
    # already has its own `is_active` guard (`reports.py:269`) — this gate
    # short-circuits *upstream* so the API fetch + recalcs don't happen
    # either. First bot interaction reactivates via `bot/decorator._wake_user`.
    #
    # ``force_inactive=True`` is the admin override (CLI sync-wellness) — operator
    # can backfill data for a stale-deactivated user without reactivating them first.
    if not force_inactive and is_user_dormant(user.id, "actor_user_wellness"):
        # Only a webhook brings the record. The other callers would need an API request.
        if wellness is not None:
            log_inactive_wellness(user.id, wellness)
        return

    today = local_today()
    dt = dt or today

    if wellness is None:
        try:
            with IntervalsSyncClient.for_user(user) as client:
                wellness: WellnessDTO = client.get_wellness(dt)
        except IntervalsAccessError as e:
            logger.info("Skipping wellness fetch for user %d on %s: %s", user.id, dt, e)
            return

    if not wellness:
        logger.info("No wellness data found for user %s on %s", user.id, dt)
        return

    result: ORMDTO = Wellness.save(user_id=user.id, wellness=wellness)
    if result.is_changed:
        log_wellness(user.id, result.row, "update")

    _dt = wellness.id

    if not result.is_changed and not force:
        logger.debug("Wellness unchanged for user %s on %s, skipping pipelines", user.id, _dt)
        return

    # Endurance Score Level-1 hook (spec §7.0). Fire-and-forget — recompute
    # depends on the wellness row we just wrote (CTL / ramp_rate / sport_ctl
    # feed LongTerm + Recent + composite VO2max), and the idempotent upsert
    # in `EnduranceScore.upsert` makes re-fires from multiple sources (this
    # actor + actor_fetch_user_activities + Level-2 cron) safe.
    actor_snapshot_endurance_scores.send(user_id=user.id)

    # Independent fan-out. Sport settings arrive via the SPORT_SETTINGS_UPDATED
    # webhook (payload inline); the API fetch is only a safety net for a missed
    # webhook, gated on synced_at so it costs ≤1 request/user/day.
    fanout = [actor_after_activity_update.message(user=user, dt=_dt)]
    if AthleteSettings.is_stale(user.id, max_age=SETTINGS_SYNC_MAX_AGE):
        fanout.append(actor_sync_athlete_settings.message(user=user))
    group(fanout).run()

    g = group(
        [
            pipeline(
                [
                    _actor_calculate_rhr.message(user=user, dt=_dt),
                    _actor_update_rhr_analysis.message(user=user, dt=_dt),
                ]
            ),
            pipeline(
                [
                    _actor_calculate_hrv.message(user=user, dt=_dt),
                    _actor_update_hrv_analysis.message(user=user, dt=_dt),
                ]
            ),
        ]
    )
    # The callback also owns the morning-report dispatch — see its docstring.
    g.add_completion_callback(
        _actor_update_recovery_score.message(user=user, dt=_dt, force=force, dispatch_report=True)
    )
    g.run()


def _dispatch_morning_report_if_ready(user: UserDTO, dt: date, *, wait_for_vitals: bool = True) -> None:
    """Schedule today's morning report once the night data are in (``night_data_ready``).

    Intervals.icu sometimes recomputes yesterday's CTL/ATL shortly after
    wake-up (late activities, late HRV). `recompute_today_loads` uses
    yesterday's value as the baseline, so we delay the compose by 10 min to
    let Intervals settle. A re-fire in this window sees
    ai_recommendation = "__scheduled__:..." and `_is_free_for_morning_report`
    returns False → skip re-dispatch. The compose actor has a matching
    `__scheduled__` branch that lets the delayed run claim the slot.

    If HRV or resting HR of today is still missing (``today_vitals_missing``), the
    slot stays free and a delayed ``_actor_dispatch_morning_report_after_wait``
    calls this function again with ``wait_for_vitals=False``. The webhook that
    brings the values usually comes first and takes the slot. Each webhook without
    them sends its own delayed message; the first one that finds the slot free
    wins, the others do nothing.

    ``local_today()`` is read fresh on purpose: this runs in its own message,
    so a callback that drains after midnight must not schedule yesterday's row.
    """
    if dt != local_today():
        return

    with get_sync_session() as session:
        locked = session.execute(
            select(Wellness).where(Wellness.user_id == user.id, Wellness.date == dt.isoformat()).with_for_update()
        ).scalar_one_or_none()
        if (
            not locked
            or not night_data_ready(locked, session=session)
            or not _is_free_for_morning_report(locked.ai_recommendation)
        ):
            return
        has_hrv, has_rhr = bool(locked.hrv), bool(locked.resting_hr)
        wait = wait_for_vitals and today_vitals_missing(locked, session=session)
        if not wait:
            # Sentinel stores SET-time (not eligibility) to keep the format
            # symmetric with ``__generating__:{set_at}`` and avoid easy mix-ups
            # in future fixes. Eligibility is derived in `_is_free_for_morning_report`.
            locked.ai_recommendation = f"__scheduled__:{time.time():.0f}"
            session.commit()

    if wait:
        _actor_dispatch_morning_report_after_wait.send_with_options(
            kwargs={"user": user, "dt": dt}, delay=VITALS_WAIT_SEC * 1000
        )
        logger.info(
            "Morning report waits: user %d, date %s, has_hrv=%s, has_rhr=%s",
            user.id,
            dt,
            has_hrv,
            has_rhr,
        )
        return

    actor_compose_user_morning_report.send_with_options(kwargs={"user": user}, delay=MORNING_REPORT_DELAY_SEC * 1000)
    logger.info(
        "Morning report scheduled for user %d, date %s, has_hrv=%s, has_rhr=%s, after_wait=%s",
        user.id,
        dt,
        has_hrv,
        has_rhr,
        not wait_for_vitals,
    )


@dramatiq.actor(queue_name="default")
@validate_call
@user_local_day
def _actor_dispatch_morning_report_after_wait(user: UserDTO, dt: DateDTO) -> None:
    """Schedule the report of ``dt`` without HRV or resting HR, if it is not scheduled yet."""
    _dispatch_morning_report_if_ready(user, dt, wait_for_vitals=False)


def _is_free_for_morning_report(ai_recommendation: str | None) -> bool:
    """True if the wellness row can accept a new morning-report dispatch.

    Free = null, or a stale ``__scheduled__:{set_at}`` sentinel whose delayed
    message never arrived (Redis loss / broker eviction). A sentinel is stale
    if it's older than 2× ``MORNING_REPORT_DELAY_SEC`` — one delay buys the
    delayed message its scheduled fire-time, the second buys grace if the
    broker hiccupped. Sentinels with corrupt timestamps are also treated as
    free so a single broken row doesn't permanently lock the slot.
    """
    if not ai_recommendation:
        return True
    if ai_recommendation.startswith("__scheduled__:"):
        try:
            set_at = float(ai_recommendation.split(":", 1)[1])
        except (ValueError, IndexError):
            return True
        return time.time() - set_at > 2 * MORNING_REPORT_DELAY_SEC
    return False

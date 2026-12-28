"""Dramatiq actors — activity pipeline: fetch, FIT processing, DFA a1, notifications."""

import json
import logging
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import anthropic
import dramatiq
import httpx
import numpy as np
import sentry_sdk
from dramatiq import group, pipeline
from fitparse import FitFile
from fitparse.utils import FitParseError
from pydantic import validate_call
from sqlalchemy import select
from sqlalchemy.orm import Session

from bot.i18n import _, set_language
from config import CLAUDE_EFFORT_SINGLE_SHOT, CLAUDE_MODEL, settings
from data.db import (
    Activity,
    ActivityAchievement,
    ActivityDetail,
    ActivityHrv,
    ActivityWeather,
    AiWorkout,
    AthleteSettings,
    PaBaseline,
    Race,
    ScheduledWorkout,
    UserDTO,
    Wellness,
    get_sync_session,
)
from data.db.user import parse_pace_to_sec
from data.hrv_activity import (
    calculate_dfa_timeseries,
    calculate_durability_da,
    calculate_readiness_ra,
    correct_rr_artifacts,
    detect_hrv_thresholds,
    diagnose_hrv_thresholds,
)
from data.intervals.client import IntervalsAccessError, IntervalsRateLimitError, IntervalsSyncClient
from data.intervals.dto import ActivityDTO
from data.metrics import recompute_today_loads_sync
from data.utils import HRV_ELIGIBLE_TYPES, HRV_MIN_MOVING_TIME_SEC
from mcp_server.tools.progress import compute_activity_comparison_sync
from tasks.actors.athlets import actor_update_zones
from tasks.actors.endurance import actor_snapshot_endurance_scores
from tasks.dto import ORMDTO, DateDTO, FitProcessingResultDTO, PaBaselineDTO, local_today
from tasks.formatter import (
    build_achievement_lines,
    build_activity_link_button,
    build_post_activity_message,
    build_ramp_test_message,
    build_rpe_keyboard,
)
from tasks.tools import TelegramTool

from .common import actor_after_activity_update, actor_recalc_sport_load, is_user_dormant, user_local_day
from .training_log import actor_fill_training_log_post

logger = logging.getLogger(__name__)

_FIT_DIR = Path("static/fit-files")

# A detail response without any of these is a stub: the activity row is kept, the pipeline is not started.
_DETAIL_METRICS = ("moving_time", "elapsed_time", "distance", "icu_training_load")

# Defensive cap on parsed RR samples in `_actor_post_process_fit_file` —
# ~28h at avg 120 bpm, well past any real activity. Vectorized DFA handles
# real workloads in seconds; the cap exists to short-circuit pathological
# / corrupt FIT inputs before they tie up a worker (issues 260-264).
RR_COUNT_CAP = 200_000


def _is_fit(data: bytes) -> bool:
    """True for a FIT file. Intervals.icu returns the original upload, which can also be GPX or TCX."""
    return data[8:12] == b".FIT"


def _save_no_fit_file_status(session: Session, activity: Activity) -> None:
    """Record that Intervals.icu has no FIT file. An existing analysis row and a stored FIT file are kept."""
    fit_path = _FIT_DIR / f"{activity.id}.fit"
    if not (fit_path.is_file() and _is_fit(fit_path.read_bytes())):
        fit_path.unlink(missing_ok=True)
        activity.fit_file_path = None
    if session.get(ActivityHrv, activity.id) is None:
        session.add(ActivityHrv(activity_id=activity.id, activity_type=activity.type, processing_status="no_fit_file"))
    session.commit()


@dramatiq.actor(queue_name="default")
@validate_call
def _actor_download_fit_file(
    user: UserDTO,
    activity_id: str,
    force: bool = False,
):
    with get_sync_session() as session:
        activity = session.get(Activity, activity_id)
        if not activity:
            return
        if activity.fit_file_path and not force:
            return

        if activity.type not in HRV_ELIGIBLE_TYPES:
            return

        if activity.moving_time is None or activity.moving_time < HRV_MIN_MOVING_TIME_SEC:
            return

        try:
            with IntervalsSyncClient.for_user(user) as client:
                fit_bytes = client.download_fit(activity_id)
        except IntervalsRateLimitError:
            raise  # quota deferral — QuotaAwareRetries re-enqueues after Retry-After
        except IntervalsAccessError as e:
            logger.info("Skipping FIT download for user %d activity %s: %s", user.id, activity_id, e)
            return
        except httpx.HTTPStatusError as e:
            # Intervals.icu returns 422 for activities with no downloadable
            # FIT file (Strava-source per licensing, manually-entered, or
            # web-only entries — issue #256). Not a defect; skip with an
            # info log (kept for volume tracking — Sentry capture is the
            # part we drop). 404 already short-circuits to ``fit_bytes=None``
            # in the client via ``handle_404=True``, so we only see real
            # HTTP failures here — keep ``capture_exception`` for those.
            if e.response.status_code == 422:
                logger.info("No FIT available for activity %s (HTTP 422)", activity_id)
                _save_no_fit_file_status(session, activity)
                return
            sentry_sdk.capture_exception(e)
            logger.exception("Failed to download FIT file for activity %s", activity_id)
            return
        except Exception as e:
            sentry_sdk.capture_exception(e)
            logger.exception("Failed to download FIT file for activity %s", activity_id)
            return

        if fit_bytes is None:
            logger.debug("No FIT file for activity %s, skipping", activity_id)
            _save_no_fit_file_status(session, activity)
            return

        if not _is_fit(fit_bytes):
            logger.info("Original file of activity %s is not a FIT file, not saved", activity_id)
            _save_no_fit_file_status(session, activity)
            return

        _FIT_DIR.mkdir(parents=True, exist_ok=True)
        fit_path = _FIT_DIR / f"{activity_id}.fit"
        try:
            fit_path.write_bytes(fit_bytes)
        except OSError as e:
            sentry_sdk.capture_exception(e)
            logger.exception("Failed to write FIT file %s", fit_path)
            return

        activity.fit_file_path = str(fit_path)
        session.commit()
        logger.info("Saved FIT file %s (%d bytes)", fit_path, len(fit_bytes))

    return activity.fit_file_path


@dramatiq.actor(queue_name="default", time_limit=30 * 60 * 1000)
@validate_call
def _actor_process_fit_file(prev: str | None, user: UserDTO | None = None):
    """Parse FIT file once, extracting both RR intervals and Record messages.

    ``user`` is only for the error log and the Sentry tag: they read it from the message (#572).

    Returns:
        (rr_ms, records, parse_aborted) where:
        - rr_ms: list of RR intervals in milliseconds (from HRV messages)
        - records: list of dicts with timestamp_s, heart_rate, power, speed
        - parse_aborted: True when ``FitParseError`` truncated the iteration
          mid-file or the file did not open. Downstream post-processing stores
          ``error`` if nothing was read, else ``low_quality``, instead of DFA /
          thresholds derived from a truncated RR tail as if they were clean.
    """

    if prev is None:
        return
    try:
        fit = FitFile(prev)
    except FitParseError as e:
        # Header / structural errors (``FitHeaderError`` ⊂ ``FitParseError``)
        # come from corrupted uploads and third-party FIT exports, not from
        # our code (issues #250 / #253). Log locally with traceback and
        # store ``error`` downstream — we used to report to Sentry as a
        # fingerprinted warning for volume tracking, but the alert monitor kept
        # turning every spike into a GitHub issue, so the signal isn't worth the noise.
        logger.warning("Failed to open FIT file %s: %s", prev, e, exc_info=True)
        return [], [], True
    except Exception as e:
        # Unknown failures (IO / permissions / fitparse SDK regressions /
        # bugs in our code) are NOT silenced — keep the prior
        # ``capture_exception`` behaviour for everything that isn't a
        # ``FitParseError`` so a real defect still surfaces in Sentry.
        sentry_sdk.capture_exception(e)
        logger.exception("Failed to open FIT file: %s", prev)
        return
    rr_ms: list[float] = []
    records: list[dict] = []
    start_ts = None
    parse_aborted = False

    # fit.get_messages() is a generator — a single malformed dev_data field
    # aborts the whole iteration with FitParseError (issue #250). Wrap the
    # loop so we keep whatever's been parsed so far instead of losing the
    # entire activity; bad dev fields typically appear late in the file
    # (records + hrv arrive first), so partial data is usually sufficient.
    try:
        for msg in fit.get_messages():
            msg_name = msg.name
            if msg_name == "hrv":
                for field in msg.fields:
                    if field.name == "time" and field.value is not None:
                        values = field.value if isinstance(field.value, (list, tuple)) else [field.value]
                        for v in values:
                            if v is not None and v < 60.0:
                                rr_ms.append(v * 1000.0)
            elif msg_name == "record":
                rec: dict[str, Any] = {}
                for field in msg.fields:
                    if field.name == "timestamp" and field.value is not None:
                        if start_ts is None:
                            start_ts = field.value
                        # fitparse occasionally emits non-datetime timestamps on
                        # malformed FIT files — either an ``int`` mid-file after a
                        # ``datetime`` start_ts (the original issue #276) or both
                        # values as ``int`` from frame zero (PR #278 review:
                        # int - int → int, then ``.total_seconds()`` raises
                        # AttributeError and bypasses the FitParseError handler).
                        # Validate up front and route both shapes through the
                        # partial-data branch instead of catching TypeError /
                        # AttributeError on the subtraction line, which would
                        # silently swallow unrelated bugs in the surrounding loop.
                        if not isinstance(field.value, datetime) or not isinstance(start_ts, datetime):
                            raise FitParseError(
                                f"non-datetime timestamps in {prev}: "
                                f"start={type(start_ts).__name__}, value={type(field.value).__name__}"
                            )
                        rec["timestamp_s"] = (field.value - start_ts).total_seconds()
                    elif field.name == "heart_rate":
                        rec["heart_rate"] = field.value
                    elif field.name == "power":
                        rec["power"] = field.value
                    elif field.name in ("speed", "enhanced_speed"):
                        rec["speed"] = field.value
                if "timestamp_s" in rec:
                    records.append(rec)
    except FitParseError as e:
        parse_aborted = True
        # Log locally only — bad dev_data fields are common in Wahoo /
        # third-party-field Garmin exports and aren't a code defect. We
        # used to send a fingerprinted Sentry warning for volume tracking
        # (issue #250), but the alert monitor kept lifting it into GitHub
        # issues (#252), so the noise outweighed the signal.
        logger.warning(
            "FIT parse aborted mid-file for %s after %d records / %d rr values: %s",
            prev,
            len(records),
            len(rr_ms),
            e,
            exc_info=True,
        )

    # Tail ``parse_aborted`` on the return so ``_actor_post_process_fit_file``
    # can degrade to ``hrv_quality="poor"`` rather than storing DFA /
    # thresholds computed from a truncated RR series as if they were valid
    # (issue #250 follow-up — see reviewer's warning on partial-data
    # ambiguity).
    return rr_ms, records, parse_aborted


@dramatiq.actor(queue_name="default", time_limit=30 * 60 * 1000)
@validate_call
def _actor_post_process_fit_file(
    parsed_fit_data: tuple[list[float], list[dict], bool] | None,
    user: UserDTO,
    activity_id: str,
) -> dict[str, Any] | None:
    if not parsed_fit_data:
        return

    rr_ms, records, parse_aborted = parsed_fit_data
    if len(rr_ms) > RR_COUNT_CAP:
        logger.warning(
            "FIT post-processing aborted for user=%s activity=%s: RR count %d exceeds cap %d",
            user.id,
            activity_id,
            len(rr_ms),
            RR_COUNT_CAP,
        )
        return FitProcessingResultDTO(
            status="low_quality",
            hrv_quality="poor",
            rr_count=len(rr_ms),
        ).model_dump()

    with get_sync_session() as session:
        activity: Activity | None = session.get(Activity, activity_id)
        if activity is None or activity.user_id != user.id:  # deleted while the FIT file was being parsed
            return

        baseline_pa: float | None = PaBaseline.get_average(
            user=user,
            activity_type=activity.type,
            as_of=activity.start_date_local,
            session=session,
        )

    # Parse-aborted short-circuit: a truncated RR series can pass the 300
    # sample gate (e.g. 500 samples before dev-data field broke fitparse),
    # but the DFA / threshold regression over that tail is unreliable —
    # mark the whole result ``low_quality`` so post-activity notifications
    # stay honest. ``count_active`` / upstream gates will still run.
    if parse_aborted:
        if not rr_ms and not records:
            return FitProcessingResultDTO(status="error").model_dump()
        return FitProcessingResultDTO(
            status="low_quality",
            hrv_quality="poor",
            rr_count=len(rr_ms),
        ).model_dump()
    if len(rr_ms) < 300:  # < ~5 min of data
        status = "too_short" if rr_ms else "no_rr_data"
        return FitProcessingResultDTO(status=status, rr_count=len(rr_ms)).model_dump()

    # Artifact correction
    corrected = correct_rr_artifacts(rr_ms)
    if corrected["quality"] == "poor":
        return FitProcessingResultDTO(
            status="low_quality",
            hrv_quality="poor",
            artifact_pct=corrected["artifact_pct"],
            rr_count=len(rr_ms),
        ).model_dump()
    # DFA timeseries
    timeseries = calculate_dfa_timeseries(
        corrected["rr_corrected"],
        records=records,
    )

    if not timeseries:
        return FitProcessingResultDTO(
            status="too_short",
            hrv_quality=corrected["quality"],
            artifact_pct=corrected["artifact_pct"],
            rr_count=len(rr_ms),
        ).model_dump()

    # DFA a1 summary
    a1_values = [p["dfa_a1"] for p in timeseries]
    dfa_a1_mean = float(np.mean(a1_values))

    # Warmup a1 (first 15 min)
    warmup_points = [p for p in timeseries if p["time_sec"] <= 900]
    dfa_a1_warmup = float(np.mean([p["dfa_a1"] for p in warmup_points])) if warmup_points else None

    # Threshold detection — restrict regression to WORK intervals when available,
    # otherwise warm-up / cool-down / recovery data pollutes the fit.
    thresholds = detect_hrv_thresholds(
        timeseries,
        activity_type=activity.type,
        work_segments=_load_work_segments(activity_id),
    )

    # Readiness (Ra)
    ra_result = None
    pa_today = None
    if baseline_pa is not None:
        ra_result = calculate_readiness_ra(timeseries, baseline_pa, activity_type=activity.type)
        if ra_result:
            pa_today = ra_result["pa_today"]

    # Pa baseline data for saving
    pa_baseline_data = None
    if warmup_points:
        if activity.type == "Ride":
            warmup_perf = [
                p["power"]
                for p in warmup_points
                if p.get("power") is not None and p["power"] > 0 and 0.6 <= p.get("dfa_a1", 0) <= 1.1
            ]
        else:
            warmup_perf = [
                p["speed"]
                for p in warmup_points
                if p.get("speed") is not None and p["speed"] > 0 and 0.6 <= p.get("dfa_a1", 0) <= 1.1
            ]
        if len(warmup_perf) >= 3:
            pa_baseline_data = PaBaselineDTO(
                pa_value=float(np.mean(warmup_perf)),
                dfa_a1_ref=dfa_a1_warmup,
                quality=corrected["quality"],
            )

    # Durability (Da)
    da_result = calculate_durability_da(timeseries, activity_type=activity.type)
    # Trim timeseries for storage (keep every 30s instead of 5s)
    stored_timeseries = [p for p in timeseries if p["time_sec"] % 30 == 0]
    return FitProcessingResultDTO(
        status="processed",
        hrv_quality=corrected["quality"],
        artifact_pct=corrected["artifact_pct"],
        rr_count=len(rr_ms),
        dfa_a1_mean=round(dfa_a1_mean, 3),
        dfa_a1_warmup=round(dfa_a1_warmup, 3) if dfa_a1_warmup is not None else None,
        dfa_timeseries=stored_timeseries,
        thresholds=thresholds,
        ra_result=ra_result,
        pa_today=pa_today,
        pa_baseline_data=pa_baseline_data,
        da_result=da_result,
    ).model_dump()


@dramatiq.actor(queue_name="default")
@validate_call
def _actor_update_analityc_tables(
    resultDTO: FitProcessingResultDTO | None,
    user: UserDTO,
    activity_id: str,
):
    if resultDTO is None:
        return

    with get_sync_session() as session:
        activity: Activity | None = session.get(Activity, activity_id)
        if activity is None or activity.user_id != user.id:  # deleted while the FIT file was being parsed
            return

        if resultDTO.pa_baseline_data:
            pa = resultDTO.pa_baseline_data
            pa_row = session.execute(
                select(PaBaseline).where(
                    PaBaseline.user_id == user.id,
                    PaBaseline.activity_type == activity.type,
                    PaBaseline.date == activity.start_date_local,
                )
            ).scalar_one_or_none()
            if pa_row is None:
                pa_row = PaBaseline(
                    user_id=user.id,
                    activity_type=activity.type,
                    date=activity.start_date_local,
                )
                session.add(pa_row)
            pa_row.pa_value = pa.pa_value
            pa_row.dfa_a1_ref = pa.dfa_a1_ref
            pa_row.quality = pa.quality

        hrv_row = session.get(ActivityHrv, activity_id)
        if hrv_row is None:
            hrv_row = ActivityHrv(activity_id=activity_id)
            session.add(hrv_row)

        hrv_row.activity_type = activity.type
        hrv_row.processing_status = resultDTO.status
        hrv_row.hrv_quality = resultDTO.hrv_quality
        hrv_row.artifact_pct = resultDTO.artifact_pct
        hrv_row.rr_count = resultDTO.rr_count
        hrv_row.dfa_a1_mean = resultDTO.dfa_a1_mean
        hrv_row.dfa_a1_warmup = resultDTO.dfa_a1_warmup
        hrv_row.dfa_timeseries = resultDTO.dfa_timeseries
        hrv_row.pa_today = resultDTO.pa_today

        # A result without thresholds or Ra clears the values of an earlier run.
        thresholds = resultDTO.thresholds
        hrv_row.hrvt1_hr = thresholds.hrvt1_hr if thresholds else None
        hrv_row.hrvt1_power = thresholds.hrvt1_power if thresholds else None
        hrv_row.hrvt1_pace = thresholds.hrvt1_pace if thresholds else None
        hrv_row.hrvt2_hr = thresholds.hrvt2_hr if thresholds else None
        hrv_row.hrvt2_pace = thresholds.hrvt2_pace if thresholds else None
        hrv_row.hrvt2_power = thresholds.hrvt2_power if thresholds else None
        hrv_row.threshold_r_squared = thresholds.r_squared if thresholds else None
        hrv_row.threshold_confidence = thresholds.confidence if thresholds else None
        hrv_row.hrvt1_confidence = thresholds.hrvt1_confidence if thresholds else None
        hrv_row.hrvt2_confidence = thresholds.hrvt2_confidence if thresholds else None

        hrv_row.ra_pct = resultDTO.ra_result.ra_pct if resultDTO.ra_result else None
        hrv_row.da_pct = resultDTO.da_result.da_pct if resultDTO.da_result else None

        session.commit()

    return resultDTO.model_dump()


@dramatiq.actor(queue_name="default")
@validate_call
@user_local_day
def _actor_send_activity_notification(
    resultDTO: FitProcessingResultDTO | None,
    user: UserDTO,
    activity_id: str,
):
    # ``resultDTO`` is the previous pipeline step's result; the message is built from the DB rows.
    # Its status does not gate the notification: a Run/Ride without usable RR data (``no_rr_data`` /
    # ``too_short`` / ``low_quality``) gets the same card as Swim, without the HRV blocks (#510).
    with get_sync_session() as session:
        activity_row: Activity | None = session.get(Activity, activity_id)
        hrv_row: ActivityHrv | None = session.get(ActivityHrv, activity_id)
        detail_row: ActivityDetail | None = session.get(ActivityDetail, activity_id)
        weather_row: ActivityWeather | None = session.get(ActivityWeather, activity_id)
        # Achievements: pulled inside the same session to avoid a round-trip.
        # The ACTIVITY_ACHIEVEMENTS webhook usually arrives ~60s after upload —
        # by the time this notification fires (post-FIT pipeline, often >60s)
        # rows are commonly available. When they're not, the list is empty and
        # the message degrades cleanly.
        achievements_rows: list[ActivityAchievement] = list(
            session.execute(
                select(ActivityAchievement)
                .where(
                    ActivityAchievement.user_id == user.id,
                    ActivityAchievement.activity_id == activity_id,
                )
                .order_by(ActivityAchievement.created_at.asc(), ActivityAchievement.id.asc())
            ).scalars()
        )

    if activity_row is None:
        logger.info("Activity notification skipped for %s: activity is not in the database", activity_id)
        return
    # Explicit tenant binding (security review §Medium). ``ActivityDetail`` and
    # ``ActivityWeather`` are PK-keyed by ``activity_id`` with no ``user_id``
    # column — tenant scoping is transitive via the Activity FK. A stray
    # webhook / replayed Dramatiq message carrying a foreign tenant's
    # ``activity_id`` would otherwise render that tenant's detail+weather into
    # THIS user's Telegram chat. Single guard codifies the assumption.
    if activity_row.user_id != user.id:
        logger.warning(
            "Activity notification: tenant mismatch (activity %s owner=%d dispatched_for=%d) — skip",
            activity_id,
            activity_row.user_id,
            user.id,
        )
        return
    # FIT pipeline skips non-Run/Ride types (HRV_ELIGIBLE_TYPES), so swim /
    # walk / strength activities reach us with ``resultDTO=None`` and no
    # persisted ``ActivityHrv`` row (a Run/Ride without usable RR data has a
    # row whose HRV fields are all None). Fall back to a non-persisted sentinel so
    # the formatter can still render the base line. Each HRV block in
    # ``build_post_activity_message`` is gated on the corresponding
    # ``hrv.<field> is not None`` check — with every DFA/Ra/HRVT1/Da field
    # left at its column default (None) on the sentinel, those blocks are
    # skipped and the message degrades to ``{emoji} {sport} {dur} | TSS {N} ({source})``.
    # ``activity_type`` is NOT NULL on the model; setting it keeps future
    # formatter additions safe if they ever read ``hrv.activity_type``.
    if hrv_row is None:
        hrv_row = ActivityHrv(activity_id=activity_id, activity_type=activity_row.type or "")

    if activity_row.start_date_local != local_today().isoformat():
        logger.info(
            "Activity notification skipped for %s: date %s is not today", activity_id, activity_row.start_date_local
        )
        return

    set_language(user.language or "ru")
    tg = TelegramTool(user=user)

    if _is_ramp_test_activity(user.id, activity_row):
        failure_reason = None
        if hrv_row.processing_status in ("no_rr_data", "low_quality"):
            # No DFA series to diagnose: the status itself is the reason.
            failure_reason = {"code": hrv_row.processing_status}
        elif hrv_row.hrvt1_hr is None:
            failure_reason = diagnose_hrv_thresholds(
                hrv_row.dfa_timeseries or [],
                work_segments=_load_work_segments(activity_id),
            )
        sport = activity_row.type or "Run"
        settings = AthleteSettings.get(user.id, sport)
        config_lthr = settings.lthr if settings else None
        config_threshold_pace = settings.threshold_pace if settings else None
        config_ftp = settings.ftp if settings else None
        # Parse hrvt2_pace ("M:SS") → s/km int for the formatter's drift comparison.
        hrvt2_pace_sec = parse_pace_to_sec(hrv_row.hrvt2_pace)
        summary, show_update_zones, auto_update_fired = build_ramp_test_message(
            activity_row,
            hrv_row,
            config_lthr=config_lthr,
            config_threshold_pace=config_threshold_pace,
            hrvt2_pace_sec=hrvt2_pace_sec,
            config_ftp=config_ftp,
            failure_reason=failure_reason,
        )
        reply_markup = (
            {"inline_keyboard": [[{"text": _("Обновить зоны"), "callback_data": "update_zones"}]]}
            if show_update_zones
            else None
        )
        tg.send_message(text=summary, reply_markup=reply_markup)
        # High-confidence drift (R² ≥ 0.85): dispatch the zone update without
        # requiring the user to tap the button. Message text already announces
        # «Запущено авто-обновление зон» (in-flight, not «completed») — the
        # actor sends a follow-up «✅ Зоны обновлены» notification with the
        # actual «old → new» diff once the push completes. INFO log so support
        # can audit «zones changed without user interaction» reports.
        if auto_update_fired:
            logger.info(
                "Auto-update zones dispatched for user_id=%d activity=%s (high-confidence ramp, R²=%.2f)",
                user.id,
                activity_id,
                hrv_row.threshold_r_squared or 0.0,
            )
            actor_update_zones.send(user=user)
        return

    race_row = Race.get_by_activity(user.id, activity_id) if activity_row.is_race else None
    settings = AthleteSettings.get(user.id, activity_row.type) if activity_row.type else None
    summary = build_post_activity_message(
        activity_row,
        hrv_row,
        race=race_row,
        detail=detail_row,
        weather=weather_row,
        achievements=achievements_rows,
        load_order=settings.load_order if settings else None,
    )
    link_row = [build_activity_link_button(activity_id)]
    if activity_row.rpe is None:
        reply_markup = build_rpe_keyboard(activity_id)
        reply_markup["inline_keyboard"].append(link_row)
    else:
        reply_markup = {"inline_keyboard": [link_row]}

    tg.send_message(text=summary, reply_markup=reply_markup)


def _is_ramp_test_activity(user_id: int, activity: Activity) -> bool:
    """True when a Ramp Test was planned for the activity's date+sport.

    Two sources, in order:
      1. ``ScheduledWorkout`` — populated via ``CALENDAR_UPDATED`` webhook +
         hourly cron backstop. Catches both our pushes and tests created
         manually in Intervals.icu.
      2. ``AiWorkout`` — our local record, written at the moment
         ``actor_push_workout`` runs. Defense-in-depth against missed
         ``CALENDAR_UPDATED`` webhooks or cron backstop lag (up to 60 min).

    Ad-hoc ramp-style workouts in neither source do not trigger the
    ramp-specific notification — by design, to avoid false positives on
    interval sessions that happen to look like ramps.
    """
    sport = activity.type
    if not sport:
        return False
    dt = date.fromisoformat(activity.start_date_local)
    scheduled = ScheduledWorkout.get_for_date(user_id, dt)
    if any(w.type == sport and w.name and "ramp test" in w.name.lower() for w in scheduled):
        return True
    ai_workouts = AiWorkout.get_for_date(user_id, dt)
    return any(w.sport == sport and w.name and "ramp test" in w.name.lower() for w in ai_workouts)


def _load_work_segments(activity_id: str) -> list[tuple[int, int]]:
    with get_sync_session() as session:
        detail = session.get(ActivityDetail, activity_id)
    if not detail or not detail.intervals:
        return []
    icu_intervals = (detail.intervals or {}).get("icu_intervals") or []
    return [
        (int(iv["start_time"]), int(iv["end_time"]))
        for iv in icu_intervals
        if iv.get("type") == "WORK" and iv.get("start_time") is not None and iv.get("end_time") is not None
    ]


@dramatiq.actor(queue_name="default")
@validate_call
def actor_update_activity_details(
    user: UserDTO,
    activity_id: str,
    force: bool = False,
):
    try:
        with IntervalsSyncClient.for_user(user) as client:
            detail_data = client.get_activity_detail(activity_id)
            intervals_data = client.get_activity_intervals(activity_id)
    except IntervalsAccessError as e:
        logger.info("Skipping activity-details fetch for user %d activity %s: %s", user.id, activity_id, e)
        return
    except httpx.HTTPStatusError as e:
        # Intervals.icu answers 422 when its license does not let the API share the activity.
        if e.response.status_code != 422:
            raise
        logger.info("Activity %s of user %d is not available via the API (HTTP 422)", activity_id, user.id)
        return

    if not detail_data:
        return
    if not any(detail_data.get(key) for key in _DETAIL_METRICS):
        logger.info("Activity %s of user %d came without metrics, details skipped", activity_id, user.id)
        return

    with get_sync_session() as session:
        activity = session.get(Activity, activity_id)
        if activity is None or activity.user_id != user.id:  # deleted before the details arrived
            return
        result: ORMDTO = ActivityDetail.save(
            activity_id,
            detail_data,
            intervals_data,
            activity_type=activity.type,
            session=session,
        )
        if not result.is_changed and not force:
            logger.info("Activity %s: details not changed, FIT pipeline not started", activity_id)
            return

    pipeline(
        [
            _actor_download_fit_file.message(user=user, activity_id=activity_id, force=force),
            _actor_process_fit_file.message(user=user),
            _actor_post_process_fit_file.message(user=user, activity_id=activity_id),
            _actor_update_analityc_tables.message(user=user, activity_id=activity_id),
            _actor_send_activity_notification.message(user=user, activity_id=activity_id),
        ]
    ).run()

    actor_after_activity_update.send(user=user, dt=activity.start_date_local)


def _is_hidden_in_intervals(client: IntervalsSyncClient, activity_id: str, remote: dict) -> bool:
    """True if Intervals.icu keeps only an empty record of the activity (issue #554).

    Intervals.icu can answer 200 for an activity that it no longer shows to the
    athlete, a second import of the same file for example. Such a record has no
    training load and no sync date, and it is not in the activity list of its
    day. All three must hold. The list proves it only with an activity we can
    read: an empty day or one with only Strava activities proves nothing.
    """
    # A missing key is not a null: a renamed field must not look like a hidden record.
    if remote.get("icu_training_load", 0) is not None or remote.get("icu_sync_date", 0) is not None:
        return False
    try:
        dt = date.fromisoformat((remote.get("start_date_local") or "")[:10])
    except ValueError:
        return False
    listed = client.get_activities(oldest=dt, newest=dt)
    if any(a.id == activity_id for a in listed):
        return False
    return any((a.source or "").upper() != "STRAVA" for a in listed)


@dramatiq.actor(queue_name="default")
@validate_call
@user_local_day
def actor_delete_activity(user: UserDTO, activity_id: str) -> None:
    """Drop an activity that is gone from Intervals.icu and recompute its day (issues #519, #554).

    Deletes only after Intervals.icu confirms it, with a 404 or with a hidden
    record (see ``_is_hidden_in_intervals``): a forged webhook or an incomplete
    activity list must not cost the athlete data.
    """
    try:
        with IntervalsSyncClient.for_user(user) as client:
            remote = client.get_activity_detail(activity_id)
            gone = remote is None or _is_hidden_in_intervals(client, activity_id, remote)
    except IntervalsAccessError as e:
        logger.info("Skipping deletion of activity %s for user %d: %s", activity_id, user.id, e)
        return
    if not gone:
        logger.warning("Activity %s of user %d still exists in Intervals.icu, not deleted", activity_id, user.id)
        return

    dt = Activity.delete_for_user(user.id, activity_id)
    if dt is None:
        logger.info("Activity %s of user %d: nothing deleted", activity_id, user.id)
        return
    logger.info("Deleted activity %s of user %d (%s)", activity_id, user.id, dt)

    actor_after_activity_update.send(user=user, dt=dt)
    today = local_today()
    if dt < today:
        # POST is written by the next day's run; wait for the log refill above.
        actor_fill_training_log_post.send_with_options(
            kwargs={"user": user, "dt": dt + timedelta(days=1)}, delay=60 * 1000
        )
        actor_after_activity_update.send(user=user, dt=today)
        actor_recalc_sport_load.send(user=user, from_dt=dt)
    actor_snapshot_endurance_scores.send(user_id=user.id)
    (_FIT_DIR / f"{activity_id}.fit").unlink(missing_ok=True)


@dramatiq.actor(queue_name="default")
@validate_call
@user_local_day
def actor_fetch_user_activities(
    user: UserDTO,
    oldest: DateDTO | None = None,
    newest: DateDTO | None = None,
    force: bool = False,
    force_inactive: bool = False,
):
    # Webhook-driven (ACTIVITY_UPLOADED tail) + cron + CLI. Dormancy gate
    # skips API quota for inactive users; CLI sets `force_inactive=True` for
    # admin backfills.
    if not force_inactive and is_user_dormant(user.id, "actor_fetch_user_activities"):
        return

    today = local_today()
    _newest = newest or today
    _oldest = oldest or (today - timedelta(days=30))

    try:
        with IntervalsSyncClient.for_user(user) as client:
            activities: list[ActivityDTO] = client.get_activities(oldest=_oldest, newest=_newest)
    except IntervalsAccessError as e:
        logger.info("Skipping activities fetch for user %d: %s", user.id, e)
        return

    # Strava activities cannot be read via Intervals.icu API (licensing).
    # Skip them entirely so they never enter the DB or trigger downstream fetches.
    before = len(activities)
    activities = [a for a in activities if (a.source or "").upper() != "STRAVA"]
    skipped = before - len(activities)
    if skipped:
        logger.info("Skipped %d Strava activity(ies) for user %s — Intervals.icu API blocks them", skipped, user.id)

    if not activities:
        return

    stored_date = Activity.get_earliest_date(user.id, [a.id for a in activities])
    activity_ids = Activity.save_bulk(user, activities=activities)
    # Before the early return: save_bulk reports only new rows, but it also updates
    # the stored ones. An activity can be moved away from a day inside the window
    # (no longer in the answer) or before it, so both dates count.
    window_start = _oldest.isoformat()
    actor_recalc_sport_load.send(user=user, from_dt=min(window_start, stored_date or window_start))

    if force:
        activity_ids = [a.id for a in activities]

    if not activity_ids:
        return

    g = group([actor_update_activity_details.message(user=user, activity_id=aid, force=force) for aid in activity_ids])
    g.run()

    # Endurance Score Level-1 hook (spec §7.0). Fire-and-forget — new
    # activities shift Duration/Consistency/Recovery components in the 28d/8w
    # windows. Idempotent upsert in `EnduranceScore.upsert` makes re-fires
    # safe (this hook + actor_user_wellness hook + Level-2 cron).
    actor_snapshot_endurance_scores.send(user_id=user.id)


@dramatiq.actor(queue_name="default")
@validate_call
def actor_send_achievement_notification(user: UserDTO, activity: dict) -> None:
    """Send Telegram notification about activity achievements.

    Reads the raw webhook payload, not the DB: the notification goes out even when the rows were not saved.
    """
    set_language(user.language or "ru")

    achievement_lines = build_achievement_lines(
        activity.get("icu_achievements"),
        sport=activity.get("type"),
        ftp=activity.get("icu_rolling_ftp"),
        ftp_delta=activity.get("icu_rolling_ftp_delta"),
    )
    if not achievement_lines:
        return

    lines: list[str] = [f"🏆 {_('Новое достижение!')}"]
    activity_name = activity.get("name") or activity.get("type")
    if activity_name:
        lines.append(activity_name)
    lines.extend(achievement_lines)

    ctl = activity.get("icu_ctl")
    if ctl is not None:
        lines.append(f"📊 CTL: {ctl:.0f}")

    tg = TelegramTool(user=user)
    tg.send_message(text="\n".join(lines))


_SIGNATURE_MARKERS = ("endurai.me", "Readiness")
_SIGNATURE_LINK = "→ endurai.me"

_SPORT_EMOJI = {
    "Run": "🏃",
    "TrailRun": "🏃",
    "Ride": "🚴",
    "VirtualRide": "🚴",
    "MountainBikeRide": "🚵",
    "Swim": "🏊",
    "Walk": "🚶",
    "Hike": "🥾",
    "WeightTraining": "🏋️",
    "Workout": "💪",
}


def _already_signed(name: str, description: str = "") -> bool:
    text = f"{name} {description}"
    return any(m in text for m in _SIGNATURE_MARKERS)


def _sport_emoji(sport: str | None) -> str:
    return _SPORT_EMOJI.get(sport or "", "💪")


# Comparison-marker rendering — turns `compute_activity_comparison` output into
# prompt context. Strava already shows distance/time/pace; the unique value is
# "this session vs how the athlete usually does this kind of work".
_CMP_BAND_RU = {"better": "лучше нормы", "worse": "хуже нормы", "neutral": "на уровне нормы"}


def _fmt_pace_sec(sec: float) -> str:
    sec = round(sec)
    return f"{sec // 60}:{sec % 60:02d}/км"


def _render_comparison_markers(comparison: dict) -> list[str]:
    """Render comparison markers into prompt lines. Empty list when unavailable."""
    if not comparison or not comparison.get("available"):
        return []
    markers = comparison.get("markers") or []
    if not markers:
        return []

    out = [
        f"Сравнение с похожими сессиями атлета (n={comparison.get('pool_n')}, "
        f"окно {comparison.get('window_days')} дней):"
    ]
    for m in markers:
        key, val, norm, band = m["key"], m["value"], m["norm_median"], m.get("band")
        verdict = _CMP_BAND_RU.get(band, "")
        if key == "decoupling":
            line = f"- Decoupling (кардиодрифт, ниже=лучше): {val:.1f}% vs норма {norm:.1f}%"
        elif key == "ef":
            line = f"- EF (аэробная эффективность, выше=лучше): {val:.2f} vs норма {norm:.2f}"
        elif key == "np":
            line = f"- Норм. мощность (выше=лучше): {val:.0f}W vs норма {norm:.0f}W"
        elif key == "pace":
            line = f"- Темп (ниже=лучше): {_fmt_pace_sec(val)} vs норма {_fmt_pace_sec(norm)}"
        elif key == "avg_hr":
            line = f"- Средний пульс (нейтрально, но контекст): {val:.0f} vs норма {norm:.0f}"
        elif key == "vi":
            line = f"- VI (ровность, ближе к 1.0=ровнее): {val:.2f} vs норма {norm:.2f}"
        else:
            continue
        out.append(f"{line} — {verdict}" if verdict else line)
    return out


def _render_form_context(activity: Activity, wellness: Wellness | None) -> list[str]:
    """Training-load / form / recovery context — none of which Strava surfaces."""
    lines: list[str] = []
    if activity.icu_training_load:
        lines.append(f"TSS: {activity.icu_training_load:.0f}")
    if wellness:
        if wellness.recovery_score is not None:
            lines.append(f"Recovery: {wellness.recovery_score:.0f}/100 ({wellness.recovery_category or ''})")
        if wellness.ctl is not None:
            lines.append(f"CTL (форма): {wellness.ctl:.0f}")
        tsb = (wellness.ctl - wellness.atl) if wellness.ctl is not None and wellness.atl is not None else None
        if tsb is not None:
            lines.append(f"TSB: {tsb:+.0f}")
    return lines


def _generate_signature_prompt(
    activity: Activity,
    wellness: Wellness | None,
    comparison: dict | None = None,
) -> str:
    """Build a prompt for Claude to generate a Russian title + feed description.

    The text is for the public Strava feed (read by others, not the athlete), so:
    third person, no second-person address, and NO distance/time/pace/elevation —
    Strava already shows those. The unique angle is the comparison markers ("vs the
    athlete's norm for this kind of session") plus training-load/form context.
    """
    sport = activity.type or "Activity"
    cmp_lines = _render_comparison_markers(comparison or {})
    lines = [
        "Ты — триатлон-тренер. Сгенерируй короткий заголовок и описание на 2-3 предложения",
        "для публичной ленты Strava (его читают ДРУГИЕ люди, не сам атлет).",
        "Пиши на русском, в третьем лице про атлета, без обращения на «ты». Без эмодзи.",
        "",
        f"Спорт: {sport}",
    ]
    lines.extend(_render_form_context(activity, wellness))
    if cmp_lines:
        lines.append("")
        lines.extend(cmp_lines)

    lines.append("")
    lines.append("Правила:")
    lines.append("- НЕ упоминай дистанцию, время, темп и набор высоты — это уже видно в Strava.")
    lines.append("  Пиши только то, чего там нет: сравнение с нормой атлета, нагрузку, форму, эффективность.")
    if cmp_lines:
        lines.append("- Опирайся на сравнение с похожими сессиями: выбери 2-3 самых содержательных маркера.")
        lines.append("  Пульс/VI — нейтральные: используй как контекст («та же работа на пульсе ниже нормы»),")
        lines.append("  а не выбрасывай. Decoupling может отсутствовать для интервалов — это нормально.")
    else:
        lines.append("- Сравнения с нормой нет — опиши смысл сессии через нагрузку (TSS), форму и восстановление.")
    lines.append("- Заголовок: до 40 символов. Смысловой тип сессии, БЕЗ дистанции/времени/темпа.")
    lines.append("  Например: «Интервалы Z4 — экономичный пульс», «Аэробный объём, Z1-2». Без эмодзи.")
    lines.append("- Описание: 2-3 предложения. Без хэштегов, без рекламного тона.")
    lines.append("- НЕ добавляй ссылку или подпись (добавляются автоматически).")
    lines.append("")
    lines.append('Ответь как JSON: {"title": "...", "description": "..."}')
    return "\n".join(lines)


_SPORT_RU = {
    "Run": "Бег",
    "TrailRun": "Трейл",
    "Ride": "Вело",
    "VirtualRide": "Вело на станке",
    "MountainBikeRide": "МТБ",
    "Swim": "Плавание",
    "Walk": "Прогулка",
    "Hike": "Поход",
    "WeightTraining": "Силовая",
    "Workout": "Тренировка",
}


def _fallback_signature(
    activity: Activity,
    wellness: Wellness | None,
) -> tuple[str, str]:
    """Template fallback (Claude down / thin pool). Russian, no Strava duplicates —
    no distance/time/pace; lead with training-load and form context instead."""
    sport = activity.type or "Activity"
    sport_ru = _SPORT_RU.get(sport, sport)
    tss = activity.icu_training_load
    if tss:
        descriptor = f"{sport_ru} · {tss:.0f} TSS"
        summary = f"{tss:.0f} TSS в копилку."
    else:
        descriptor = sport_ru
        summary = f"{sport_ru} — сессия записана."

    desc_lines = [summary]
    if wellness:
        if wellness.ctl is not None:
            desc_lines.append(f"Форма (CTL) {wellness.ctl:.0f}.")
        if wellness.recovery_score is not None:
            desc_lines.append(f"Восстановление {wellness.recovery_score:.0f}/100.")

    return descriptor, _compose_description(desc_lines)


def _compose_description(body_lines: list[str]) -> str:
    parts = [line for line in body_lines if line]
    parts.append("")
    parts.append(_SIGNATURE_LINK)
    return "\n".join(parts)


def _parse_signature_json(text: str) -> dict:
    """Parse Claude response — tolerate ```json fences and surrounding prose."""
    stripped = text.strip()
    if stripped.startswith("```"):
        stripped = stripped.split("```", 2)[1]
        if stripped.lower().startswith("json"):
            stripped = stripped[4:]
        stripped = stripped.strip()
    start = stripped.find("{")
    if start == -1:
        raise ValueError("no JSON object in response")
    obj, _ = json.JSONDecoder().raw_decode(stripped[start:])
    if not isinstance(obj, dict):
        raise ValueError("expected JSON object")
    return obj


@dramatiq.actor(queue_name="default")
@validate_call
@user_local_day
def actor_rename_activity(user: UserDTO, activity_id: str) -> None:
    """Rename activity with AI-generated promo title/description.

    Called with a 5-minute delay from ACTIVITY_UPLOADED webhook.
    Uses Claude for unique text, falls back to template on error.
    """
    if not settings.STRAVA_SIGNATURE_ENABLED:
        return

    with get_sync_session() as session:
        activity = session.get(Activity, activity_id)
        if not activity:
            return
        if activity.type == "Other":
            return  # skip yoga/mobility/strength

        detail = session.execute(
            select(ActivityDetail).where(ActivityDetail.activity_id == activity_id)
        ).scalar_one_or_none()

        # Get wellness for context
        dt = str(activity.start_date_local)[:10]
        wellness = session.execute(
            select(Wellness).where(Wellness.user_id == user.id, Wellness.date == dt)
        ).scalar_one_or_none()

        # Intervals.icu bakes today's *planned* workouts into ctl/atl, so a fresh
        # upload reads as if the planned session inflated form. De-plan to the
        # actual-only loads (yesterday rolled forward + today's completed TSS)
        # before it goes into the public Strava signature. Past days are already
        # actual — planning only inflates today/future — so skip the recompute.
        # Detach the row first: this de-plan is an in-memory read-only adjustment
        # for the signature, never persisted — expunge guards against a future
        # commit() in this block silently overwriting the real Intervals.icu loads.
        # Snapshot today once and pin the recompute to it — otherwise a run that
        # crosses midnight could pass this guard for the activity's date while
        # the recompute internally rolls over to the next day.
        today = local_today()
        if wellness is not None and dt == today.isoformat():
            recomputed = recompute_today_loads_sync(user.id, today)
            if recomputed is not None:
                session.expunge(wellness)
                wellness.ctl, wellness.atl, _ = recomputed

    # Idempotency: fetch current name from Intervals.icu and check if already signed
    try:
        with IntervalsSyncClient.for_user(user) as client:
            remote = client.get_activity_detail(activity_id)
    except IntervalsRateLimitError:
        raise  # quota deferral — QuotaAwareRetries re-enqueues after Retry-After
    except IntervalsAccessError as e:
        logger.info("Skipping rename for user %d activity %s: %s", user.id, activity_id, e)
        return
    except Exception:
        logger.warning("Failed to fetch activity detail for rename check %s", activity_id)
        return
    if not remote:
        return
    current_name = remote.get("name", "")
    current_desc = remote.get("description") or ""
    if _already_signed(current_name, current_desc):
        return

    # "This session vs the athlete's norm" markers — the unique, feed-worthy angle
    # that Strava never shows. Reuses the deterministic comparison from the activity
    # page via its sync twin (the async path's asyncpg pool is event-loop-bound and
    # unsafe to drive with asyncio.run from a multi-threaded sync worker).
    comparison: dict | None = None
    if detail is not None:
        try:
            comparison = compute_activity_comparison_sync(user.id, activity, detail)
        except Exception:
            logger.warning("Comparison markers failed for %s, proceeding without", activity_id, exc_info=True)

    # Try Claude, fallback to template
    descriptor, description = _fallback_signature(activity, wellness)
    try:
        prompt = _generate_signature_prompt(activity, wellness, comparison)
        client = anthropic.Anthropic(api_key=settings.ANTHROPIC_API_KEY.get_secret_value())
        resp = client.messages.create(
            model=CLAUDE_MODEL,
            max_tokens=2000,  # mostly room for thinking; the prompt sets the length of the text
            output_config={"effort": CLAUDE_EFFORT_SINGLE_SHOT},
            messages=[{"role": "user", "content": prompt}],
        )
        if resp.stop_reason != "end_turn":
            raise RuntimeError(f"Claude stopped with stop_reason={resp.stop_reason}")
        text = next(b.text for b in resp.content if b.type == "text")
        parsed = _parse_signature_json(text)
        descriptor = (parsed.get("title") or descriptor)[:40]
        ai_desc = parsed.get("description")
        if ai_desc:
            description = _compose_description([ai_desc.strip()])
    except Exception:
        logger.warning("Claude signature generation failed for %s, using template", activity_id, exc_info=True)

    title = f"{_sport_emoji(activity.type)} {descriptor}".strip()[:60]

    # Push to Intervals.icu
    try:
        with IntervalsSyncClient.for_user(user) as client:
            client.update_activity(activity_id, {"name": title, "description": description})
        logger.info("Renamed activity %s for user %d: %s", activity_id, user.id, title)
    except IntervalsRateLimitError:
        raise  # quota deferral — QuotaAwareRetries re-enqueues after Retry-After
    except IntervalsAccessError as e:
        logger.info("Skipping rename push for user %d activity %s: %s", user.id, activity_id, e)
    except Exception:
        logger.exception("Failed to rename activity %s for user %d", activity_id, user.id)

"""Intervals.icu webhook receiver — parses push events, verifies secret,
resolves tenant, dispatches actors for supported event types.
"""

import inspect
import logging
from typing import Any

import sentry_sdk
from fastapi import Request
from pydantic import BaseModel, TypeAdapter, ValidationError

from api.auth import secrets_match
from api.dto import IntervalsWebhookEvent, IntervalsWebhookPayload
from config import settings
from data.db import Activity, ActivityAchievement, ActivityDetail, ActivityWeather, User, UserDTO, get_session
from data.intervals.dto import ActivityDTO, SportSettingsDTO, WellnessDTO
from tasks.actors import (
    actor_delete_activity,
    actor_recalc_sport_load,
    actor_rename_activity,
    actor_save_fitness_projection,
    actor_send_achievement_notification,
    actor_sync_athlete_goals,
    actor_sync_athlete_settings,
    actor_update_activity_details,
    actor_user_scheduled_workouts,
    actor_user_wellness,
)

from . import router

logger = logging.getLogger(__name__)

# Map each known event type to the DTO used to parse items in `records`.
_EVENT_RECORD_MODELS: dict[str, type[BaseModel] | None] = {
    "WELLNESS_UPDATED": WellnessDTO,
    "SPORT_SETTINGS_UPDATED": SportSettingsDTO,
    "ACTIVITY_UPLOADED": ActivityDTO,
    "ACTIVITY_ANALYZED": ActivityDTO,
    "ACTIVITY_UPDATED": ActivityDTO,
    # Unknown / unsampled:
    "FITNESS_UPDATED": None,
    "CALENDAR_UPDATED": None,
    "ACTIVITY_DELETED": None,
    "ACTIVITY_ACHIEVEMENTS": None,
    "APP_SCOPE_CHANGED": None,
}

_KNOWN_EVENT_TYPES = frozenset(_EVENT_RECORD_MODELS.keys())

# ACTIVITY_ACHIEVEMENTS payload key → ActivityDetail.patch kwarg. Only keys
# actually present in `event.activity` are forwarded — see comment near the
# patch call about preserving the `_UNSET` vs explicit-None contract.
_ACHIEVEMENT_PATCH_FIELDS: dict[str, str] = {
    "carbs_used": "carbs_used",
    "icu_rolling_ftp": "rolling_ftp",
    "icu_rolling_ftp_delta": "rolling_ftp_delta",
    "icu_rolling_w_prime": "rolling_w_prime",
    "icu_rolling_p_max": "rolling_p_max",
    "icu_ctl": "ctl_snapshot",
    "icu_atl": "atl_snapshot",
}


def _format_validation_errors(exc: ValidationError) -> list[str]:
    """Turn a Pydantic ``ValidationError`` into PII-safe metadata strings."""
    sanitized: list[str] = []
    for err in exc.errors(include_input=False):
        loc = ".".join(str(part) for part in err.get("loc", ())) or "<root>"
        error_type = err.get("type", "unknown")
        sanitized.append(f"{loc}:{error_type}")
    return sanitized


def _event_field_names(event: IntervalsWebhookEvent) -> str:
    """Names of the top-level fields that have a value, for the first 5 records (``;`` between records).

    The values are health data and must not get into the log. The one exception is the ``id`` of a
    WELLNESS_UPDATED record: it is the day of the record, and it goes before the names.
    """
    records = event.records or event.sport_settings or ([event.activity] if event.activity else [])
    is_wellness = event.type.strip().upper() == "WELLNESS_UPDATED"
    parts: list[str] = []
    for record in records[:5]:
        names = ",".join(sorted(k for k, v in record.items() if v is not None))
        parts.append(f"{record.get('id')}:{names}" if is_wellness else names)
    return ";".join(parts)


def _verify_webhook_secret(payload: IntervalsWebhookPayload) -> bool:
    """Compare ``payload.secret`` against ``INTERVALS_WEBHOOK_SECRET`` in constant time."""
    expected = settings.INTERVALS_WEBHOOK_SECRET.get_secret_value()
    if not expected:
        logger.warning(
            "Intervals webhook received but INTERVALS_WEBHOOK_SECRET is not set — "
            "accepting all requests (debug mode). Set the env var to enforce "
            "verification."
        )
        return True

    if not payload.secret or not secrets_match(payload.secret, expected):
        logger.warning(
            "Intervals webhook secret mismatch, dropping payload events=%d",
            len(payload.events),
        )
        return False
    return True


# ---------------------------------------------------------------------------
# Dispatchers — one function per supported event type.
# ---------------------------------------------------------------------------


def _dispatch_wellness(user: UserDTO, event: IntervalsWebhookEvent) -> None:
    if not event.records:
        return

    wellness_dtos = TypeAdapter(list[WellnessDTO]).validate_python(event.records)

    # Sort by updated ascending — process oldest records first
    wellness_dtos.sort(key=lambda w: str(w.updated or ""))

    for wellness_dto in wellness_dtos:
        actor_user_wellness.send(
            user=user,
            dt=wellness_dto.id,
            wellness=wellness_dto,
        )


def _dispatch_calendar(user: UserDTO) -> None:
    """Dispatch workouts + goals sync from CALENDAR_UPDATED event."""
    actor_user_scheduled_workouts.send(user=user)
    actor_sync_athlete_goals.send(user=user)


def _dispatch_sport_settings(user: UserDTO, event: IntervalsWebhookEvent) -> None:
    """Dispatch settings sync from SPORT_SETTINGS_UPDATED event.

    Parses sport_settings from the webhook payload and passes directly
    to the actor, avoiding a redundant API call to Intervals.icu.
    """
    parsed = TypeAdapter(list[SportSettingsDTO]).validate_python(event.sport_settings)
    actor_sync_athlete_settings.send(user=user, sport_settings=parsed)


async def _dispatch_scope_changed(user: User, event: IntervalsWebhookEvent) -> None:
    """Handle APP_SCOPE_CHANGED — update scope or clear tokens on deauthorize."""
    async with get_session() as session:
        db_user = await session.get(User, user.id)
        if not db_user:
            return
        if event.deauthorized:
            db_user.clear_oauth_tokens()
            logger.warning("User %d deauthorized Intervals.icu OAuth", user.id)
        elif event.scope is not None:
            db_user.intervals_oauth_scope = event.scope
            logger.info("Updated OAuth scope for user %d: %s", user.id, event.scope)
        await session.commit()


async def _dispatch_achievements(user: UserDTO, event: IntervalsWebhookEvent) -> None:
    """Persist achievements + send Telegram notification from ACTIVITY_ACHIEVEMENTS.

    Two side effects:
      1. ``ActivityAchievement.save_bulk`` — durable storage for the social-
         share UI (power PRs, FTP changes, future milestone types). Idempotent
         under webhook redelivery via the unique key.
      2. ``actor_send_achievement_notification`` — Telegram one-shot. Async
         actor invocation continues to be best-effort (no awaiting completion).

    Save BEFORE notify so a Telegram outage doesn't cost us the data.
    """
    if not event.activity:
        return
    activity_id = event.activity.get("id")
    if activity_id:
        # Tenant-scoped existence check: refuse to write achievements for an
        # activity_id that does NOT belong to ``user.id``. Closes a webhook-
        # tampering vector where a foreign activity_id (or one belonging to
        # another tenant) would otherwise create a row attributing someone
        # else's PR to this user. Also a clean skip for the legitimate race:
        # ACTIVITY_ACHIEVEMENTS arriving before ACTIVITY_UPLOADED persisted
        # the parent row (Strava-source activity, ordering glitch, etc.).
        # See ``docs/MULTI_TENANT_SECURITY_SPEC.md`` T19.
        if not await Activity.exists_for_user(user_id=user.id, activity_id=str(activity_id)):
            logger.info(
                "Achievement webhook for unknown/foreign activity_id=%s user_id=%d — skip persist",
                activity_id,
                user.id,
            )
        else:
            try:
                inserted = await ActivityAchievement.save_bulk(
                    user_id=user.id,
                    activity_id=str(activity_id),
                    activity=event.activity,
                )
                if inserted:
                    logger.info(
                        "Saved %d new achievement(s) for user_id=%d activity_id=%s",
                        inserted,
                        user.id,
                        activity_id,
                    )
            except Exception as e:
                # Don't let a persistence error block the Telegram notification —
                # the user benefits from the realtime ping even if our archive
                # missed this row. Sentry sees the error via the global capture.
                sentry_sdk.capture_exception(e)
                logger.warning(
                    "ActivityAchievement.save_bulk failed for user_id=%d activity_id=%s: %s",
                    user.id,
                    activity_id,
                    e,
                )

            # WEBHOOK_DATA_CAPTURE Phase 1: layer rolling power model + CTL/ATL
            # snapshot + carbs onto activity_details. The achievements webhook
            # is the only place these arrive, and Intervals.icu sends it only
            # for an activity with a record. Read directly from the dict (matches
            # `ActivityAchievement.save_bulk`'s style) — no Pydantic round-trip.
            # Pass only keys actually present in the payload — `patch()` treats
            # explicit `None` as "clear", so a partial webhook (without e.g.
            # `icu_rolling_ftp`) must NOT collide with the `_UNSET` sentinel.
            try:
                a = event.activity
                patch_kwargs = {kw: a[src] for src, kw in _ACHIEVEMENT_PATCH_FIELDS.items() if src in a}
                if patch_kwargs:
                    await ActivityDetail.patch(str(activity_id), **patch_kwargs)
            except Exception as e:
                sentry_sdk.capture_exception(e)
                logger.warning(
                    "ActivityDetail.patch(rolling/snapshot) failed for activity_id=%s: %s",
                    activity_id,
                    e,
                )
    actor_send_achievement_notification.send(user=user, activity=event.activity)


def _dispatch_fitness(user: UserDTO, event: IntervalsWebhookEvent) -> None:
    """Hand FITNESS_UPDATED batch to the actor: it saves the projection and
    writes today's recalculated CTL/ATL into the wellness row in place.
    """
    if not event.records:
        return
    actor_save_fitness_projection.send(user=user, records=event.records)


def _is_stub_activity(activity: dict[str, Any]) -> bool:
    """Intervals.icu occasionally fires ACTIVITY_UPLOADED/UPDATED with a
    deleted activity stub (only id + boolean/zero defaults, no
    ``start_date_local``). See ``docs/INTERVALS_WEBHOOKS_RESEARCH.md``
    ACTIVITY_DELETED section.
    """
    return "start_date_local" not in activity


async def _dispatch_activity_uploaded(user: UserDTO, event: IntervalsWebhookEvent) -> None:
    """Save new activity and run full details pipeline + delayed rename."""
    if not event.activity:
        return
    if _is_stub_activity(event.activity):
        # Log the skip so an Intervals.icu payload-shape change (renamed key,
        # newly-optional ``start_date_local``) doesn't silently lose activities.
        logger.info(
            "Skipping stub ACTIVITY_UPLOADED for user_id=%d activity_id=%s",
            user.id,
            event.activity.get("id"),
        )
        return

    dto = ActivityDTO.model_validate(event.activity)
    # The activity can be stored already, and on another day (bootstrap, sync, redelivery).
    stored_date = await Activity.get_earliest_date(user.id, [dto.id])
    await Activity.save_bulk(user.id, [dto])
    # save_bulk skips a row of another user. The weather and details tables have
    # no user_id, so the writes below need their own check (T19).
    if not await Activity.exists_for_user(user_id=user.id, activity_id=dto.id):
        logger.warning("ACTIVITY_UPLOADED for foreign activity_id=%s user_id=%d — skip", dto.id, user.id)
        return

    # WEBHOOK_DATA_CAPTURE Phase 1: persist weather + trimp before kicking off
    # the details-fetch actor. Both come straight from the webhook payload, no
    # extra API call. Indoor / virtual rides have has_weather=False — skip.
    # `@dual` on each ORM method keeps the FastAPI event loop unblocked.
    if dto.has_weather:
        try:
            await ActivityWeather.upsert_from_dto(dto)
        except Exception as e:
            sentry_sdk.capture_exception(e)
            logger.warning("ActivityWeather.upsert_from_dto failed for %s: %s", dto.id, e)
    # WEBHOOK_DATA_CAPTURE Phase 1 + 2: trimp (Phase 1) + warmup/cooldown/
    # polarization (Phase 2) all ride along on ACTIVITY_UPLOADED. Skip None
    # values so the _UNSET sentinel preserves whatever was already written
    # (e.g. by a redelivered webhook or out-of-order details fetch).
    upload_patch: dict[str, object] = {}
    if dto.trimp is not None:
        upload_patch["trimp"] = dto.trimp
    if dto.icu_warmup_time is not None:
        upload_patch["warmup_time_sec"] = dto.icu_warmup_time
    if dto.icu_cooldown_time is not None:
        upload_patch["cooldown_time_sec"] = dto.icu_cooldown_time
    if dto.polarization_index is not None:
        upload_patch["polarization_index"] = dto.polarization_index
    if upload_patch:
        try:
            await ActivityDetail.patch(dto.id, **upload_patch)
        except Exception as e:
            sentry_sdk.capture_exception(e)
            logger.warning(
                "ActivityDetail.patch(%s) failed for %s: %s",
                ",".join(upload_patch.keys()),
                dto.id,
                e,
            )

    actor_update_activity_details.send(user=user, activity_id=dto.id)
    new_date = dto.start_date_local.isoformat()
    actor_recalc_sport_load.send(user=user, from_dt=min(new_date, stored_date or new_date))
    # Delayed rename (5 min) — gated by per-user allowlist while AI-generated
    # title/description are in private beta. Global kill-switch lives in the
    # actor (settings.STRAVA_SIGNATURE_ENABLED); allowlist keeps the queue clean
    # for tenants who would otherwise enqueue a no-op every upload.
    if user.id in settings.STRAVA_SIGNATURE_USER_IDS:
        actor_rename_activity.send_with_options(
            kwargs={"user": user, "activity_id": dto.id},
            delay=5 * 60 * 1000,  # 5 minutes in milliseconds
        )


async def _dispatch_activity_updated(user: UserDTO, event: IntervalsWebhookEvent) -> None:
    """Save updated / re-analyzed activity to DB (ACTIVITY_UPDATED + ACTIVITY_ANALYZED).

    Recalculates the per-sport load only when the stored date, type or load changed.
    No other actors: ``actor_rename_activity`` fires this event too, and an actor
    that writes to Intervals.icu would close the rename→update loop.
    """
    if not event.activity:
        return
    if _is_stub_activity(event.activity):
        logger.info(
            "Skipping stub ACTIVITY_UPDATED for user_id=%d activity_id=%s",
            user.id,
            event.activity.get("id"),
        )
        return

    dto = ActivityDTO.model_validate(event.activity)
    # Compare the stored rows, not the payload: save_bulk keeps the stored load
    # when the record has none, and skips an activity of another user.
    before = await Activity.get_load_key(user.id, dto.id)
    await Activity.save_bulk(user.id, [dto])
    after = await Activity.get_load_key(user.id, dto.id)
    if after and after != before:
        actor_recalc_sport_load.send(user=user, from_dt=min(after[0], before[0]) if before else after[0])


def _dispatch_activity_deleted(user: UserDTO, event: IntervalsWebhookEvent) -> None:
    """Drop our copy. The payload is a stub: only ``id`` is usable."""
    activity_id = (event.activity or {}).get("id")
    if activity_id:
        actor_delete_activity.send(user=user, activity_id=str(activity_id))


# ---------------------------------------------------------------------------
# Main webhook handler
# ---------------------------------------------------------------------------


async def _handle_webhook_event(event: IntervalsWebhookEvent) -> None:
    """Resolve tenant, parse records, monitor, and dispatch."""
    normalized_type = event.type.strip().upper()

    user = await User.get_by_athlete_id(event.athlete_id)
    if user is None:
        logger.warning(
            "Intervals webhook for unknown athlete_id=%s event_type=%s — skipping",
            event.athlete_id,
            event.type,
        )
        return

    if normalized_type not in _KNOWN_EVENT_TYPES:
        logger.info(
            "Intervals webhook unknown event type=%s normalized=%s user_id=%s fields=%s event_fields=%s",
            event.type,
            normalized_type,
            user.id,
            _event_field_names(event),
            ",".join(sorted(event.model_extra or {})),
        )
        return

    # Parse records into typed DTOs — drift detection.
    parsed_count = 0
    parse_errors: list[str] = []
    model_cls = _EVENT_RECORD_MODELS.get(normalized_type)
    if model_cls is not None:
        for i, record in enumerate(event.records):
            try:
                model_cls.model_validate(record)
                parsed_count += 1
            except ValidationError as e:
                sanitized = _format_validation_errors(e)
                parse_errors.append(f"record[{i}]: {','.join(sanitized)}")

    logger.info(
        "Intervals webhook event type=%s normalized=%s user_id=%s athlete_id=%s "
        "records=%d parsed=%d errors=%d fields=%s timestamp=%s",
        event.type,
        normalized_type,
        user.id,
        event.athlete_id,
        len(event.records),
        parsed_count,
        len(parse_errors),
        _event_field_names(event),
        event.timestamp,
    )
    if parse_errors:
        logger.warning(
            "Intervals webhook DTO parse errors event_type=%s user_id=%s: %s",
            normalized_type,
            user.id,
            "; ".join(parse_errors[:5]),
        )

    # Dispatch actors for supported event types.
    user_dto = UserDTO.model_validate(user)
    dispatchers: dict[str, Any] = {
        "WELLNESS_UPDATED": lambda: _dispatch_wellness(user_dto, event),
        "CALENDAR_UPDATED": lambda: _dispatch_calendar(user_dto),
        "SPORT_SETTINGS_UPDATED": lambda: _dispatch_sport_settings(user_dto, event),
        "APP_SCOPE_CHANGED": lambda: _dispatch_scope_changed(user, event),
        "FITNESS_UPDATED": lambda: _dispatch_fitness(user_dto, event),
        "ACTIVITY_ACHIEVEMENTS": lambda: _dispatch_achievements(user_dto, event),
        "ACTIVITY_UPLOADED": lambda: _dispatch_activity_uploaded(user_dto, event),
        "ACTIVITY_UPDATED": lambda: _dispatch_activity_updated(user_dto, event),
        # Manual TSS edit / re-analyze in Intervals UI fires ACTIVITY_ANALYZED
        # (not ACTIVITY_UPDATED) with the recalculated icu_training_load.
        "ACTIVITY_ANALYZED": lambda: _dispatch_activity_updated(user_dto, event),
        "ACTIVITY_DELETED": lambda: _dispatch_activity_deleted(user_dto, event),
    }
    dispatcher = dispatchers.get(normalized_type)
    if dispatcher is not None:
        result = dispatcher()
        if inspect.isawaitable(result):
            await result


@router.post("/webhook")
async def intervals_webhook(request: Request) -> dict:
    """Receive push webhooks from Intervals.icu.

    Always returns 200 — Intervals.icu retries/disables the webhook on 4xx/5xx.
    Supported dispatchers: WELLNESS_UPDATED → ``actor_user_wellness``,
    CALENDAR_UPDATED → ``actor_user_scheduled_workouts`` + ``actor_sync_athlete_goals``,
    SPORT_SETTINGS_UPDATED → ``actor_sync_athlete_settings``,
    APP_SCOPE_CHANGED → update scope / clear tokens on deauthorize,
    FITNESS_UPDATED → save projection + write today's CTL/ATL into wellness,
    ACTIVITY_ACHIEVEMENTS → Telegram notification,
    ACTIVITY_UPLOADED → direct save + ``actor_update_activity_details``,
    ACTIVITY_UPDATED / ACTIVITY_ANALYZED → direct save only,
    ACTIVITY_DELETED → ``actor_delete_activity``.
    """

    try:
        raw_body = await request.json()
    except Exception:
        raw = await request.body()
        logger.warning("Intervals webhook non-JSON body size=%d", len(raw))
        return {"status": "ok"}

    try:
        payload = IntervalsWebhookPayload.model_validate(raw_body)
    except ValidationError as e:
        sanitized = _format_validation_errors(e)
        logger.warning(
            "Intervals webhook invalid payload error_count=%d fields=%s",
            len(sanitized),
            sanitized[:10],
        )
        return {"status": "ok"}

    if not _verify_webhook_secret(payload):
        return {"status": "ok"}

    for event in payload.events:
        try:
            await _handle_webhook_event(event)
        except Exception:
            logger.exception(
                "Intervals webhook handler failed for event type=%s athlete_id=%s",
                event.type,
                event.athlete_id,
            )
            with sentry_sdk.new_scope() as scope:
                scope.set_tag("source", "intervals_webhook")
                scope.set_tag("intervals_event_type", event.type)
                scope.set_tag("intervals_athlete_id", event.athlete_id)
                sentry_sdk.capture_exception()

    return {"status": "ok"}

from __future__ import annotations

import logging
import re
from datetime import date, datetime, timedelta, timezone
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .dto import MeasuredThresholdDTO
    from .user import UserDTO

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    ColumnElement,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    case,
    delete,
    func,
    select,
)
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from data.db.common import Base
from data.intervals.dto import ActivityDTO
from tasks.dto import ORMDTO, DateDTO, local_today

from .common import Session
from .decorator import dual, with_session, with_sync_session
from .user import User
from .workout import TrainingLog

logger = logging.getLogger(__name__)

# Sentinel for partial-update semantics in `ActivityDetail.patch`. Mirrors
# the same pattern in data/db/athlete.py:30 (AthleteGoal.update_local_fields):
# omitted kwarg → no-op, explicit None → clear, value → set. Keeps "I didn't
# pass this" distinct from "I want to clear this".
_UNSET: object = object()


class Activity(Base):
    """Completed activity synced from Intervals.icu."""

    __tablename__ = "activities"
    __table_args__ = (CheckConstraint("rpe IS NULL OR (rpe BETWEEN 1 AND 10)", name="ck_activities_rpe_range"),)

    id: Mapped[str] = mapped_column(String, primary_key=True)  # Intervals.icu activity ID (e.g. "i12345")
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    start_date_local: Mapped[str] = mapped_column(String, index=True)  # "YYYY-MM-DD"
    type: Mapped[str | None] = mapped_column(String, nullable=True)  # Ride, Run, Swim, ...
    icu_training_load: Mapped[float | None] = mapped_column(Float, nullable=True)
    # The loads Intervals.icu calculated; it uses one of them as `icu_training_load`.
    # Read the source through `data/utils.py:training_load_source`.
    power_load: Mapped[int | None] = mapped_column(Integer, nullable=True)
    hr_load: Mapped[int | None] = mapped_column(Integer, nullable=True)
    pace_load: Mapped[int | None] = mapped_column(Integer, nullable=True)
    hr_load_type: Mapped[str | None] = mapped_column(String, nullable=True)  # AVG_HR | HR_ZONES | HRSS
    pace_load_type: Mapped[str | None] = mapped_column(String, nullable=True)  # SWIM | RUN
    moving_time: Mapped[int | None] = mapped_column(Integer, nullable=True)  # seconds
    average_hr: Mapped[float | None] = mapped_column(Float, nullable=True)  # avg heart rate
    is_race: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    sub_type: Mapped[str | None] = mapped_column(String, nullable=True)  # NONE|RACE|COMMUTE|WARMUP|COOLDOWN
    rpe: Mapped[int | None] = mapped_column(Integer, nullable=True)  # Borg CR-10 (1-10), see docs/RPE_SPEC.md
    device_name: Mapped[str | None] = mapped_column(String, nullable=True)  # recording device, "Garmin Forerunner 965"
    source: Mapped[str | None] = mapped_column(String, nullable=True)  # GARMIN_CONNECT, OAUTH_CLIENT, STRAVA, ...
    # Intervals.icu's native workout compliance (0-100% match between planned
    # workout_doc and actual recorded data). Distinct from our race-plan
    # compliance (`race_plan_compliance` table) and from per-workout-card
    # adherence (`workout_cards.compliance`).
    compliance: Mapped[float | None] = mapped_column(Float, nullable=True)
    # Intervals.icu native planned-vs-actual pairing. References
    # `scheduled_workouts.id` but stored as plain Integer (no FK) — Intervals
    # rotates / deletes calendar events independently of activities, a hard FK
    # would either cascade-delete activities on plan cleanup or 23503 on sync.
    paired_event_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    fit_file_path: Mapped[str | None] = mapped_column(String, nullable=True)

    LOAD_SOURCE_FIELDS = ("power_load", "hr_load", "pace_load", "hr_load_type", "pace_load_type")

    # --- CRUD ---

    @classmethod
    @dual
    def save_bulk(
        cls,
        user: int | UserDTO,
        activities: list[ActivityDTO],
        *,
        session: Session,
    ) -> list[str]:
        """Upsert completed activities from Intervals.icu. Returns IDs of newly created rows.

        A row that belongs to another user is skipped with a warning (T19 in
        ``docs/MULTI_TENANT_SECURITY_SPEC.md``).
        """
        user_id = user if isinstance(user, int) else user.id
        if not activities:
            return []

        now = datetime.now(timezone.utc)
        values = [
            {
                "id": a.id,
                "user_id": user_id,
                "start_date_local": str(a.start_date_local)[:10],
                "type": a.type,
                "icu_training_load": a.icu_training_load,
                **{name: getattr(a, name) for name in cls.LOAD_SOURCE_FIELDS},
                "moving_time": a.moving_time,
                "average_hr": a.average_hr,
                "is_race": getattr(a, "is_race", False),
                "sub_type": getattr(a, "sub_type", None),
                "source": getattr(a, "source", None),
                "device_name": getattr(a, "device_name", None),
                "rpe": getattr(a, "icu_rpe", None),
                "compliance": getattr(a, "compliance", None),
                "paired_event_id": getattr(a, "paired_event_id", None),
                "last_synced_at": now,
            }
            for a in activities
        ]

        incoming_ids = [v["id"] for v in values]
        owners = {
            row.id: row.user_id for row in session.execute(select(cls.id, cls.user_id).where(cls.id.in_(incoming_ids)))
        }
        foreign_ids = [aid for aid, owner_id in owners.items() if owner_id != user_id]
        if foreign_ids:
            logger.warning("Activity.save_bulk: user_id=%d does not own activities %s, skipped", user_id, foreign_ids)

        stmt = insert(cls).values(values)
        # The five load fields describe one calculation, so they change together.
        # A record without any load is a stub and keeps the stored set.
        has_loads = func.num_nonnulls(stmt.excluded.power_load, stmt.excluded.hr_load, stmt.excluded.pace_load) > 0
        # is_race / sub_type: locally tagged races (via bot tag_race) must survive re-sync.
        # Intervals.icu is not the source of truth for race tagging, so we OR-merge the flag
        # and keep the existing sub_type when it was already set locally.
        stmt = stmt.on_conflict_do_update(
            index_elements=["id"],
            set_={
                "start_date_local": stmt.excluded.start_date_local,
                # Intervals.icu can answer with a stub that has no metrics
                # (Garmin data under the API Terms of 2026-12-31). An empty
                # value never replaces a stored one.
                **{
                    name: func.coalesce(stmt.excluded[name], getattr(cls, name))
                    for name in ("type", "icu_training_load", "moving_time", "average_hr", "source", "device_name")
                },
                **{
                    name: case((has_loads, stmt.excluded[name]), else_=getattr(cls, name))
                    for name in cls.LOAD_SOURCE_FIELDS
                },
                "is_race": cls.is_race | stmt.excluded.is_race,
                "sub_type": func.coalesce(cls.sub_type, stmt.excluded.sub_type),
                "rpe": func.coalesce(cls.rpe, stmt.excluded.rpe),
                # Retain previously-captured compliance if a later re-sync
                # returns None (e.g. user deleted the planned workout — Intervals
                # would then have nothing to compare and emit None). We trust
                # Intervals as source of truth when it has a value; we don't
                # forget the value when it temporarily doesn't.
                "compliance": func.coalesce(stmt.excluded.compliance, cls.compliance),
                # Same pattern: Intervals can drop `paired_event_id` when the
                # planned event is deleted or the matcher fails. Keep the prior
                # link so the «open paired plan» UX doesn't break temporarily.
                "paired_event_id": func.coalesce(stmt.excluded.paired_event_id, cls.paired_event_id),
                "last_synced_at": stmt.excluded.last_synced_at,
            },
            where=cls.user_id == stmt.excluded.user_id,
        )
        session.execute(stmt)
        session.commit()
        return [aid for aid in incoming_ids if aid not in owners]

    @classmethod
    @with_sync_session
    def delete_for_user(cls, user_id: int, activity_id: str, *, session: Session) -> date | None:
        """Delete an activity with its derived rows. Returns its date, None if nothing was deleted.

        Weather and achievements go by FK cascade. An activity with a ``Race``
        is kept: the race row holds data the athlete typed in.

        The training log matches each plan to one activity. If the deleted one
        held the plan, its unplanned same-sport siblings are dropped as well, so
        ``actor_fill_training_log`` can match the plan to the remaining copy.

        The user row is locked first, as in ``erase_user_data``: the two then run
        one after the other and cannot deadlock.
        """
        session.execute(select(User.id).where(User.id == user_id).with_for_update(read=True, key_share=True))
        row = session.execute(
            select(cls).where(cls.user_id == user_id, cls.id == activity_id).with_for_update()
        ).scalar_one_or_none()
        if row is None:
            return None
        if session.execute(select(Race.id).where(Race.activity_id == activity_id)).first():
            logger.warning("Activity %s of user %d has a race, not deleted", activity_id, user_id)
            return None

        dt, sport = row.start_date_local, row.type
        # By activity, not by date: the log keeps the old date when the activity is moved.
        own = list(
            session.scalars(
                select(TrainingLog).where(TrainingLog.user_id == user_id, TrainingLog.actual_activity_id == activity_id)
            )
        )
        siblings = []
        if any(log.source != "none" for log in own):
            siblings = [
                log
                for log in TrainingLog.get_for_date(user_id, dt, session=session)
                if log not in own and log.actual_activity_id and log.actual_sport == sport and log.source == "none"
            ]
        for log in own + siblings:
            session.delete(log)
        for model in (ActivityDetail, ActivityHrv):
            session.execute(delete(model).where(model.activity_id == activity_id))
        session.delete(row)
        session.commit()
        return date.fromisoformat(dt)

    @classmethod
    @with_sync_session
    def get_windowed(
        cls,
        user_id: int,
        *,
        filters: tuple[ColumnElement, ...] = (),
        as_of: DateDTO | None = None,
        days: int = 90,
        session: Session,
    ) -> list[Activity]:
        """Return activities within a date window with extra SA filters.

        Default 90d window covers Banister ESS (τ=7, hears only the last ~14d) with
        a wide safety margin. Callers needing reliable CTL/ATL EMAs (τ=42 / τ=7)
        should pass `days=200` — see `data/metrics.py:calculate_sport_ctl`.
        """
        ref = as_of or local_today()

        cutoff = (ref - timedelta(days=days)).isoformat()
        newest = ref.isoformat()

        result = session.execute(
            select(cls)
            .where(
                cls.user_id == user_id,
                cls.start_date_local >= cutoff,
                cls.start_date_local <= newest,
                *filters,
            )
            .order_by(cls.start_date_local.asc())
        )
        return list(result.scalars().all())

    @classmethod
    @dual
    def get_for_date(
        cls,
        user_id: int,
        dt: date | DateDTO | str,
        *,
        session: Session,
    ) -> list[Activity]:
        """Get all activities for a specific date."""
        _dt = dt if isinstance(dt, str) else dt.isoformat()
        result = session.execute(
            select(cls)
            .where(
                cls.user_id == user_id,
                cls.start_date_local == _dt,
            )
            .order_by(cls.id)
        )
        return list(result.scalars().all())

    @classmethod
    @with_session
    async def get_range(
        cls,
        user_id: int,
        start: date,
        end: date,
        *,
        session: AsyncSession,
    ) -> tuple[list[Activity], datetime | None]:
        """Return activities in date range and MAX(last_synced_at)."""
        start_str, end_str = str(start), str(end)
        result = await session.execute(
            select(cls)
            .where(cls.user_id == user_id, cls.start_date_local >= start_str, cls.start_date_local <= end_str)
            .order_by(cls.start_date_local, cls.id)
        )
        activities = list(result.scalars().all())

        sync_result = await session.execute(select(func.max(cls.last_synced_at)).where(cls.user_id == user_id))
        last_synced_at = sync_result.scalar_one_or_none()

        return activities, last_synced_at

    @classmethod
    @dual
    def get_earliest_date(cls, user_id: int, activity_ids: list[str], *, session: Session) -> str | None:
        """Earliest stored date of the given activities, None if none of them is stored."""
        return session.execute(
            select(func.min(cls.start_date_local)).where(cls.user_id == user_id, cls.id.in_(activity_ids))
        ).scalar_one()

    @classmethod
    @with_session
    async def get_load_key(
        cls,
        user_id: int,
        activity_id: str,
        *,
        session: AsyncSession,
    ) -> tuple[str, str | None, float | None] | None:
        """Stored ``(date, type, load)``: the fields the per-sport load depends on."""
        row = (
            await session.execute(
                select(cls.start_date_local, cls.type, cls.icu_training_load).where(
                    cls.user_id == user_id, cls.id == activity_id
                )
            )
        ).one_or_none()
        return tuple(row) if row else None

    @classmethod
    @with_session
    async def exists_for_user(
        cls,
        user_id: int,
        activity_id: str,
        *,
        session: AsyncSession,
    ) -> bool:
        """Tenant-safe existence check: True iff (user_id, activity_id) row exists.

        Used by ``_dispatch_achievements`` (and other webhook paths) to gate
        downstream writes against tampered/foreign ``activity.id`` payloads.
        Without this guard, an attacker with a leaked webhook secret could
        write achievement rows referencing another user's activity_id and
        surface them under their own ``user_id`` in tenant-scoped reads.
        See ``docs/MULTI_TENANT_SECURITY_SPEC.md`` T19.
        """
        result = await session.execute(select(cls.id).where(cls.user_id == user_id, cls.id == activity_id).limit(1))
        return result.scalar_one_or_none() is not None


class ActivityAchievement(Base):
    """Per-activity achievement from ``ACTIVITY_ACHIEVEMENTS`` webhook.

    Stores power PRs (5s/10s/30s/1m/5m/...), FTP changes, and any future
    Intervals.icu milestone types. Source of truth for the social-share UI.
    """

    __tablename__ = "activity_achievements"
    __table_args__ = (
        UniqueConstraint(
            "user_id",
            "activity_id",
            "achievement_id",
            name="uq_activity_achievements_user_activity_achievement",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    activity_id: Mapped[str] = mapped_column(String, ForeignKey("activities.id", ondelete="CASCADE"), nullable=False)
    achievement_id: Mapped[str] = mapped_column(String, nullable=False)
    type: Mapped[str] = mapped_column(String, nullable=False)
    value: Mapped[float | None] = mapped_column(Float, nullable=True)
    secs: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ftp_at_time: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ctl_at_time: Mapped[float | None] = mapped_column(Float, nullable=True)
    point_data: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    extra: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))

    _FTP_CHANGE_TYPE = "FTP_CHANGE"
    _FTP_CHANGE_ID = "ftp_change"

    @classmethod
    @with_session
    async def save_bulk(
        cls,
        user_id: int,
        activity_id: str,
        activity: dict,
        *,
        session: AsyncSession,
    ) -> int:
        """Idempotent upsert from a raw ``ACTIVITY_ACHIEVEMENTS`` webhook payload.

        Reads three sources in the activity dict:
          - ``icu_achievements[]`` — power/time PRs (BEST_POWER, ...)
          - ``icu_rolling_ftp_delta != 0`` — synthesised FTP_CHANGE row
          - ``icu_rolling_ftp`` / ``icu_ctl`` — snapshot for context

        ``ON CONFLICT DO NOTHING`` on the unique key keeps re-delivered webhooks
        from duplicating rows. Returns count of NEW rows inserted (for logging).
        """
        ftp = activity.get("icu_rolling_ftp")
        ctl = activity.get("icu_ctl")

        rows: list[dict] = []

        for ach in activity.get("icu_achievements") or []:
            if not isinstance(ach, dict):
                continue
            ach_id = ach.get("id")
            ach_type = ach.get("type")
            if not ach_id or not ach_type:
                # Drop achievements we cannot key on — without (id, type) we
                # cannot dedupe, and without dedupe we'd accumulate duplicates
                # on every webhook redelivery.
                continue
            rows.append(
                {
                    "user_id": user_id,
                    "activity_id": activity_id,
                    "achievement_id": str(ach_id),
                    "type": str(ach_type),
                    "value": _coerce_float(ach.get("watts")),
                    "secs": _coerce_int(ach.get("secs")),
                    "ftp_at_time": _coerce_int(ftp),
                    "ctl_at_time": _coerce_float(ctl),
                    "point_data": ach.get("point"),
                    "extra": ach,
                }
            )

        # FTP_CHANGE — synthetic achievement when rolling FTP changed. Surfaces
        # FTP PRs in the same query as power PRs for unified social-share lists.
        ftp_delta = activity.get("icu_rolling_ftp_delta")
        if ftp_delta is not None and ftp_delta != 0 and ftp is not None:
            rows.append(
                {
                    "user_id": user_id,
                    "activity_id": activity_id,
                    "achievement_id": cls._FTP_CHANGE_ID,
                    "type": cls._FTP_CHANGE_TYPE,
                    "value": _coerce_float(ftp),
                    "secs": None,
                    "ftp_at_time": _coerce_int(ftp),
                    "ctl_at_time": _coerce_float(ctl),
                    "point_data": None,
                    "extra": {"delta": ftp_delta},
                }
            )

        if not rows:
            return 0

        stmt = (
            insert(cls)
            .values(rows)
            .on_conflict_do_nothing(
                index_elements=["user_id", "activity_id", "achievement_id"],
            )
        )
        result = await session.execute(stmt)
        await session.commit()
        # rowcount on ON CONFLICT DO NOTHING reflects only inserted rows
        return result.rowcount or 0

    @classmethod
    @with_session
    async def get_for_activity(
        cls,
        user_id: int,
        activity_id: str,
        *,
        session: AsyncSession,
    ) -> list[ActivityAchievement]:
        """Tenant-safe fetch by (user_id, activity_id).

        Kept as a test-verification seam — `save_bulk` round-trip tests read
        rows back through this to assert what was inserted. Removing it would
        force tests to use raw SQL, no production caller today but the cost
        of the read API is one method.

        Secondary order on ``id`` — ``save_bulk`` writes all rows in one
        ``INSERT`` so they share the same ``created_at`` (server `now()`),
        making a single-key sort nondeterministic across drivers/replicas.
        """
        result = await session.execute(
            select(cls)
            .where(cls.user_id == user_id, cls.activity_id == activity_id)
            .order_by(cls.created_at.asc(), cls.id.asc())
        )
        return list(result.scalars().all())


def _coerce_int(v) -> int | None:
    if v is None:
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _coerce_float(v) -> float | None:
    if v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


class ActivityHrv(Base):
    """Post-activity HRV analysis (DFA alpha 1) — Level 2 pipeline."""

    __tablename__ = "activity_hrv"

    activity_id: Mapped[str] = mapped_column(String, ForeignKey("activities.id"), primary_key=True)
    activity_type: Mapped[str] = mapped_column(String)  # "Ride" | "Run"

    # Quality
    hrv_quality: Mapped[str | None] = mapped_column(String, nullable=True)  # good | moderate | poor
    artifact_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    rr_count: Mapped[int | None] = mapped_column(Integer, nullable=True)

    # DFA alpha 1 summary
    dfa_a1_mean: Mapped[float | None] = mapped_column(Float, nullable=True)
    dfa_a1_warmup: Mapped[float | None] = mapped_column(Float, nullable=True)  # first 15 min

    # Thresholds (if detected)
    hrvt1_hr: Mapped[float | None] = mapped_column(Float, nullable=True)  # HR at a1=0.75
    hrvt1_power: Mapped[float | None] = mapped_column(Float, nullable=True)  # Power at a1=0.75 (bike)
    hrvt1_pace: Mapped[str | None] = mapped_column(String, nullable=True)  # Pace at a1=0.75 (run)
    hrvt2_hr: Mapped[float | None] = mapped_column(Float, nullable=True)  # HR at a1=0.50
    hrvt2_pace: Mapped[str | None] = mapped_column(String, nullable=True)  # Pace at a1=0.50 (run)
    hrvt2_power: Mapped[float | None] = mapped_column(Float, nullable=True)  # Power at a1=0.50 (bike)
    threshold_r_squared: Mapped[float | None] = mapped_column(Float, nullable=True)
    threshold_confidence: Mapped[str | None] = mapped_column(String, nullable=True)  # high | moderate | low
    # Per-threshold confidence — combines R² with local point density (n_points
    # in α1 ∈ ±0.15 of crossing). Aggregate `threshold_confidence` hides cases
    # where HRVT1 is well-resolved but HRVT2 on a sparse top-end tail.
    hrvt1_confidence: Mapped[str | None] = mapped_column(String, nullable=True)  # high | medium | low
    hrvt2_confidence: Mapped[str | None] = mapped_column(String, nullable=True)  # high | medium | low

    # Readiness (Ra)
    ra_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    pa_today: Mapped[float | None] = mapped_column(Float, nullable=True)  # power/pace at fixed a1

    # Durability (Da)
    da_pct: Mapped[float | None] = mapped_column(Float, nullable=True)

    # Status: processed | no_rr_data | low_quality | too_short | no_fit_file | error
    processing_status: Mapped[str] = mapped_column(String, default="processed")

    # Raw timeseries (JSON list) — for webapp charts
    dfa_timeseries: Mapped[list | None] = mapped_column(JSON, nullable=True)

    # --- CRUD ---

    @classmethod
    @with_session
    async def save(cls, row: "ActivityHrv", *, session: AsyncSession) -> None:
        """Upsert an activity HRV analysis row."""
        existing = await session.get(cls, row.activity_id)
        if existing:
            for col in cls.__table__.columns:
                if col.name != "activity_id":
                    setattr(existing, col.name, getattr(row, col.name))
        else:
            session.add(row)
        await session.commit()

    @classmethod
    @dual
    def get_for_date(
        cls,
        user_id: int,
        dt: date | DateDTO | str,
        *,
        session: Session,
    ) -> list[ActivityHrv]:
        """Get all activity_hrv rows for activities on a specific date (via JOIN)."""
        _dt = dt if isinstance(dt, str) else dt.isoformat()

        result = session.execute(
            select(cls)
            .join(Activity, Activity.id == cls.activity_id)
            .where(
                Activity.user_id == user_id,
                Activity.start_date_local == _dt,
            )
            .order_by(cls.activity_id)
        )
        return list(result.scalars().all())

    @classmethod
    @dual
    def get_latest_measured(cls, user_id: int, *, session: Session) -> list["MeasuredThresholdDTO"]:
        """Latest *measured* ramp-test thresholds per sport (Run, Ride).

        One row per sport — the most recent ``processed`` activity of
        good/moderate HRV quality that produced a detected HRVT2. Mirrors the
        drift-detector filter in ``User.detect_threshold_drift`` so the Settings
        card and the drift alert agree on which test is "current". Powers the
        "measured vs auto-synced" threshold card.
        """
        from .dto import MeasuredThresholdDTO

        out: list[MeasuredThresholdDTO] = []
        for sport in ("Ride", "Run"):
            # Lead with ActivityHrv columns so the FROM anchors to activity_hrv,
            # then JOIN activities — same column ordering as detect_threshold_drift.
            row = session.execute(
                select(
                    cls.hrvt2_hr,
                    cls.hrvt2_power,
                    cls.hrvt2_confidence,
                    Activity.id,
                    Activity.start_date_local,
                )
                .join(Activity, Activity.id == cls.activity_id)
                .where(
                    Activity.user_id == user_id,
                    Activity.type == sport,
                    cls.processing_status == "processed",
                    cls.hrvt2_hr.isnot(None),
                    cls.hrv_quality.in_(["good", "moderate"]),
                )
                .order_by(Activity.start_date_local.desc())
                .limit(1)
            ).first()
            if not row:
                continue
            out.append(
                MeasuredThresholdDTO(
                    sport=sport,
                    activity_id=row[3],
                    measured_at=str(row[4]),
                    hrvt2_hr=row[0],
                    hrvt2_power=row[1],
                    hrvt2_confidence=row[2],
                )
            )
        return out


def run_efficiency_factor(gap: float | None, pace: float | None, avg_hr: float | None) -> float | None:
    """EF of a run: speed (m/min) / average HR, usually about 1.0-1.5.

    Speed is GAP (grade-adjusted, m/s) to normalize terrain, otherwise pace (m/s).
    """
    speed = gap if gap and gap > 0 else pace
    if not speed or speed <= 0 or not avg_hr or avg_hr <= 0:
        return None
    return round(speed * 60 / avg_hr, 6)


class ActivityDetail(Base):
    """Extended activity statistics from Intervals.icu API."""

    __tablename__ = "activity_details"

    activity_id: Mapped[str] = mapped_column(String, ForeignKey("activities.id"), primary_key=True)
    max_hr: Mapped[int | None] = mapped_column(Integer, nullable=True)
    avg_power: Mapped[int | None] = mapped_column(Integer, nullable=True)
    normalized_power: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_speed: Mapped[float | None] = mapped_column(Float, nullable=True)
    avg_speed: Mapped[float | None] = mapped_column(Float, nullable=True)
    pace: Mapped[float | None] = mapped_column(Float, nullable=True)
    gap: Mapped[float | None] = mapped_column(Float, nullable=True)
    distance: Mapped[float | None] = mapped_column(Float, nullable=True)
    elevation_gain: Mapped[float | None] = mapped_column(Float, nullable=True)
    avg_cadence: Mapped[float | None] = mapped_column(Float, nullable=True)
    avg_stride: Mapped[float | None] = mapped_column(Float, nullable=True)
    calories: Mapped[int | None] = mapped_column(Integer, nullable=True)
    intensity_factor: Mapped[float | None] = mapped_column(Float, nullable=True)
    variability_index: Mapped[float | None] = mapped_column(Float, nullable=True)
    efficiency_factor: Mapped[float | None] = mapped_column(Float, nullable=True)
    power_hr: Mapped[float | None] = mapped_column(Float, nullable=True)
    decoupling: Mapped[float | None] = mapped_column(Float, nullable=True)
    trimp: Mapped[float | None] = mapped_column(Float, nullable=True)
    hr_zones: Mapped[list | None] = mapped_column(JSON, nullable=True)
    power_zones: Mapped[list | None] = mapped_column(JSON, nullable=True)
    pace_zones: Mapped[list | None] = mapped_column(JSON, nullable=True)
    hr_zone_times: Mapped[list | None] = mapped_column(JSON, nullable=True)  # seconds per HR zone
    power_zone_times: Mapped[list | None] = mapped_column(JSON, nullable=True)  # seconds per power zone
    pace_zone_times: Mapped[list | None] = mapped_column(JSON, nullable=True)  # seconds per pace zone
    intervals: Mapped[list | None] = mapped_column(JSON, nullable=True)
    pool_length: Mapped[float | None] = mapped_column(Float, nullable=True)  # meters (25 or 50)

    # WEBHOOK_DATA_CAPTURE Phase 1 — populated from ACTIVITY_ACHIEVEMENTS webhook,
    # not from the activities API endpoint. Filled by `ActivityDetail.patch` from
    # `_dispatch_achievements`.
    carbs_used: Mapped[int | None] = mapped_column(Integer, nullable=True)
    rolling_ftp: Mapped[int | None] = mapped_column(Integer, nullable=True)  # current FTP at activity time
    rolling_ftp_delta: Mapped[int | None] = mapped_column(Integer, nullable=True)
    rolling_w_prime: Mapped[float | None] = mapped_column(Float, nullable=True)  # anaerobic capacity (J)
    rolling_p_max: Mapped[float | None] = mapped_column(Float, nullable=True)  # peak power (W)
    ctl_snapshot: Mapped[float | None] = mapped_column(Float, nullable=True)  # CTL at activity time
    atl_snapshot: Mapped[float | None] = mapped_column(Float, nullable=True)  # ATL at activity time

    # WEBHOOK_DATA_CAPTURE Phase 2 — populated from ACTIVITY_UPLOADED webhook.
    # Sourced from the webhook payload, not the details API.
    warmup_time_sec: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cooldown_time_sec: Mapped[int | None] = mapped_column(Integer, nullable=True)
    polarization_index: Mapped[float | None] = mapped_column(Float, nullable=True)

    # Mapping: Intervals.icu JSON key → (ActivityDetail column, coerce fn).
    # Coercion guards against occasional string values from the API (e.g. pace
    # returned as "5:30") that would otherwise blow up at compare- or commit-time.
    _DETAIL_FIELD_MAP = {
        "max_heartrate": ("max_hr", _coerce_int),
        "icu_average_watts": ("avg_power", _coerce_int),
        "icu_weighted_avg_watts": ("normalized_power", _coerce_int),
        "max_speed": ("max_speed", _coerce_float),
        "average_speed": ("avg_speed", _coerce_float),
        "pace": ("pace", _coerce_float),
        "gap": ("gap", _coerce_float),
        "distance": ("distance", _coerce_float),
        "total_elevation_gain": ("elevation_gain", _coerce_float),
        "average_cadence": ("avg_cadence", _coerce_float),
        "average_stride": ("avg_stride", _coerce_float),
        "calories": ("calories", _coerce_int),
        "icu_intensity": ("intensity_factor", _coerce_float),
        "icu_variability_index": ("variability_index", _coerce_float),
        "icu_power_hr": ("power_hr", _coerce_float),
        "decoupling": ("decoupling", _coerce_float),
        "trimp": ("trimp", _coerce_float),
        "icu_hr_zones": ("hr_zones", None),
        "icu_power_zones": ("power_zones", None),
        "pace_zones": ("pace_zones", None),
        "icu_hr_zone_times": ("hr_zone_times", None),
        "pace_zone_times": ("pace_zone_times", None),
        "pool_length": ("pool_length", _coerce_float),
    }

    # --- CRUD ---

    @classmethod
    @with_sync_session
    def save(
        cls,
        activity_id: str,
        detail_json: dict,
        intervals_json: list[dict] | None = None,
        *,
        activity_type: str | None,
        session: Session,
    ) -> ORMDTO:
        """Upsert activity details from Intervals.icu API response.

        `activity_type` is the canonical `Activity.type`: the unit of EF depends on it.
        """
        row = session.get(cls, activity_id)
        is_new = row is None
        if is_new:
            row = cls(activity_id=activity_id)
            session.add(row)

        for api_key, (col_name, coerce) in cls._DETAIL_FIELD_MAP.items():
            if api_key in detail_json:
                value = detail_json[api_key]
                setattr(row, col_name, coerce(value) if coerce else value)

        # icu_zone_times is ZoneTime[] ({id, secs}) — extract seconds array. Only "Z<n>" items are
        # zones: "SS" is the sweet spot, and its time is already counted in the zones (#556).
        raw_zt = detail_json.get("icu_zone_times")
        if raw_zt and isinstance(raw_zt, list):
            row.power_zone_times = [
                z.get("secs", 0) for z in raw_zt if isinstance(z, dict) and re.fullmatch(r"Z\d+", str(z.get("id")))
            ]

        if intervals_json is not None:
            row.intervals = intervals_json

        # One unit of EF per sport, so that a trend never mixes units (#534).
        # Ride: W/bpm from Intervals.icu; without power there is no EF.
        # Run: always our m/min per beat. Intervals.icu gives W/bpm for runs with power.
        # As for the other columns, a field that is absent from the response keeps the stored value.
        if activity_type == "Ride":
            if "icu_efficiency_factor" in detail_json:
                row.efficiency_factor = _coerce_float(detail_json["icu_efficiency_factor"])
        elif activity_type == "Run":
            # average_heartrate isn't in _DETAIL_FIELD_MAP (it lives on Activity, not
            # ActivityDetail), so it bypasses the map's coercion — coerce defensively here.
            avg_hr = _coerce_float(detail_json.get("average_heartrate") or detail_json.get("average_hr"))
            if avg_hr:
                row.efficiency_factor = run_efficiency_factor(row.gap, row.pace, avg_hr)
        else:
            row.efficiency_factor = None

        is_changed = is_new or session.is_modified(row)
        session.commit()
        return ORMDTO(is_new=is_new, is_changed=is_changed, row=row)

    @classmethod
    @with_session
    async def get(cls, activity_id: str, *, session: AsyncSession) -> ActivityDetail | None:
        """Fetch activity details by activity ID."""
        return await session.get(cls, activity_id)

    @classmethod
    @with_session
    async def get_bulk(cls, activity_ids: list[str], *, session: AsyncSession) -> dict[str, ActivityDetail]:
        """Fetch multiple activity details by IDs. Returns {activity_id: row}."""
        if not activity_ids:
            return {}
        result = await session.execute(select(cls).where(cls.activity_id.in_(activity_ids)))
        return {r.activity_id: r for r in result.scalars().all()}

    @classmethod
    @dual
    def patch(
        cls,
        activity_id: str,
        *,
        session: Session,
        carbs_used: int | None = _UNSET,  # type: ignore[assignment]
        rolling_ftp: int | None = _UNSET,  # type: ignore[assignment]
        rolling_ftp_delta: int | None = _UNSET,  # type: ignore[assignment]
        rolling_w_prime: float | None = _UNSET,  # type: ignore[assignment]
        rolling_p_max: float | None = _UNSET,  # type: ignore[assignment]
        ctl_snapshot: float | None = _UNSET,  # type: ignore[assignment]
        atl_snapshot: float | None = _UNSET,  # type: ignore[assignment]
        trimp: float | None = _UNSET,  # type: ignore[assignment]
        warmup_time_sec: int | None = _UNSET,  # type: ignore[assignment]
        cooldown_time_sec: int | None = _UNSET,  # type: ignore[assignment]
        polarization_index: float | None = _UNSET,  # type: ignore[assignment]
    ) -> ActivityDetail | None:
        """Partial update for fields populated outside the activities API response.

        ACTIVITY_ACHIEVEMENTS webhook arrives ~60s after ACTIVITY_UPLOADED with
        `icu_rolling_*`, `icu_ctl/atl`, `carbs_used` — these aren't in the
        details endpoint. Use this to layer them onto an existing detail row
        without disturbing the EF/zone fields written by `save()`.

        Sentinel `_UNSET` semantics: omitted → no-op, explicit None → clear.
        Creates the row if missing (achievements webhook can race ahead of the
        details fetch on first sync). ``@dual`` keeps the method callable from
        both sync actors and async dispatchers without blocking the event loop.
        Concurrency: implemented as ``INSERT ... ON CONFLICT DO UPDATE`` so a
        webhook redelivery racing the details fetch can't raise ``IntegrityError``.
        """
        candidates: dict[str, object] = {
            "carbs_used": carbs_used,
            "rolling_ftp": rolling_ftp,
            "rolling_ftp_delta": rolling_ftp_delta,
            "rolling_w_prime": rolling_w_prime,
            "rolling_p_max": rolling_p_max,
            "ctl_snapshot": ctl_snapshot,
            "atl_snapshot": atl_snapshot,
            "trimp": trimp,
            "warmup_time_sec": warmup_time_sec,
            "cooldown_time_sec": cooldown_time_sec,
            "polarization_index": polarization_index,
        }
        fields = {col: val for col, val in candidates.items() if val is not _UNSET}
        if not fields:
            return session.get(cls, activity_id)

        stmt = insert(cls).values(activity_id=activity_id, **fields)
        stmt = stmt.on_conflict_do_update(
            index_elements=["activity_id"],
            set_={col: getattr(stmt.excluded, col) for col in fields},
        ).returning(cls)
        row = session.execute(stmt).scalar_one()
        session.commit()
        return row


class ActivityWeather(Base):
    """Outdoor weather block for activities — optional left-join.

    Indoor / virtual rides have no weather, so we keep this off the main
    `activity_details` to avoid 12 nullable columns. Populated from
    ACTIVITY_UPLOADED webhook when `has_weather=True`.
    """

    __tablename__ = "activity_weather"

    activity_id: Mapped[str] = mapped_column(String, ForeignKey("activities.id", ondelete="CASCADE"), primary_key=True)
    avg_temp_c: Mapped[float | None] = mapped_column(Float, nullable=True)
    min_temp_c: Mapped[float | None] = mapped_column(Float, nullable=True)
    max_temp_c: Mapped[float | None] = mapped_column(Float, nullable=True)
    avg_feels_like_c: Mapped[float | None] = mapped_column(Float, nullable=True)
    avg_wind_speed_mps: Mapped[float | None] = mapped_column(Float, nullable=True)
    avg_wind_gust_mps: Mapped[float | None] = mapped_column(Float, nullable=True)
    prevailing_wind_deg: Mapped[int | None] = mapped_column(Integer, nullable=True)
    headwind_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    tailwind_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    avg_clouds: Mapped[float | None] = mapped_column(Float, nullable=True)
    max_rain_mm: Mapped[float | None] = mapped_column(Float, nullable=True)
    max_snow_mm: Mapped[float | None] = mapped_column(Float, nullable=True)
    captured_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )

    @classmethod
    @dual
    def upsert_from_dto(cls, dto: ActivityDTO, *, session: Session) -> ActivityWeather:
        """Upsert weather row from an ActivityDTO with `has_weather=True`.

        Caller must check `dto.has_weather` first — this method does NOT short-
        circuit on indoor activities; it would just write a row of NULLs.
        ``@dual`` lets async webhook dispatchers and sync actors both call it
        without blocking the FastAPI event loop on a psycopg2 round-trip.
        """
        stmt = insert(cls).values(
            activity_id=dto.id,
            avg_temp_c=dto.average_weather_temp,
            min_temp_c=dto.min_weather_temp,
            max_temp_c=dto.max_weather_temp,
            avg_feels_like_c=dto.average_feels_like,
            avg_wind_speed_mps=dto.average_wind_speed,
            avg_wind_gust_mps=dto.average_wind_gust,
            prevailing_wind_deg=dto.prevailing_wind_deg,
            headwind_pct=dto.headwind_percent,
            tailwind_pct=dto.tailwind_percent,
            avg_clouds=dto.average_clouds,
            max_rain_mm=dto.max_rain,
            max_snow_mm=dto.max_snow,
            captured_at=datetime.now(timezone.utc),
        )
        excl = stmt.excluded
        stmt = stmt.on_conflict_do_update(
            index_elements=["activity_id"],
            set_={
                "avg_temp_c": excl.avg_temp_c,
                "min_temp_c": excl.min_temp_c,
                "max_temp_c": excl.max_temp_c,
                "avg_feels_like_c": excl.avg_feels_like_c,
                "avg_wind_speed_mps": excl.avg_wind_speed_mps,
                "avg_wind_gust_mps": excl.avg_wind_gust_mps,
                "prevailing_wind_deg": excl.prevailing_wind_deg,
                "headwind_pct": excl.headwind_pct,
                "tailwind_pct": excl.tailwind_pct,
                "avg_clouds": excl.avg_clouds,
                "max_rain_mm": excl.max_rain_mm,
                "max_snow_mm": excl.max_snow_mm,
                "captured_at": excl.captured_at,
            },
        ).returning(cls)
        row = session.execute(stmt).scalar_one()
        session.commit()
        return row


class Race(Base):
    """Extended race data — enriches Activity with race-specific context."""

    __tablename__ = "races"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id"), nullable=False)
    activity_id: Mapped[str] = mapped_column(String, ForeignKey("activities.id"), nullable=False, unique=True)

    name: Mapped[str] = mapped_column(String, nullable=False)
    race_type: Mapped[str] = mapped_column(String, default="C")  # A / B / C
    goal_id: Mapped[int | None] = mapped_column(Integer, nullable=True)

    distance_m: Mapped[float | None] = mapped_column(Float, nullable=True)
    finish_time_sec: Mapped[int | None] = mapped_column(Integer, nullable=True)
    goal_time_sec: Mapped[int | None] = mapped_column(Integer, nullable=True)
    placement: Mapped[int | None] = mapped_column(Integer, nullable=True)
    placement_total: Mapped[int | None] = mapped_column(Integer, nullable=True)
    placement_ag: Mapped[str | None] = mapped_column(String, nullable=True)

    surface: Mapped[str | None] = mapped_column(String, nullable=True)
    weather: Mapped[str | None] = mapped_column(String, nullable=True)
    elevation_gain_m: Mapped[float | None] = mapped_column(Float, nullable=True)

    race_day_ctl: Mapped[float | None] = mapped_column(Float, nullable=True)
    race_day_atl: Mapped[float | None] = mapped_column(Float, nullable=True)
    race_day_tsb: Mapped[float | None] = mapped_column(Float, nullable=True)
    race_day_hrv_status: Mapped[str | None] = mapped_column(String, nullable=True)
    race_day_recovery_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    race_day_weight: Mapped[float | None] = mapped_column(Float, nullable=True)

    avg_pace_sec_km: Mapped[float | None] = mapped_column(Float, nullable=True)
    normalized_pace_sec_km: Mapped[float | None] = mapped_column(Float, nullable=True)
    splits: Mapped[dict | None] = mapped_column(JSON, nullable=True)

    rpe: Mapped[int | None] = mapped_column(Integer, nullable=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Manual entry post-race — input for fueling_compliance_pct (PR3 / spec §14).
    # NULL when athlete didn't log it; compliance metric stays NULL too.
    carbs_consumed_g: Mapped[int | None] = mapped_column(Integer, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )

    def fill_distance(self, distance: float | None, moving_time: int | None) -> bool:
        """Set the distance and the average pace if the record has no distance. True if it changed.

        A distance that is already there can be from the athlete, so it stays (#579).
        """
        if self.distance_m is not None or not distance or distance <= 0:
            return False
        self.distance_m = distance
        if moving_time:
            self.avg_pace_sec_km = round(moving_time / (distance / 1000), 1)
        return True

    @classmethod
    @dual
    def get_by_activity(cls, user_id: int, activity_id: str, *, session: Session) -> Race | None:
        result = session.execute(select(cls).where(cls.user_id == user_id, cls.activity_id == activity_id))
        return result.scalar_one_or_none()

    @classmethod
    @dual
    def get_range(cls, user_id: int, start: str, end: str, *, session: Session) -> list[Race]:
        result = session.execute(
            select(cls)
            .join(Activity, Activity.id == cls.activity_id)
            .where(cls.user_id == user_id, Activity.start_date_local >= start, Activity.start_date_local <= end)
            .order_by(Activity.start_date_local.desc())
        )
        return list(result.scalars().all())

    # Sport-filter map for ``get_recent_for_user``. AthleteGoal.sport_type
    # vocabulary (`run`/`ride`/`swim`) → Activity.type (`Run`/`Ride`/`Swim`).
    # Triathlon-family goals (`triathlon`/`duathlon`/`aquathlon`) and `fitness`
    # are NOT in this map — those skip Activity-type filtering because tri races
    # are logged as multi-sport activities or per-leg rows that don't cleanly
    # reduce to one Activity.type.
    _SPORT_TO_ACTIVITY_TYPE: dict[str, str] = {"run": "Run", "ride": "Ride", "swim": "Swim"}

    @classmethod
    @dual
    def get_recent_for_user(
        cls,
        user_id: int,
        *,
        sport_type: str | None = None,
        since: date | None = None,
        limit: int = 5,
        session: Session,
    ) -> list[tuple[Race, str, str | None]]:
        """Recent races for race-plan context-build.

        Returns ``[(race, activity_start_date_local, activity_type), ...]`` —
        we co-fetch Activity.start_date_local + type in one query because the
        prompt summarizer needs both alongside Race fields, and a separate
        per-row lookup would N+1 in async context.

        ``sport_type`` matches AthleteGoal.sport_type vocabulary. For
        triathlon-family / fitness goals we skip Activity-type filtering (see
        ``_SPORT_TO_ACTIVITY_TYPE`` rationale). ``since`` filters by
        Activity.start_date_local; the recency-vs-cold-start trade-off is the
        caller's responsibility — drop ``since`` and re-query if empty.
        """
        sport = (sport_type or "").lower()
        # Belt-and-braces: Activity.user_id MUST also match. A stale Race row
        # whose activity_id points at a foreign tenant's Activity (e.g. Race
        # row pre-dated tenant migration, or Intervals.icu activity_id reused
        # cross-account) would otherwise leak Activity metadata via the JOIN.
        # See security review secM1 (2026-05-09).
        stmt = (
            select(cls, Activity.start_date_local, Activity.type)
            .join(Activity, Activity.id == cls.activity_id)
            .where(cls.user_id == user_id, Activity.user_id == user_id)
        )
        if sport in cls._SPORT_TO_ACTIVITY_TYPE:
            stmt = stmt.where(Activity.type == cls._SPORT_TO_ACTIVITY_TYPE[sport])
        if since is not None:
            stmt = stmt.where(Activity.start_date_local >= since.isoformat())
        stmt = stmt.order_by(Activity.start_date_local.desc()).limit(limit)
        return [(race, dt, atype) for race, dt, atype in session.execute(stmt).all()]

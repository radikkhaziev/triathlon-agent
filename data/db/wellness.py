from __future__ import annotations

import datetime as _dt
import logging
from datetime import datetime, timezone
from typing import Literal

from sqlalchemy import JSON, DateTime, Float, ForeignKey, Index, Integer, String, Text, UniqueConstraint, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, mapped_column

from data.intervals.dto import WellnessDTO
from tasks.dto import ORMDTO, DateDTO

from .common import Base, Session
from .decorator import dual, with_sync_session
from .user import User

logger = logging.getLogger(__name__)


_CANONICAL_TO_TYPE = {"swim": "Swim", "ride": "Ride", "run": "Run"}


# Backward-compatible re-export (moved to data.db.dto)
from data.db.dto import WellnessPostDTO  # noqa: F401, E402


class Wellness(Base):
    __tablename__ = "wellness"

    __table_args__ = (UniqueConstraint("user_id", "date", name="uq_wellness_user_date"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    date: Mapped[str] = mapped_column(String, nullable=False)  # "YYYY-MM-DD"

    # --- Intervals.icu fields ---
    ctl: Mapped[float | None] = mapped_column(Float, nullable=True)
    atl: Mapped[float | None] = mapped_column(Float, nullable=True)
    ramp_rate: Mapped[float | None] = mapped_column(Float, nullable=True)
    ctl_load: Mapped[float | None] = mapped_column(Float, nullable=True)
    atl_load: Mapped[float | None] = mapped_column(Float, nullable=True)
    sport_info: Mapped[list[dict] | None] = mapped_column(JSON, nullable=True)
    weight: Mapped[float | None] = mapped_column(Float, nullable=True)
    resting_hr: Mapped[int | None] = mapped_column(Integer, nullable=True)
    hrv: Mapped[float | None] = mapped_column(Float, nullable=True)
    sleep_secs: Mapped[int | None] = mapped_column(Integer, nullable=True)
    sleep_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    sleep_quality: Mapped[int | None] = mapped_column(Integer, nullable=True)
    body_fat: Mapped[float | None] = mapped_column(Float, nullable=True)
    vo2max: Mapped[float | None] = mapped_column(Float, nullable=True)
    steps: Mapped[int | None] = mapped_column(Integer, nullable=True)
    updated: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # --- ESS and Banister ---
    ess_today: Mapped[float | None] = mapped_column(Float, nullable=True)
    banister_recovery: Mapped[float | None] = mapped_column(Float, nullable=True)

    # --- Combined recovery (computed) ---
    recovery_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    recovery_category: Mapped[str | None] = mapped_column(String, nullable=True)
    recovery_recommendation: Mapped[str | None] = mapped_column(String, nullable=True)

    # --- Readiness (computed) ---
    readiness_score: Mapped[int | None] = mapped_column(Integer, nullable=True)
    readiness_level: Mapped[str | None] = mapped_column(String, nullable=True)

    # --- AI output ---
    ai_recommendation: Mapped[str | None] = mapped_column(Text, nullable=True)

    @classmethod
    def _merge_sport_info(
        cls,
        existing: list[dict] | None,
        incoming: list[dict],
    ) -> list[dict]:
        """Merge incoming sport_info entries into existing by 'type' key.

        Updates fields from incoming entries but preserves fields (e.g. 'ctl')
        that exist in the DB but are absent in the incoming data.
        """
        merged = {(e.get("type") or "").lower(): dict(e) for e in (existing or [])}
        for entry in incoming:
            key = (entry.get("type") or "").lower()
            if key in merged:
                merged[key].update(entry)
            else:
                merged[key] = dict(entry)
        return list(merged.values())

    # --- CRUD ---

    @classmethod
    @with_sync_session
    def get_hrv_history(
        cls,
        user_id: int,
        *,
        dt: DateDTO,
        days: int = 60,
        session: Session,
    ) -> list[float]:
        """Return last N HRV values (oldest first), skipping nulls and zeroes."""
        values = (
            session.execute(
                select(cls.hrv)
                .where(
                    cls.user_id == user_id,
                    cls.hrv.isnot(None),
                    cls.hrv > 0,
                    cls.date <= dt.isoformat(),
                )
                .order_by(cls.date.desc())
                .limit(days)
            )
            .scalars()
            .all()
        )
        return [float(v) for v in reversed(values)]

    @classmethod
    @with_sync_session
    def get_rhr_history(
        cls,
        user_id: int,
        *,
        dt: DateDTO,
        days: int = 60,
        session: Session,
    ) -> list[float]:
        """Return last N resting_hr values (oldest first), skipping nulls and zeroes."""
        values = (
            session.execute(
                select(cls.resting_hr)
                .where(
                    cls.user_id == user_id,
                    cls.resting_hr.isnot(None),
                    cls.resting_hr > 0,
                    cls.date <= dt.isoformat(),
                )
                .order_by(cls.date.desc())
                .limit(days)
            )
            .scalars()
            .all()
        )
        return [float(v) for v in reversed(values)]

    @classmethod
    @dual
    def get(
        cls,
        user_id: int,
        dt: _dt.date | DateDTO | str,
        *,
        session: Session,
    ) -> Wellness | None:
        """Fetch a single wellness row by date and user."""
        date_str = dt if isinstance(dt, str) else dt.isoformat()

        result = session.execute(
            select(cls).where(
                cls.user_id == user_id,
                cls.date == date_str,
            )
        )
        return result.scalar_one_or_none()

    @classmethod
    @dual
    def get_latest_weight(cls, user_id: int, *, session: Session) -> float | None:
        """Most recent non-null body weight (kg) for the user, if any."""
        result = session.execute(
            select(cls.weight)
            .where(
                cls.user_id == user_id,
                cls.weight.isnot(None),
            )
            .order_by(cls.date.desc())
            .limit(1)
        )
        value = result.scalar_one_or_none()
        return float(value) if value is not None else None

    @classmethod
    @dual
    def get_latest_vo2max(cls, user_id: int, *, session: Session) -> float | None:
        """Most recent non-null VO₂max for the user, if any (Garmin-sourced)."""
        result = session.execute(
            select(cls.vo2max)
            .where(
                cls.user_id == user_id,
                cls.vo2max.isnot(None),
            )
            .order_by(cls.date.desc())
            .limit(1)
        )
        value = result.scalar_one_or_none()
        return float(value) if value is not None else None

    @classmethod
    @dual
    def get_sleep_series(
        cls,
        user_id: int,
        end_date: str,
        days: int,
        *,
        session: Session,
    ) -> list[float | None]:
        """Sleep scores over ``[end_date − (days−1), end_date]``, oldest first
        (today last). The list length is exactly ``days`` — missing days are
        filled with ``None`` so the frontend can render a "missed night" bar
        without the array indices drifting from the calendar.

        Backs the Sleep card's last-N-nights bar-strip on /wellness.
        """
        end = _dt.date.fromisoformat(end_date)
        start = end - _dt.timedelta(days=days - 1)
        result = session.execute(
            select(cls.date, cls.sleep_score).where(
                cls.user_id == user_id,
                cls.date >= start.isoformat(),
                cls.date <= end.isoformat(),
            )
        )
        rows = {str(d): (float(s) if s is not None else None) for d, s in result.all()}
        out: list[float | None] = []
        cur = start
        while cur <= end:
            out.append(rows.get(cur.isoformat()))
            cur += _dt.timedelta(days=1)
        return out

    @classmethod
    @with_sync_session
    def has_sleep_score_since(cls, user_id: int, dt: DateDTO, *, session: Session) -> bool:
        """True if any row of the user from ``dt`` on has a sleep score."""
        row_id = session.scalar(
            select(cls.id)
            .where(cls.user_id == user_id, cls.date >= dt.isoformat(), cls.sleep_score.isnot(None))
            .limit(1)
        )
        return row_id is not None

    @classmethod
    @with_sync_session
    def has_vitals_since(cls, user_id: int, dt: DateDTO, *, session: Session) -> tuple[bool, bool]:
        """``(has_hrv, has_resting_hr)``: True if any row of the user from ``dt`` on has a value above zero."""
        max_hrv, max_rhr = session.execute(
            select(func.max(cls.hrv), func.max(cls.resting_hr)).where(
                cls.user_id == user_id, cls.date >= dt.isoformat()
            )
        ).one()
        return bool(max_hrv), bool(max_rhr)

    @classmethod
    def _apply_intervals_fields(cls, row: "Wellness", wellness: WellnessDTO) -> None:
        # Apply non-None Intervals.icu fields onto a wellness row. ``sport_info``
        # is merged (not replaced) so locally-tracked sport CTL survives.
        for field, val in wellness.intervals_dict().items():
            if val is None:
                continue
            if field == "sport_info":
                val = cls._merge_sport_info(row.sport_info, val)
            setattr(row, field, val)

    @classmethod
    @with_sync_session
    def save(
        cls,
        user_id: int,
        *,
        wellness: WellnessDTO,
        session: Session,
    ) -> ORMDTO:

        date_str = wellness.id

        row = session.execute(select(cls).where(cls.user_id == user_id, cls.date == date_str)).scalar_one_or_none()

        is_new = row is None
        if is_new:
            row = cls(date=date_str, user_id=user_id, sport_info=[])
            session.add(row)
        elif row.updated == wellness.updated:
            return ORMDTO(is_new=False, is_changed=False, row=row)

        cls._apply_intervals_fields(row, wellness)

        try:
            session.commit()
        except IntegrityError as e:
            # Narrow recovery to the specific (user_id, date) unique-violation
            # race (issue #255): bootstrap chunk retries and WELLNESS_UPDATED
            # webhooks can both try to create the same row. SQLSTATE 23505 +
            # constraint name pins this to ``uq_wellness_user_date`` only —
            # FK / CHECK / NOT NULL violations re-raise so real data defects
            # still surface (otherwise ``scalar_one()`` below would mask them
            # as ``NoResultFound``).
            pgcode = getattr(e.orig, "pgcode", None)
            constraint = getattr(getattr(e.orig, "diag", None), "constraint_name", None)
            if pgcode != "23505" or constraint != "uq_wellness_user_date":
                raise
            session.rollback()
            row = session.execute(select(cls).where(cls.user_id == user_id, cls.date == date_str)).scalar_one()
            if row.updated == wellness.updated:
                return ORMDTO(is_new=False, is_changed=False, row=row)
            cls._apply_intervals_fields(row, wellness)
            # Second commit is UPDATE-only: ``uq_wellness_user_date`` cannot
            # fire on UPDATE (SQLSTATE 23505 is INSERT-time), so this commit
            # doesn't need its own retry guard.
            session.commit()
            is_new = False

        session.refresh(row)
        return ORMDTO(is_new=is_new, is_changed=True, row=row)

    @classmethod
    @with_sync_session
    def update_loads(
        cls,
        user_id: int,
        dt: DateDTO,
        *,
        ctl: float | None,
        atl: float | None,
        ramp_rate: float | None,
        ctl_load: float | None,
        atl_load: float | None,
        session: Session,
    ) -> bool:
        """In-place UPDATE of training-load columns for `(user_id, dt)`.

        Used by the FITNESS_UPDATED webhook to push new CTL/ATL into today's
        wellness row without round-tripping to Intervals.icu — payload already
        carries the recalculated values. No-op if the row doesn't exist yet
        (next regular wellness sync will materialize it).
        """
        row = session.execute(
            select(cls).where(cls.user_id == user_id, cls.date == dt.isoformat())
        ).scalar_one_or_none()
        if row is None:
            return False
        row.ctl = ctl
        row.atl = atl
        row.ramp_rate = ramp_rate
        row.ctl_load = ctl_load
        row.atl_load = atl_load
        session.commit()
        return True

    @classmethod
    @with_sync_session
    def update_sport_load_range(
        cls,
        user_id: int,
        values: dict[_dt.date, tuple[dict[str, float], dict[str, float]]],
        *,
        session: Session,
    ) -> int:
        """Merge per-sport ``(ctl, atl)`` of each day into wellness.sport_info JSON.

        Preserves the Intervals.icu fields (eftp, wPrime, pMax). A day without a
        wellness row is skipped. Returns the number of changed rows.
        """
        if not values:
            return 0

        rows = session.scalars(
            select(cls).where(
                cls.user_id == user_id,
                cls.date >= min(values).isoformat(),
                cls.date <= max(values).isoformat(),
            )
        ).all()

        changed = 0
        for row in rows:
            day_values = values.get(_dt.date.fromisoformat(row.date))
            if day_values is None:
                continue
            sport_info = cls._with_sport_load(row.sport_info, *day_values)
            if sport_info != row.sport_info:
                row.sport_info = sport_info
                changed += 1
        session.commit()
        return changed

    @staticmethod
    def _with_sport_load(
        sport_info: list[dict] | None,
        sport_ctl: dict[str, float],
        sport_atl: dict[str, float],
    ) -> list[dict]:
        """Copy of ``sport_info`` with the ctl/atl keys of swim, ride and run set.

        The JSON column is not MutableList-wrapped: SQLAlchemy compares the new value
        with the loaded one. The dicts are copied, because after a change in place
        both sides are equal and no UPDATE is issued.
        """
        new_info = [dict(e) for e in (sport_info or [])]
        by_type = {e["type"].lower(): e for e in new_info if e.get("type")}
        for sport, iv_type in _CANONICAL_TO_TYPE.items():
            entry = by_type.get(sport)
            if entry is None:
                entry = {"type": iv_type}
                new_info.append(entry)
            entry["ctl"] = sport_ctl[sport]
            entry["atl"] = sport_atl[sport]
        return new_info


class WellnessLog(Base):
    """History of the night data of a ``wellness`` row, which keeps only the last values.

    Never read by the app. It shows if a morning report used a part of the night
    and when the final sleep duration came (#580). No retention limit; the rows go
    with the athlete's data deletion request.

    An inactive athlete has no current ``wellness`` row, so ``add_inactive`` keeps
    the webhook record itself (#586).
    """

    __tablename__ = "wellness_log"
    __table_args__ = (Index("ix_wellness_log_user_id_date", "user_id", "date"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE", name="fk_wellness_log_user_id_users"), nullable=False
    )
    date: Mapped[str] = mapped_column(String, nullable=False)  # "YYYY-MM-DD", the day of the wellness row
    # "update": the row changed. "report": the report actor took the slot; it reads the live row after that.
    # "inactive": a webhook record of an inactive athlete; the values are the payload, not a row.
    event: Mapped[str] = mapped_column(String, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False
    )
    updated: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)  # from Intervals.icu
    sleep_secs: Mapped[int | None] = mapped_column(Integer, nullable=True)
    sleep_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    sleep_quality: Mapped[int | None] = mapped_column(Integer, nullable=True)
    hrv: Mapped[float | None] = mapped_column(Float, nullable=True)
    resting_hr: Mapped[int | None] = mapped_column(Integer, nullable=True)

    @classmethod
    @with_sync_session
    def add(cls, user_id: int, row: Wellness, event: Literal["update", "report"], *, session: Session) -> None:
        session.add(
            cls(
                user_id=user_id,
                date=row.date,
                event=event,
                updated=row.updated,
                sleep_secs=row.sleep_secs,
                sleep_score=row.sleep_score,
                sleep_quality=row.sleep_quality,
                hrv=row.hrv,
                resting_hr=row.resting_hr,
            )
        )
        session.commit()

    @classmethod
    @with_sync_session
    def add_inactive(cls, user_id: int, wellness: WellnessDTO, *, session: Session) -> bool:
        """Add the webhook record of an inactive athlete. False if nothing was added.

        A record with the same ``updated`` as the last row of the day adds nothing,
        as for an active athlete. Without ``athlete_id`` nothing is added: the
        athlete asked for the data deletion while the message was in the queue.
        """
        # If an erasure holds the row, this waits for its commit. ``KEY SHARE`` is
        # the lock that the foreign key takes on INSERT anyway.
        athlete_id = session.scalar(
            select(User.athlete_id).where(User.id == user_id).with_for_update(read=True, key_share=True)
        )
        if not athlete_id or not wellness.id:
            return False
        last = session.execute(
            select(cls.updated).where(cls.user_id == user_id, cls.date == wellness.id).order_by(cls.id.desc()).limit(1)
        ).first()
        if last is not None and last.updated == wellness.updated:
            return False
        session.add(
            cls(
                user_id=user_id,
                date=wellness.id,
                event="inactive",
                updated=wellness.updated,
                sleep_secs=wellness.sleep_secs,
                sleep_score=wellness.sleep_score,
                sleep_quality=wellness.sleep_quality,
                hrv=wellness.hrv,
                resting_hr=wellness.resting_hr,
            )
        )
        session.commit()
        return True

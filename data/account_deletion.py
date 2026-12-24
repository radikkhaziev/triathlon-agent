"""Erase an athlete's data on request (Intervals.icu API Terms, privacy notice).

Two phases. ``POST /api/account/delete-data`` clears the personal fields of the
``users`` row at once (``User.erase_personal_data``), which cuts off webhooks,
MCP and scheduled actors. ``actor_delete_user_data`` then calls
``erase_user_data`` for everything else.
"""

import logging
from pathlib import Path

from sqlalchemy import delete, select, tuple_
from sqlalchemy.orm import Session

from data.avatar_storage import avatar_path
from data.db import (
    Activity,
    ActivityAchievement,
    ActivityDetail,
    ActivityHrv,
    ActivityWeather,
    AiWorkout,
    ApiUsageDaily,
    AthleteGoal,
    AthleteSettings,
    ChatTurn,
    EnduranceScore,
    FitnessProjection,
    GarminAbnormalHrEvents,
    GarminBioMetrics,
    GarminDailySummary,
    GarminFitnessMetrics,
    GarminHealthStatus,
    GarminRacePredictions,
    GarminSleep,
    GarminTrainingLoad,
    GarminTrainingReadiness,
    HrvAnalysis,
    IqosDaily,
    MoodCheckin,
    PaBaseline,
    Race,
    RacePlan,
    RacePlanCompliance,
    RhrAnalysis,
    ScheduledWorkout,
    StarTransaction,
    TrainingLog,
    User,
    UserBackfillState,
    UserFact,
    WeeklyReport,
    Wellness,
    WellnessLog,
    WorkoutCard,
    get_sync_session,
)
from data.workout_pages import WORKOUT_PAGES_DIR, workout_page_name

logger = logging.getLogger(__name__)

# Keyed by activity, no ``user_id`` column.
ERASED_BY_ACTIVITY = (ActivityDetail, ActivityHrv, ActivityWeather)

# Order matters: children before the rows they reference.
ERASED_BY_USER = (
    RacePlanCompliance,
    RacePlan,
    TrainingLog,
    Race,
    ActivityAchievement,
    Activity,
    AiWorkout,
    AthleteGoal,
    AthleteSettings,
    ChatTurn,
    EnduranceScore,
    FitnessProjection,
    GarminAbnormalHrEvents,
    GarminBioMetrics,
    GarminDailySummary,
    GarminFitnessMetrics,
    GarminHealthStatus,
    GarminRacePredictions,
    GarminSleep,
    GarminTrainingLoad,
    GarminTrainingReadiness,
    HrvAnalysis,
    IqosDaily,
    MoodCheckin,
    PaBaseline,
    RhrAnalysis,
    ScheduledWorkout,
    UserBackfillState,
    UserFact,
    WeeklyReport,
    Wellness,
    WellnessLog,
    WorkoutCard,
)

# Donation ledger and AI cost accounting stay. The privacy notice says so.
KEPT = (ApiUsageDaily, StarTransaction)


def _workout_pages(user_id: int, session: Session) -> list[Path]:
    """Pages of the user's workout cards, without those another athlete shares."""
    key = (WorkoutCard.date, WorkoutCard.name)
    others = select(*key).where(WorkoutCard.user_id != user_id)
    cards = session.execute(select(*key).where(WorkoutCard.user_id == user_id, tuple_(*key).not_in(others)))
    return [WORKOUT_PAGES_DIR / workout_page_name(dt, name) for dt, name in cards]


def _remove_files(user_id: int, chat_id: str, session: Session) -> None:
    fit_paths = session.scalars(
        select(Activity.fit_file_path).where(Activity.user_id == user_id, Activity.fit_file_path.isnot(None))
    )
    for path in [*fit_paths, *_workout_pages(user_id, session), avatar_path(chat_id)]:
        try:
            Path(path).unlink(missing_ok=True)
        except OSError as e:
            logger.warning("Failed to remove %s of user %d: %s", path, user_id, e)


def erase_user_data(user_id: int) -> bool:
    """Delete the files and all rows of the user except ``users`` and ``KEPT``.

    Runs only while ``users.data_erasure_requested_at`` is set and clears it, so
    a repeated message cannot touch the data of an athlete who came back.
    Files go first, because their paths are in the rows.
    """
    with get_sync_session() as session:
        user = session.get(User, user_id, with_for_update=True)
        if user is None or user.data_erasure_requested_at is None:
            logger.warning("Data of user %d not erased: no open request", user_id)
            return False

        _remove_files(user_id, user.chat_id, session)
        own_activities = select(Activity.id).where(Activity.user_id == user_id)
        for model in ERASED_BY_ACTIVITY:
            session.execute(delete(model).where(model.activity_id.in_(own_activities)))
        for model in ERASED_BY_USER:
            session.execute(delete(model).where(model.user_id == user_id))
        user.data_erasure_requested_at = None
        session.commit()
    logger.info("Erased data of user %d", user_id)
    return True

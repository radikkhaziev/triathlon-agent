"""Dramatiq actors package — re-exports public actors for discovery.

Usage: ``dramatiq tasks.actors`` discovers all actors via this __init__.
Private actors (prefixed with _) are internal to the package and should be
imported directly from their submodules when needed (e.g. in tests).
"""

import tasks.middleware  # noqa: F401 — ensure Pydantic encoder is active before any actor dispatch
from tasks.broker import broker  # noqa: F401 — ensure broker is configured before actor discovery

from .activities import (  # noqa: F401
    actor_delete_activity,
    actor_fetch_user_activities,
    actor_rename_activity,
    actor_send_achievement_notification,
    actor_update_activity_details,
)
from .athlets import actor_sync_athlete_goals, actor_sync_athlete_settings, actor_update_zones  # noqa: F401
from .avatars import actor_download_user_avatar  # noqa: F401
from .bootstrap import actor_bootstrap_step, actor_send_bootstrap_start_notification  # noqa: F401
from .changelog import actor_publish_weekly_changelog  # noqa: F401
from .endurance import actor_snapshot_endurance_scores, actor_snapshot_endurance_scores_all_users  # noqa: F401
from .fitness import actor_save_fitness_projection  # noqa: F401
from .progression import actor_retrain_progression_model  # noqa: F401
from .race_models import actor_retrain_race_models  # noqa: F401
from .race_plan import actor_send_pre_race_plan_push  # noqa: F401
from .reports import (  # noqa: F401
    actor_compose_user_evening_report,
    actor_compose_user_morning_report,
    actor_compose_weekly_report,
    actor_echo,
    actor_send_onboarding_hey,
    actor_user_scheduled_workouts,
)
from .training_log import actor_fill_training_log, actor_fill_training_log_post  # noqa: F401
from .wellness import actor_user_wellness  # noqa: F401
from .workout import actor_enrich_humango_workout, actor_push_workout  # noqa: F401

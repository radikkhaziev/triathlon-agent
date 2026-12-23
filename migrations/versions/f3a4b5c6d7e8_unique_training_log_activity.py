"""One training_log row per activity

Revision ID: f3a4b5c6d7e8
Revises: e2f3a4b5c6d7
Create Date: 2026-12-22

Parallel runs of actor_fill_training_log wrote two or more rows for one activity (#536).
The upgrade deletes the extra rows. The row that stays is the first one by: a planned workout,
POST data, the lowest id. It takes the race link and the POST data of the same day from a deleted
row if it has none. The downgrade does not restore the deleted rows.
"""

from __future__ import annotations

import logging

import sqlalchemy as sa
from alembic import op

revision: str = "f3a4b5c6d7e8"
down_revision: str | None = "e2f3a4b5c6d7"
branch_labels = None
depends_on = None

logger = logging.getLogger("alembic.runtime.migration")

_COPY_RACE_LINKS = """
UPDATE training_log AS t
SET race_id = d.race_id, is_race = true
FROM training_log AS d
WHERE t.user_id = d.user_id
  AND t.actual_activity_id = d.actual_activity_id
  AND t.race_id IS NULL
  AND d.race_id IS NOT NULL
"""

# POST data describes the morning after `date`, so a row of another day cannot give it.
_COPY_POST_DATA = """
UPDATE training_log AS t
SET post_recovery_score = d.post_recovery_score,
    post_hrv_delta_pct = d.post_hrv_delta_pct,
    post_rhr_today = d.post_rhr_today,
    post_sleep_score = d.post_sleep_score,
    post_ra_pct = d.post_ra_pct,
    recovery_delta = round((d.post_recovery_score - coalesce(t.pre_recovery_score, 0))::numeric, 1)
FROM training_log AS d
WHERE t.user_id = d.user_id
  AND t.actual_activity_id = d.actual_activity_id
  AND t.date = d.date
  AND t.post_recovery_score IS NULL
  AND d.post_recovery_score IS NOT NULL
"""

_DELETE_EXTRA_ROWS = """
DELETE FROM training_log
WHERE id IN (
    SELECT id
    FROM (
        SELECT id,
               row_number() OVER (
                   PARTITION BY user_id, actual_activity_id
                   ORDER BY (source = 'none'), (post_recovery_score IS NULL), id
               ) AS n
        FROM training_log
        WHERE actual_activity_id IS NOT NULL
    ) AS ranked
    WHERE n > 1
)
"""


def upgrade() -> None:
    # An old worker can add a duplicate between the DELETE and the index.
    op.execute("LOCK TABLE training_log IN SHARE ROW EXCLUSIVE MODE")
    op.execute(_COPY_RACE_LINKS)
    op.execute(_COPY_POST_DATA)
    result = op.get_bind().execute(sa.text(_DELETE_EXTRA_ROWS))
    if result is not None:  # None in the offline mode (`alembic upgrade --sql`)
        logger.info("Deleted %d extra training_log rows", result.rowcount)
    op.create_index(
        "uq_training_log_user_activity",
        "training_log",
        ["user_id", "actual_activity_id"],
        unique=True,
        postgresql_where=sa.text("actual_activity_id IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("uq_training_log_user_activity", table_name="training_log")

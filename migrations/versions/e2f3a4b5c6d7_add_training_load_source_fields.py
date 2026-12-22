"""Add the fields that name the source of an activity's TSS

Revision ID: e2f3a4b5c6d7
Revises: d1e2f3a4b5c6
Create Date: 2026-12-22

Intervals.icu calculates up to three loads for an activity (power, heart rate,
pace) and uses one of them as icu_training_load. All columns are nullable. Old
rows are filled by scripts/backfill_training_load_source.py, not here.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "e2f3a4b5c6d7"
down_revision: str | None = "d1e2f3a4b5c6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("activities", sa.Column("power_load", sa.Integer(), nullable=True))
    op.add_column("activities", sa.Column("hr_load", sa.Integer(), nullable=True))
    op.add_column("activities", sa.Column("pace_load", sa.Integer(), nullable=True))
    op.add_column("activities", sa.Column("hr_load_type", sa.String(), nullable=True))
    op.add_column("activities", sa.Column("pace_load_type", sa.String(), nullable=True))
    op.add_column("athlete_settings", sa.Column("load_order", sa.String(), nullable=True))


def downgrade() -> None:
    op.drop_column("athlete_settings", "load_order")
    op.drop_column("activities", "pace_load_type")
    op.drop_column("activities", "hr_load_type")
    op.drop_column("activities", "pace_load")
    op.drop_column("activities", "hr_load")
    op.drop_column("activities", "power_load")

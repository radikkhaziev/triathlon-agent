"""Add activities.device_name and users.data_erasure_requested_at

Revision ID: c0d1e2f3a4b5
Revises: b9c0d1e2f3a4
Create Date: 2026-12-19

Intervals.icu API Terms: show the recording device, erase data on request.
Both columns are nullable without a default, so no table rewrite. Old
activities keep device_name NULL, there is no backfill.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "c0d1e2f3a4b5"
down_revision: str | None = "b9c0d1e2f3a4"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("activities", sa.Column("device_name", sa.String(), nullable=True))
    op.add_column("users", sa.Column("data_erasure_requested_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("users", "data_erasure_requested_at")
    op.drop_column("activities", "device_name")

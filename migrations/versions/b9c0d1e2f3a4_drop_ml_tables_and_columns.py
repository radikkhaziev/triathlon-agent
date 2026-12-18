"""Drop progression_model_runs and activities.noise_* (ML features removed)

Revision ID: b9c0d1e2f3a4
Revises: a8b9c0d1e2f3
Create Date: 2026-12-18

The progression model, race projection and noise classifier are gone, so nothing
reads or writes these objects any more.

Data loss: downgrade recreates the table, the columns and the indexes empty. The
training-run history and the noise classification are not restored.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "b9c0d1e2f3a4"
down_revision: str | None = "a8b9c0d1e2f3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_index("ix_progression_model_runs_user_id", table_name="progression_model_runs")
    op.drop_table("progression_model_runs")

    op.drop_index("ix_activities_noise", table_name="activities")
    op.drop_column("activities", "noise_scored_at")
    op.drop_column("activities", "noise_reason")


def downgrade() -> None:
    op.add_column("activities", sa.Column("noise_reason", sa.Text(), nullable=True))
    op.add_column("activities", sa.Column("noise_scored_at", sa.DateTime(timezone=True), nullable=True))
    op.create_index("ix_activities_noise", "activities", ["user_id", "type", "noise_reason"])

    op.create_table(
        "progression_model_runs",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("sport", sa.String(length=16), nullable=False),
        sa.Column("trained_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("n_examples", sa.Integer(), nullable=True),
        sa.Column("mae", sa.Float(), nullable=True),
        sa.Column("r2", sa.Float(), nullable=True),
        sa.Column("model_path", sa.String(length=200), nullable=True),
        sa.Column("shap_global_json", sa.JSON(), nullable=True),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("user_id", "sport", "trained_at", name="uq_progression_user_sport_trained"),
    )
    op.create_index("ix_progression_model_runs_user_id", "progression_model_runs", ["user_id"])

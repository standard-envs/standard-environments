"""106: persist normalized RewardKit criterion results.

Revision ID: 106a1b2c3d4e
Revises: 103b1c2d3e4f
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "106a1b2c3d4e"
down_revision: str | None = "103b1c2d3e4f"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "trial_criterion_results",
        sa.Column("trial_id", sa.Uuid(), nullable=False),
        sa.Column("dimension", sa.Text(), nullable=False),
        sa.Column("criterion_id", sa.Text(), nullable=False),
        sa.Column("criterion_name", sa.Text(), nullable=True),
        sa.Column("score", sa.Float(), nullable=True),
        sa.Column("weight", sa.Float(), nullable=True),
        sa.Column("passed", sa.Boolean(), nullable=True),
        sa.Column("raw", sa.Text(), nullable=True),
        sa.Column("reasoning", sa.Text(), nullable=True),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("attempts", sa.Integer(), nullable=True),
        sa.Column("kind", sa.Text(), nullable=True),
        sa.Column("judge_agent", sa.Text(), nullable=True),
        sa.Column("judge_model", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "attempts IS NULL OR attempts >= 0",
            name=op.f("ck_trial_criterion_results_attempts_nonnegative"),
        ),
        sa.CheckConstraint(
            "(status = 'scored' AND score IS NOT NULL AND passed IS NOT NULL "
            "AND error IS NULL) OR "
            "(status = 'errored' AND score IS NULL AND passed IS NULL "
            "AND error IS NOT NULL AND btrim(error) <> '')",
            name=op.f("ck_trial_criterion_results_outcome_shape"),
        ),
        sa.CheckConstraint(
            "status IN ('scored', 'errored')",
            name=op.f("ck_trial_criterion_results_status"),
        ),
        sa.CheckConstraint(
            "weight IS NULL OR weight >= 0",
            name=op.f("ck_trial_criterion_results_weight_nonnegative"),
        ),
        sa.ForeignKeyConstraint(
            ["trial_id"],
            ["trials.trial_id"],
            name=op.f("fk_trial_criterion_results_trial_id"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint(
            "trial_id",
            "dimension",
            "criterion_id",
            name=op.f("pk_trial_criterion_results"),
        ),
    )
    op.create_index(
        "ix_trial_criterion_results_criterion_id",
        "trial_criterion_results",
        ["criterion_id"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(
        "ix_trial_criterion_results_criterion_id",
        table_name="trial_criterion_results",
    )
    op.drop_table("trial_criterion_results")

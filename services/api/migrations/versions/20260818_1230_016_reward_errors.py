"""016: preserve errored verifier dimensions without inventing a zero

Revision ID: 016a1b2c3d4e
Revises: 022a1b2c3d4e
Create Date: 2026-08-18 12:30:00.000000+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "016a1b2c3d4e"
down_revision: str | None = "022a1b2c3d4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.alter_column("trial_rewards", "value", existing_type=sa.Float(), nullable=True)
    op.add_column(
        "trial_rewards",
        sa.Column(
            "status",
            sa.Text(),
            server_default="scored",
            nullable=False,
        ),
    )
    op.add_column("trial_rewards", sa.Column("error", sa.Text(), nullable=True))
    op.add_column("trial_rewards", sa.Column("attempts", sa.Integer(), nullable=True))
    op.add_column("trial_rewards", sa.Column("kind", sa.Text(), nullable=True))
    op.create_check_constraint(
        "status",
        "trial_rewards",
        "status IN ('scored', 'errored')",
    )
    op.create_check_constraint(
        "outcome_shape",
        "trial_rewards",
        "(status = 'scored' AND value IS NOT NULL AND error IS NULL "
        "AND kind IS NULL) OR "
        "(status = 'errored' AND value IS NULL AND error IS NOT NULL "
        "AND btrim(error) <> '' "
        "AND kind IS NOT NULL AND btrim(kind) <> '')",
    )
    op.create_check_constraint(
        "attempts_nonnegative",
        "trial_rewards",
        "attempts IS NULL OR attempts >= 0",
    )


def downgrade() -> None:
    # Errored rows have no honest numeric representation in the old schema.
    op.execute("DELETE FROM trial_rewards WHERE status = 'errored'")
    op.drop_constraint(
        op.f("ck_trial_rewards_attempts_nonnegative"),
        "trial_rewards",
        type_="check",
    )
    op.drop_constraint(
        op.f("ck_trial_rewards_outcome_shape"), "trial_rewards", type_="check"
    )
    op.drop_constraint(op.f("ck_trial_rewards_status"), "trial_rewards", type_="check")
    op.drop_column("trial_rewards", "attempts")
    op.drop_column("trial_rewards", "kind")
    op.drop_column("trial_rewards", "error")
    op.drop_column("trial_rewards", "status")
    op.alter_column("trial_rewards", "value", existing_type=sa.Float(), nullable=False)

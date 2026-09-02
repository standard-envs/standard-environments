"""144b: a self-hosted judge alias travels on the job's gateway route.

The run's virtual key must reach the judge alias as well as the agent alias,
so the durable intent carries both (ticket 144).

Revision ID: 144b1c2d3e4f
Revises: 144a1b2c3d4e
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "144b1c2d3e4f"
down_revision: str | None = "144a1b2c3d4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("job_gateway_routes", sa.Column("judge_model", sa.Text(), nullable=True))
    op.create_check_constraint(
        op.f("ck_job_gateway_routes_judge_model_bounded"),
        "job_gateway_routes",
        "judge_model IS NULL OR length(judge_model) BETWEEN 1 AND 500",
    )


def downgrade() -> None:
    op.execute(
        """
        DO $$ BEGIN
          IF EXISTS (
            SELECT 1 FROM job_gateway_routes WHERE judge_model IS NOT NULL
          ) THEN
            RAISE EXCEPTION 'cannot downgrade: self-hosted judge routes exist';
          END IF;
        END $$
        """
    )
    op.drop_constraint(
        op.f("ck_job_gateway_routes_judge_model_bounded"),
        "job_gateway_routes",
        type_="check",
    )
    op.drop_column("job_gateway_routes", "judge_model")

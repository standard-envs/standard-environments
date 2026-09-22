"""461: the per-run gateway cap is the user's own number, or none.

Revision ID: 461a1b2c3d4e
Revises: 455f6a7b8c9d
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "461a1b2c3d4e"
down_revision: str | None = "455f6a7b8c9d"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CONSTRAINT = "ck_job_gateway_routes_max_budget_finite_positive"


def upgrade() -> None:
    op.add_column(
        "users", sa.Column("max_spend_per_run_usd", sa.Float(), nullable=True)
    )
    op.alter_column("job_gateway_routes", "max_budget_usd", nullable=True)
    op.drop_constraint(op.f(_CONSTRAINT), "job_gateway_routes", type_="check")
    op.create_check_constraint(
        op.f(_CONSTRAINT),
        "job_gateway_routes",
        "max_budget_usd IS NULL OR (max_budget_usd > 0 "
        "AND max_budget_usd < 'Infinity'::double precision)",
    )


def downgrade() -> None:
    # A route minted with no cap has no honest number; refuse rather than invent one.
    op.execute(
        "DO $$ BEGIN IF EXISTS (SELECT 1 FROM job_gateway_routes "
        "WHERE max_budget_usd IS NULL) THEN RAISE EXCEPTION "
        "'job_gateway_routes holds uncapped routes; 461 cannot be downgraded'; "
        "END IF; END $$"
    )
    op.drop_constraint(op.f(_CONSTRAINT), "job_gateway_routes", type_="check")
    op.create_check_constraint(
        op.f(_CONSTRAINT),
        "job_gateway_routes",
        "max_budget_usd > 0 AND max_budget_usd < 'Infinity'::double precision",
    )
    op.alter_column("job_gateway_routes", "max_budget_usd", nullable=False)
    op.drop_column("users", "max_spend_per_run_usd")

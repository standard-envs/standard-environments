"""An operator's retry carries no spend ceiling; the automatic scheduler keeps its own.
Revision ID: f8b52d0a3c69. Revises: f3b8a6d1c047."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f8b52d0a3c69"
down_revision: str | Sequence[str] | None = "f3b8a6d1c047"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Drop the operator request's ceiling; a per-slot request may now hold none."""
    # Review, PR 1: the column is dropped here, not in a later release, because a
    # change ships its column drop in the same PR (principal, 2026-09-24). Between
    # migrate-database and deploy the old API fails an operator retry; the PR body
    # states that window, and the downgrade below restores the column.
    op.drop_constraint(
        op.f("ck_run_group_operator_retry_requests_spend_nonnegative"),
        "run_group_operator_retry_requests",
        type_="check",
    )
    op.drop_column("run_group_operator_retry_requests", "spend_ceiling_usd")
    op.alter_column(
        "run_group_attempt_retry_requests", "spend_ceiling_usd", nullable=True
    )


def downgrade() -> None:
    """Put the ceiling back; a request made without one reads 0, its real value lost."""
    op.execute(
        "UPDATE run_group_attempt_retry_requests SET spend_ceiling_usd = 0 "
        "WHERE spend_ceiling_usd IS NULL"
    )
    op.alter_column(
        "run_group_attempt_retry_requests", "spend_ceiling_usd", nullable=False
    )
    op.add_column(
        "run_group_operator_retry_requests",
        sa.Column(
            "spend_ceiling_usd", sa.Numeric(), nullable=False, server_default="0"
        ),
    )
    op.alter_column(
        "run_group_operator_retry_requests", "spend_ceiling_usd", server_default=None
    )
    op.create_check_constraint(
        op.f("ck_run_group_operator_retry_requests_spend_nonnegative"),
        "run_group_operator_retry_requests",
        "spend_ceiling_usd >= 0",
    )

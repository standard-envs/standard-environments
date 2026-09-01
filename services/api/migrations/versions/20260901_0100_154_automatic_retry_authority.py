"""Freeze run-group automatic retry count and spend authority."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "154f1a2b3c4d"
down_revision: str | Sequence[str] | None = "154e2a3b4c5e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "run_groups",
        sa.Column(
            "retry_max_retries",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )
    op.add_column(
        "run_groups",
        sa.Column(
            "retry_spend_ceiling_usd",
            sa.Numeric(),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )
    op.create_check_constraint(
        op.f("ck_run_groups_retry_max_retries_nonnegative"),
        "run_groups",
        "retry_max_retries >= 0",
    )
    op.create_check_constraint(
        op.f("ck_run_groups_retry_spend_ceiling_nonnegative"),
        "run_groups",
        "retry_spend_ceiling_usd >= 0",
    )
    op.alter_column("run_groups", "retry_max_retries", server_default=None)
    op.alter_column("run_groups", "retry_spend_ceiling_usd", server_default=None)
    op.add_column(
        "run_group_attempt_executions",
        sa.Column("automatic_retry_decision", sa.Text(), nullable=True),
    )
    op.add_column(
        "run_group_attempt_executions",
        sa.Column(
            "automatic_retry_evaluated_at",
            sa.DateTime(timezone=True),
            nullable=True,
        ),
    )
    op.add_column(
        "run_group_attempt_executions",
        sa.Column("automatic_retry_error", sa.Text(), nullable=True),
    )
    op.create_check_constraint(
        op.f("ck_run_group_attempt_executions_auto_retry_complete"),
        "run_group_attempt_executions",
        "(automatic_retry_decision IS NULL) = (automatic_retry_evaluated_at IS NULL)",
    )
    op.create_check_constraint(
        op.f("ck_run_group_attempt_executions_auto_retry_supported"),
        "run_group_attempt_executions",
        "automatic_retry_decision IS NULL OR automatic_retry_decision IN "
        "('scheduled', 'retry_count_exhausted', 'spend_ceiling_exceeded', "
        "'schedule_window_exceeded', 'replacement_refused')",
    )
    op.create_check_constraint(
        op.f("ck_run_group_attempt_executions_auto_retry_error_exact"),
        "run_group_attempt_executions",
        "(automatic_retry_decision IS NOT DISTINCT FROM 'replacement_refused') = "
        "(automatic_retry_error IS NOT NULL)",
    )


def downgrade() -> None:
    op.drop_constraint(
        op.f("ck_run_group_attempt_executions_auto_retry_error_exact"),
        "run_group_attempt_executions",
        type_="check",
    )
    op.drop_constraint(
        op.f("ck_run_group_attempt_executions_auto_retry_supported"),
        "run_group_attempt_executions",
        type_="check",
    )
    op.drop_constraint(
        op.f("ck_run_group_attempt_executions_auto_retry_complete"),
        "run_group_attempt_executions",
        type_="check",
    )
    op.drop_column("run_group_attempt_executions", "automatic_retry_evaluated_at")
    op.drop_column("run_group_attempt_executions", "automatic_retry_decision")
    op.drop_column("run_group_attempt_executions", "automatic_retry_error")
    op.drop_constraint(
        op.f("ck_run_groups_retry_spend_ceiling_nonnegative"),
        "run_groups",
        type_="check",
    )
    op.drop_constraint(
        op.f("ck_run_groups_retry_max_retries_nonnegative"),
        "run_groups",
        type_="check",
    )
    op.drop_column("run_groups", "retry_spend_ceiling_usd")
    op.drop_column("run_groups", "retry_max_retries")

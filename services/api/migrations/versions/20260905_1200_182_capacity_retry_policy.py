"""182: register capacity_unavailable in the retry-policy registry.

Revision ID: 182a1b2c3d4e
Revises: 164a1b2c3d4e
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "182a1b2c3d4e"
down_revision: str | None = "164a1b2c3d4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_OLD_REASONS = (
    "'rate_limit', 'transient_provider_5xx', "
    "'sandbox_startup_loss', 'worker_lease_loss'"
)
_NEW_REASONS = _OLD_REASONS + ", 'capacity_unavailable'"


def upgrade() -> None:
    # A newly added PostgreSQL enum value cannot be used until the transaction
    # adding it commits (precedent: 118a1b2c3d4e).
    with op.get_context().autocommit_block():
        op.execute(
            "ALTER TYPE system_error_kind ADD VALUE IF NOT EXISTS "
            "'capacity_unavailable'"
        )
    op.drop_constraint(
        op.f("ck_run_group_operator_retry_reasons_reason_retryable"),
        "run_group_operator_retry_reasons",
        type_="check",
    )
    op.create_check_constraint(
        op.f("ck_run_group_operator_retry_reasons_reason_retryable"),
        "run_group_operator_retry_reasons",
        f"reason_code IN ({_NEW_REASONS})",
    )
    op.add_column(
        "job_submissions", sa.Column("retained_output_ref", sa.Text(), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("job_submissions", "retained_output_ref")
    # Audit trail, not durable data: discard rather than refuse
    # downgrade over a row the narrower CHECK can't hold (PR 244).
    op.execute(
        "DELETE FROM run_group_operator_retry_reasons "
        "WHERE reason_code = 'capacity_unavailable'"
    )
    op.drop_constraint(
        op.f("ck_run_group_operator_retry_reasons_reason_retryable"),
        "run_group_operator_retry_reasons",
        type_="check",
    )
    op.create_check_constraint(
        op.f("ck_run_group_operator_retry_reasons_reason_retryable"),
        "run_group_operator_retry_reasons",
        f"reason_code IN ({_OLD_REASONS})",
    )
    # PostgreSQL has no safe DROP VALUE; an unused additive enum label at the
    # parent revision is harmless (precedent: 118a1b2c3d4e).

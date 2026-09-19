"""445: an operator may rerun any failed run (`platform_failure`).

Revision ID: 445a1b2c3d4e
Revises: 429b2c3d4e5f
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "445a1b2c3d4e"
down_revision: str | None = "429b2c3d4e5f"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CONSTRAINT = "ck_run_group_operator_retry_reasons_reason_retryable"
_OLD_REASONS = (
    "'rate_limit', 'transient_provider_5xx', "
    "'sandbox_startup_loss', 'worker_lease_loss', 'capacity_unavailable'"
)
_NEW_REASONS = _OLD_REASONS + ", 'platform_failure'"


def _replace_check(reasons: str) -> None:
    op.drop_constraint(
        op.f(_CONSTRAINT), "run_group_operator_retry_reasons", type_="check"
    )
    op.create_check_constraint(
        op.f(_CONSTRAINT),
        "run_group_operator_retry_reasons",
        f"reason_code IN ({reasons})",
    )


def upgrade() -> None:
    # A new enum value is unusable until its transaction commits (182a1b2c3d4e).
    with op.get_context().autocommit_block():
        op.execute(
            "ALTER TYPE system_error_kind ADD VALUE IF NOT EXISTS 'platform_failure'"
        )
    _replace_check(_NEW_REASONS)


def downgrade() -> None:
    # Audit trail, not durable data (PR 244); PostgreSQL has no safe DROP VALUE.
    op.execute(
        "DELETE FROM run_group_operator_retry_reasons "
        "WHERE reason_code = 'platform_failure'"
    )
    _replace_check(_OLD_REASONS)

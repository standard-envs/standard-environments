"""An operator may rerun a void trial of a succeeded job (`void_trial`).

Revision ID: e7a30c51d9b4
Revises: c4f1a8e93b27
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "e7a30c51d9b4"
down_revision: str | None = "c4f1a8e93b27"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CONSTRAINT = "ck_run_group_operator_retry_reasons_reason_retryable"
_OLD_REASONS = (
    "'rate_limit', 'transient_provider_5xx', 'sandbox_startup_loss', "
    "'worker_lease_loss', 'capacity_unavailable', 'platform_failure'"
)
_NEW_REASONS = _OLD_REASONS + ", 'void_trial'"


def _replace_check(reasons: str) -> None:
    """Swap the operator-reason CHECK for one naming *reasons*."""
    op.drop_constraint(
        op.f(_CONSTRAINT), "run_group_operator_retry_reasons", type_="check"
    )
    op.create_check_constraint(
        op.f(_CONSTRAINT),
        "run_group_operator_retry_reasons",
        f"reason_code IN ({reasons})",
    )


def upgrade() -> None:
    """Add the enum value (usable only after its own commit), then the CHECK."""
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE system_error_kind ADD VALUE IF NOT EXISTS 'void_trial'")
    _replace_check(_NEW_REASONS)


def downgrade() -> None:
    """Drop the audit rows naming it; PostgreSQL has no safe DROP VALUE."""
    op.execute(
        "DELETE FROM run_group_operator_retry_reasons WHERE reason_code = 'void_trial'"
    )
    _replace_check(_OLD_REASONS)

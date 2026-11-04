"""Retrying a cancelled run group reruns the trials its cancel stopped, under the
operator reason `cancelled_trial`.

Revision ID: 9d2f6b8e4a17
Revises: 7c4e2a91b5d3
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "9d2f6b8e4a17"
down_revision: str | None = "7c4e2a91b5d3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CONSTRAINT = "ck_run_group_operator_retry_reasons_reason_retryable"
_OLD_REASONS = (
    "'rate_limit', 'transient_provider_5xx', 'sandbox_startup_loss', "
    "'worker_lease_loss', 'capacity_unavailable', 'platform_failure', 'void_trial'"
)
_NEW_REASONS = _OLD_REASONS + ", 'cancelled_trial'"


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
        op.execute(
            "ALTER TYPE system_error_kind ADD VALUE IF NOT EXISTS 'cancelled_trial'"
        )
    _replace_check(_NEW_REASONS)


def downgrade() -> None:
    """Rewrite `cancelled_trial` to `platform_failure` in every column of the enum,
    since the parent revision cannot read it; PostgreSQL has no DROP VALUE."""
    # An operator reason is part of a key that may already hold platform_failure.
    op.execute(
        "DELETE FROM run_group_operator_retry_reasons"
        " WHERE reason_code = 'cancelled_trial'"
    )
    columns = op.get_bind().execute(
        sa.text(
            "SELECT table_schema, table_name, column_name"
            " FROM information_schema.columns WHERE udt_name = 'system_error_kind'"
        )
    )
    for schema, table, column in columns.all():
        op.execute(
            f'UPDATE "{schema}"."{table}" SET "{column}" = \'platform_failure\''
            f" WHERE \"{column}\" = 'cancelled_trial'"
        )
    _replace_check(_OLD_REASONS)

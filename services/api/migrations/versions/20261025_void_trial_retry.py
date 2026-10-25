"""An operator may rerun a void trial of a succeeded job (`void_trial`); each rerun
names the trial it replaces (`replaces_trial_id`).

Revision ID: e7a30c51d9b4
Revises: e7c3a91d5b20
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e7a30c51d9b4"
down_revision: str | None = "e7c3a91d5b20"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CONSTRAINT = "ck_run_group_operator_retry_reasons_reason_retryable"
_EXECUTIONS = "run_group_attempt_executions"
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
    """Add the enum value (usable only after its own commit), the CHECK, and the
    replaced-trial link with one rerun per trial."""
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE system_error_kind ADD VALUE IF NOT EXISTS 'void_trial'")
    _replace_check(_NEW_REASONS)
    op.add_column(_EXECUTIONS, sa.Column("replaces_trial_id", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        op.f("fk_run_group_attempt_executions_replaces_trial_id"),
        _EXECUTIONS,
        "trials",
        ["replaces_trial_id"],
        ["trial_id"],
        ondelete="SET NULL",
    )
    op.create_index(
        "uq_run_group_attempt_executions_replaces_trial_id",
        _EXECUTIONS,
        ["replaces_trial_id"],
        unique=True,
        postgresql_where=sa.text("replaces_trial_id IS NOT NULL"),
    )


def downgrade() -> None:
    """Drop the link, then rewrite `void_trial` to `platform_failure` in every column of
    the enum, since the parent revision cannot read it; PostgreSQL has no DROP VALUE."""
    op.drop_index("uq_run_group_attempt_executions_replaces_trial_id", _EXECUTIONS)
    op.drop_constraint(
        op.f("fk_run_group_attempt_executions_replaces_trial_id"),
        _EXECUTIONS,
        type_="foreignkey",
    )
    op.drop_column(_EXECUTIONS, "replaces_trial_id")
    # An operator reason is part of a key that may already hold platform_failure.
    op.execute(
        "DELETE FROM run_group_operator_retry_reasons WHERE reason_code = 'void_trial'"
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
            f" WHERE \"{column}\" = 'void_trial'"
        )
    _replace_check(_OLD_REASONS)

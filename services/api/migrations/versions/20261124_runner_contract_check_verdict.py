"""Require a single outcome for completed runner contract checks."""

from alembic import op

revision = "acc7f3817f7a"
down_revision = "e4a82b6c1d70"
branch_labels = None
depends_on = None

_TABLE = "runner_contract_checks"
_CHECK = "ck_runner_contract_checks_verdict_matches_completion"
_COMPLETION = "(checked_at IS NOT NULL) = (digest IS NOT NULL OR reason IS NOT NULL)"


def upgrade() -> None:
    """Validate the stricter check under the migrator's bounded lock wait."""
    op.drop_constraint(op.f(_CHECK), _TABLE, type_="check")
    op.create_check_constraint(
        op.f(_CHECK), _TABLE, _COMPLETION + " AND (digest IS NULL OR reason IS NULL)"
    )


def downgrade() -> None:
    """Restore the previous completion check."""
    op.drop_constraint(op.f(_CHECK), _TABLE, type_="check")
    op.create_check_constraint(op.f(_CHECK), _TABLE, _COMPLETION)

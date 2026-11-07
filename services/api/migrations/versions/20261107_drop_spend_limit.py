"""Drop the per-run spend limit: the Settings cap, the launch cap and the key budget."""

import sqlalchemy as sa
from alembic import op

revision = "5cf673671c48"
down_revision = "c3a71f9d2e58"
branch_labels = None
depends_on = None

_FINITE = "{0} IS NULL OR ({0} > 0 AND {0} < 'Infinity'::double precision)"
#: (table, column, check constraint) for each column that stored the limit.
_COLUMNS = (
    ("users", "max_spend_per_run_usd", None),
    (
        "run_groups",
        "max_spend_per_run_usd",
        "ck_run_groups_max_spend_per_run_finite_positive",
    ),
    (
        "job_gateway_routes",
        "max_budget_usd",
        "ck_job_gateway_routes_max_budget_finite_positive",
    ),
)


def upgrade() -> None:
    """Drop each column with its check; nothing reads or writes them any more."""
    # Until Deploy replaces it, the old API maps these columns and its user loads fail;
    # the owner accepted that window on 2026-11-06.
    for table, column, check in _COLUMNS:
        if check is not None:
            op.drop_constraint(op.f(check), table, type_="check")
        op.drop_column(table, column)


def downgrade() -> None:
    """Re-add the columns empty with their checks; dropped values are not restored."""
    for table, column, check in _COLUMNS:
        op.add_column(table, sa.Column(column, sa.Float(), nullable=True))
        if check is not None:
            op.create_check_constraint(op.f(check), table, _FINITE.format(column))

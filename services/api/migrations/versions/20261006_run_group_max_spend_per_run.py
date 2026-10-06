"""A launch's own per-run gateway spend limit, set on the launch form."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c41d7e9a2b60"
down_revision: str | Sequence[str] | None = "b980fe205c1b"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add the nullable limit; a launch that stated none keeps the Settings number."""
    op.add_column("run_groups", sa.Column("max_spend_per_run_usd", sa.Float()))
    op.create_check_constraint(
        op.f("ck_run_groups_max_spend_per_run_finite_positive"),
        "run_groups",
        "max_spend_per_run_usd IS NULL OR (max_spend_per_run_usd > 0 AND "
        "max_spend_per_run_usd < 'Infinity'::double precision)",
    )


def downgrade() -> None:
    """Drop the limit; runs already launched keep the budget their key was given."""
    op.drop_constraint(
        op.f("ck_run_groups_max_spend_per_run_finite_positive"),
        "run_groups",
        type_="check",
    )
    op.drop_column("run_groups", "max_spend_per_run_usd")

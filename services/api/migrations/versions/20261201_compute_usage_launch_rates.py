"""Store cost and charge per-second rates on compute usage attempts at launch."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f4b9c2e71a83"
down_revision: str | Sequence[str] | None = "b93fd50218ae"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add nullable Numeric micro-dollar per-second rates to compute_usage_attempts."""
    op.add_column(
        "compute_usage_attempts",
        sa.Column("cost_micros_per_second", sa.Numeric(), nullable=True),
    )
    op.add_column(
        "compute_usage_attempts",
        sa.Column("charge_micros_per_second", sa.Numeric(), nullable=True),
    )
    op.create_check_constraint(
        op.f("ck_compute_usage_attempts_cost_rate_non_negative"),
        "compute_usage_attempts",
        "cost_micros_per_second IS NULL OR cost_micros_per_second >= 0",
    )
    op.create_check_constraint(
        op.f("ck_compute_usage_attempts_charge_rate_non_negative"),
        "compute_usage_attempts",
        "charge_micros_per_second IS NULL OR charge_micros_per_second >= 0",
    )


def downgrade() -> None:
    """Remove launch-time rate columns and their non-negative checks."""
    op.drop_constraint(
        op.f("ck_compute_usage_attempts_charge_rate_non_negative"),
        "compute_usage_attempts",
        type_="check",
    )
    op.drop_constraint(
        op.f("ck_compute_usage_attempts_cost_rate_non_negative"),
        "compute_usage_attempts",
        type_="check",
    )
    op.drop_column("compute_usage_attempts", "charge_micros_per_second")
    op.drop_column("compute_usage_attempts", "cost_micros_per_second")

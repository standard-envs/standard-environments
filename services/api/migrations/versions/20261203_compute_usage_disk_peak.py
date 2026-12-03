"""Store each metered attempt's boot-disk peak, which sizes its task's next agent."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "fd5f1ad19b45"
down_revision: str | Sequence[str] | None = "d9a4c2e8b1f0"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add the nullable disk_peak_gib to compute_usage_measurements."""
    op.add_column(
        "compute_usage_measurements",
        sa.Column("disk_peak_gib", sa.Integer(), nullable=True),
    )


def downgrade() -> None:
    """Drop disk_peak_gib."""
    op.drop_column("compute_usage_measurements", "disk_peak_gib")

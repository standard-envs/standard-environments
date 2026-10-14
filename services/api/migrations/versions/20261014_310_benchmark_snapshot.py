"""Retain full private benchmark membership on partial launches."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "f6b8a02d913c"
down_revision = "e4a9c720b136"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add nullable snapshots for full benchmark membership."""
    op.add_column("run_groups", sa.Column("benchmark_snapshot", JSONB(), nullable=True))


def downgrade() -> None:
    """Remove the membership snapshot."""
    op.drop_column("run_groups", "benchmark_snapshot")

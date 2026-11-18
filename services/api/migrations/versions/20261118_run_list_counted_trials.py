"""Keep, on each stored run, its counted trials and those every reader reads, so a count
read sums them. Revision ID: 3a2668370544."""

import sqlalchemy as sa
from alembic import op

revision = "3a2668370544"
down_revision = "cfba8154769b"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add two nullable columns, a catalog change with no table rewrite; the worker's
    pass fills them from the new calculation version, and reads are live until then."""
    op.add_column("run_list_rows", sa.Column("counted_trials", sa.Integer()))
    op.add_column("run_list_rows", sa.Column("counted_trials_open", sa.Integer()))


def downgrade() -> None:
    """Drop both; the older code's pass then rewrites every row for its own shape."""
    op.drop_column("run_list_rows", "counted_trials_open")
    op.drop_column("run_list_rows", "counted_trials")

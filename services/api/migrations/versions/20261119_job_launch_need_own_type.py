"""Keep, on each run-group child's launch need, the type its agent starts on and the GPU
types it allows, so a group of the other kind of shape counts it there. Revision ID:
1e72a3f6db74."""

import sqlalchemy as sa
from alembic import op

revision = "1e72a3f6db74"
down_revision = "5d3a9e1c7b42"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add two nullable columns, a catalog change with no table rewrite. A need kept
    before them has neither and counts at the candidate's type, as before."""
    op.add_column("job_launch_needs", sa.Column("own_type", sa.Text(), nullable=True))
    op.add_column(
        "job_launch_needs", sa.Column("own_gpu_types", sa.Text(), nullable=True)
    )


def downgrade() -> None:
    """Drop the columns; the older code counts every sibling at the candidate's type."""
    op.drop_column("job_launch_needs", "own_gpu_types")
    op.drop_column("job_launch_needs", "own_type")

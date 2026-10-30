"""Record which inspector revision indexed each task's runtime facts."""

import sqlalchemy as sa
from alembic import op

revision = "d4a7c19e6b52"
down_revision = "b3f0d82c4e19"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add the nullable stamp; NULL means indexed before it existed."""
    op.add_column("tasks", sa.Column("runtime_index_revision", sa.Integer()))


def downgrade() -> None:
    """Drop the stamp; the sweep then re-inspects nothing it need not."""
    op.drop_column("tasks", "runtime_index_revision")

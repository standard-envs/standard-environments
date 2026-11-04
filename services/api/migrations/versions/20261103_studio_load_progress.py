"""Studio load progress: the follower stores each running load's progress on its row."""

import sqlalchemy as sa
from alembic import op

revision = "7c1d3e9a5b20"
down_revision = "e3b8c1f04a26"
branch_labels = None
depends_on = None


COLUMNS = (
    ("studio_load_phase", sa.Text),
    ("studio_load_bytes_loaded", sa.BigInteger),
    ("studio_load_bytes_total", sa.BigInteger),
    ("studio_load_fraction", sa.Float),
)


def upgrade() -> None:
    """Add a nullable column per Studio progress field; old rows read null, as idle."""
    for name, kind in COLUMNS:
        op.add_column("model_endpoints", sa.Column(name, kind, nullable=True))


def downgrade() -> None:
    """Drop the columns; a load in flight falls back to its process-local job."""
    for name, _ in reversed(COLUMNS):
        op.drop_column("model_endpoints", name)

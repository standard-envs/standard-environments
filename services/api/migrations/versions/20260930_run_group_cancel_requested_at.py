"""A run group remembers its cancel, so trials left to finish are never retried."""

import sqlalchemy as sa
from alembic import op

revision = "30b1c2d3e4f5"
down_revision = "20a1b2c3d4e5"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "run_groups", sa.Column("cancel_requested_at", sa.DateTime(timezone=True))
    )


def downgrade() -> None:
    op.drop_column("run_groups", "cancel_requested_at")

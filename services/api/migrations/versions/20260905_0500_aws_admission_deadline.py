"""Retain one acquisition window across worker ticks for the initial AWS group."""

import sqlalchemy as sa
from alembic import op

revision = "a5b4c3d2e105"
down_revision = "a5b4c3d2e104"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "run_groups", sa.Column("aws_admission_deadline", sa.DateTime(timezone=True))
    )


def downgrade() -> None:
    op.drop_column("run_groups", "aws_admission_deadline")

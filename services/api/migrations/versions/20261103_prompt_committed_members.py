"""Key a workspace's cached committed overlay on the members it was built from."""

import sqlalchemy as sa
from alembic import op

revision = "7b3f9d1c4a60"
down_revision = "5d1c0e7a9b42"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add the digest column; a row written before it is stale and rebuilds once."""
    op.add_column(
        "prompt_workspaces", sa.Column("committed_members", sa.Text(), nullable=True)
    )


def downgrade() -> None:
    """Drop the digest column; the cached overlays themselves are untouched."""
    op.drop_column("prompt_workspaces", "committed_members")

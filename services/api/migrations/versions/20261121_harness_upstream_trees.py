"""Store each upstream commit's file sizes, so a later listing reads them, not GitHub.
Revision ID: 2cc8639a795f."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "2cc8639a795f"
down_revision = "8c2f7a19d0e3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create the empty table; each commit's row is written on its first listing."""
    op.create_table(
        "harness_upstream_trees",
        sa.Column("repo", sa.Text(), nullable=False),
        sa.Column("revision", sa.Text(), nullable=False),
        sa.Column("sizes", JSONB(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint(
            "repo", "revision", name=op.f("pk_harness_upstream_trees")
        ),
    )


def downgrade() -> None:
    """Drop the table; the older code holds up to 64 commits' trees in each API process
    and downloads a commit again after a restart or once that process evicts it."""
    op.drop_table("harness_upstream_trees")

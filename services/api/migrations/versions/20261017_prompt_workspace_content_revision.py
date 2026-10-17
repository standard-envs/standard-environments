"""Retain prompt edit revisions after a draft file is removed."""

import sqlalchemy as sa
from alembic import op

revision = "d58b9e4c2a71"
down_revision = "c4d2f8a17e05"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Keep a workspace revision independent of its current draft rows."""
    op.add_column(
        "prompt_workspaces",
        sa.Column(
            "content_revision",
            sa.BigInteger(),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )


def downgrade() -> None:
    """Remove the content revision while retaining workspace drafts."""
    op.drop_column("prompt_workspaces", "content_revision")

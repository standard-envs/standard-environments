"""Store the deployment harness catalog. Revision ID: f470a6c9d2e1."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "f470a6c9d2e1"
down_revision = "3d4d76e7d34b"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create the singleton table; the release of this image supplies its row."""
    op.create_table(
        "harness_catalog",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("digest", sa.Text(), nullable=False),
        sa.Column("catalog", JSONB, nullable=False),
    )


def downgrade() -> None:
    """Drop the deployment's reproducible catalog."""
    op.drop_table("harness_catalog")

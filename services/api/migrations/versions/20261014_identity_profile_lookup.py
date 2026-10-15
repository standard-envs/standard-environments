"""Bound profile recovery retries per external identity."""

import sqlalchemy as sa
from alembic import op

revision = "b38ca917f052"
down_revision = "e4a9c720b136"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Allow existing identities to recover once before applying a cooldown."""
    op.add_column(
        "identities", sa.Column("profile_lookup_at", sa.DateTime(timezone=True)),
    )


def downgrade() -> None:
    """Remove the recovery retry timestamp."""
    op.drop_column("identities", "profile_lookup_at")

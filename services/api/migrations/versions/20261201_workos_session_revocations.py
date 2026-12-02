"""Store revoked WorkOS sessions and their independent event cursor."""

import sqlalchemy as sa
from alembic import op

revision = "b93fd50218ae"
down_revision = "e5b8c2a7d419"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create the revocation and event cursor tables."""
    op.create_table(
        "session_revocations",
        sa.Column("provider", sa.Text(), primary_key=True),
        sa.Column("session_id", sa.Text(), primary_key=True),
    )
    op.create_table(
        "session_revocation_cursors",
        sa.Column("provider", sa.Text(), primary_key=True),
        sa.Column("event_id", sa.Text(), nullable=False),
    )


def downgrade() -> None:
    """Drop the revocation and event cursor tables."""
    op.drop_table("session_revocation_cursors")
    op.drop_table("session_revocations")

"""Record when a session revocation first enters the database."""

import sqlalchemy as sa
from alembic import op

revision = "a9d6e3c7b205"
down_revision = "d8a5f2c91e47"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add the recording time; existing revocations receive migration time."""
    op.add_column(
        "session_revocations",
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
    )


def downgrade() -> None:
    """Remove the timestamp without deleting any revocations."""
    op.drop_column("session_revocations", "created_at")

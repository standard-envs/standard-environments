"""Audit each API key create and revoke (self-service keys, TM-01)."""

import sqlalchemy as sa
from alembic import op

revision = "5b8e2c71d4a9"
down_revision = "a7d2c9e4b1f3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create `api_key_events`."""
    op.create_table(
        "api_key_events",
        sa.Column("event_id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("prefix", sa.Text(), nullable=False),
        sa.Column(
            "user_id",
            sa.Text(),
            sa.ForeignKey("users.user_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("action", sa.Text(), nullable=False),
        sa.Column("actor", sa.Text(), nullable=False),
        sa.Column(
            "at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint("action IN ('created', 'revoked')", name="action"),
        sa.CheckConstraint("actor IN ('owner', 'operator')", name="actor"),
    )
    op.create_index("ix_api_key_events_prefix", "api_key_events", ["prefix"])
    op.create_index("ix_api_key_events_user_id", "api_key_events", ["user_id"])


def downgrade() -> None:
    """Drop `api_key_events`."""
    op.drop_table("api_key_events")

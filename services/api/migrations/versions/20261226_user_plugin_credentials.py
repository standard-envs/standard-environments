"""Store owner service choices for plugin slots (STA-1664).

Revision ID: 8e6f3c1b9d42. Revises: e7c4b2a9d108."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "8e6f3c1b9d42"
down_revision: str | None = "e7c4b2a9d108"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add the empty choices table and index that supports vault deletion."""
    op.create_table(
        "user_plugin_credentials",
        sa.Column(
            "user_id",
            sa.Text(),
            sa.ForeignKey("users.user_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("plugin", sa.Text(), primary_key=True),
        sa.Column("slot", sa.Text(), primary_key=True),
        sa.Column(
            "credential_id",
            sa.Uuid(),
            sa.ForeignKey("user_credentials.credential_id", ondelete="SET NULL"),
        ),
    )
    op.create_index(
        "ix_user_plugin_credentials_credential_id",
        "user_plugin_credentials",
        ["credential_id"],
    )


def downgrade() -> None:
    """Drop the choices and let the older app republish the Workflow refinement card."""
    op.drop_table("user_plugin_credentials")
    # bounded: removes one derived card by its primary key.
    op.execute("DELETE FROM plugin_cards WHERE plugin = 'workflow-refinement'")

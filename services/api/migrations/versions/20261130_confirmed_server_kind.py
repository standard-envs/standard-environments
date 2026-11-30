"""Remember the last server kind a detector positively identified, so a generic
read between two kinds is never judged as a swap.
Revision ID: e1b6d3a9c704. Revises: f4b8d2e6a371."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "e1b6d3a9c704"
down_revision = "f4b8d2e6a371"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add the column, backfilled from every stored kind a detector identified."""
    op.add_column(
        "model_endpoints",
        sa.Column(
            "confirmed_server_kind",
            postgresql.ENUM(name="server_kind", create_type=False),
        ),
    )
    op.execute(
        "UPDATE model_endpoints SET confirmed_server_kind = server_kind "
        "WHERE server_kind IS NOT NULL AND server_kind <> 'openai_compatible'"
    )


def downgrade() -> None:
    """Drop the column, returning to the code that judged swaps from `server_kind`."""
    op.drop_column("model_endpoints", "confirmed_server_kind")

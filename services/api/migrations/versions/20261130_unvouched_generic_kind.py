"""Mark endpoints stored as generic before kinds were confirmed, so their first
identification is judged a change from an unknown server.

Revision ID: c4a7e2d9b136. Revises: e1b6d3a9c704."""

from alembic import op

revision = "c4a7e2d9b136"
down_revision = "e1b6d3a9c704"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Confirm `openai_compatible` on every unconfirmed row last stored as generic."""
    op.execute(
        "UPDATE model_endpoints SET confirmed_server_kind = 'openai_compatible' "
        "WHERE confirmed_server_kind IS NULL AND server_kind = 'openai_compatible'"
    )


def downgrade() -> None:
    """Clear the mark, returning those rows to unconfirmed."""
    op.execute(
        "UPDATE model_endpoints SET confirmed_server_kind = NULL "
        "WHERE confirmed_server_kind = 'openai_compatible'"
    )

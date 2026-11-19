"""Store each public provider model list as one row, so no process holds it.
Revision ID: 9b4d2f7a1c36."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "9b4d2f7a1c36"
down_revision = "4b7d2e8f1c3a"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add the empty table; the worker's start pass and hourly row fill it."""
    op.create_table(
        "platform_catalogs",
        sa.Column("provider_id", sa.Text(), primary_key=True),
        sa.Column("endpoint", sa.Text(), nullable=False),
        sa.Column("models", JSONB(), nullable=False),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "length(provider_id) BETWEEN 1 AND 100", name="provider_bounded"
        ),
        sa.CheckConstraint("jsonb_typeof(models) = 'array'", name="models_is_array"),
    )


def downgrade() -> None:
    """Drop the table; the older code fetches each list into its own memory."""
    op.drop_table("platform_catalogs")

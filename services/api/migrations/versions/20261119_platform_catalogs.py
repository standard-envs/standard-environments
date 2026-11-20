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
    """Add the empty table; the worker's start pass and the admin Refresh fill it."""
    # Review (a live read while the table is empty) does not hold: that keeps the list
    # in process memory (Code rule 13); the start pass fills each row at deploy, and a
    # display read answers unavailable until it has.
    op.create_table(
        "platform_catalogs",
        sa.Column("provider_id", sa.Text(), primary_key=True),
        sa.Column("endpoint", sa.Text(), nullable=False),
        sa.Column("models", JSONB(), nullable=False),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("length(provider_id) > 0", name="provider_present"),
        sa.CheckConstraint("jsonb_typeof(models) = 'array'", name="models_is_array"),
    )


def downgrade() -> None:
    """Drop the table; the older code fetches each list into its own memory."""
    op.drop_table("platform_catalogs")

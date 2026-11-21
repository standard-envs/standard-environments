"""Scope gateway model lists by their gateway's management URL.

Revision ID: b4e7a20c9d31.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "b4e7a20c9d31"
down_revision = "2cc8639a795f"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add isolated rows without disrupting the old provider-only writer."""
    # Review (backfill the old row) does not hold: it has no gateway identity.
    # The worker start pass or admin refresh fills the scoped row instead.
    op.create_table(
        "gateway_platform_catalogs",
        sa.Column("gateway_id", sa.Text(), primary_key=True),
        sa.Column("provider_id", sa.Text(), primary_key=True),
        sa.Column("models", JSONB(), nullable=False),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("length(gateway_id) > 0", name="gateway_present"),
        sa.CheckConstraint("length(provider_id) > 0", name="provider_present"),
        sa.CheckConstraint("jsonb_typeof(models) = 'array'", name="models_is_array"),
    )


def downgrade() -> None:
    """Drop the separately regenerable gateway snapshots."""
    op.drop_table("gateway_platform_catalogs")

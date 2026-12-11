"""Store the harness catalog for Zero. Revision ID: dc9fc99339b8."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "dc9fc99339b8"
down_revision = "e4c81b9a2f07"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add the catalog table; the API fills it at its next start."""
    op.create_table(
        "harness_catalog",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("item", JSONB, nullable=False),
        sa.Column("original_unavailable", sa.Text()),
        sa.Column("adapter_unavailable", sa.Text()),
        sa.Column("digest", sa.Text(), nullable=False),
    )


def downgrade() -> None:
    """Drop the stored catalog; REST builds it from installed code either way."""
    op.drop_table("harness_catalog")

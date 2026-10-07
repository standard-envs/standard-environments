"""Persist the requested Studio configuration independently of observed facts."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "f8b52da03c69"
down_revision = "e7a41c9d2b58"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Remember explicit load settings across refreshes and worker reloads."""
    op.add_column(
        "endpoint_models", sa.Column("requested_load_options", JSONB(), nullable=True)
    )


def downgrade() -> None:
    """Remove saved preferences without changing observed model facts."""
    op.drop_column("endpoint_models", "requested_load_options")

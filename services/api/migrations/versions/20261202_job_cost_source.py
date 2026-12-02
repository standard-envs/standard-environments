"""A job records where its `cost_usd` came from, as its trials already do.
Revision ID: 3c7f1a9d5e24."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "3c7f1a9d5e24"
down_revision = "9aed92c3ee1c"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add the job's cost source, left NULL on existing rows so they count as before."""
    op.add_column(
        "jobs",
        sa.Column(
            "cost_measurement_source",
            postgresql.ENUM(name="cost_measurement_source", create_type=False),
        ),
    )


def downgrade() -> None:
    """Drop the job's cost source; the shared enum type stays for its other tables."""
    op.drop_column("jobs", "cost_measurement_source")

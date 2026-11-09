"""The effort levels each configuration's runs logged, for display."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY

revision = "b6d3f91c8e47"
down_revision = "e8b4d17f3a26"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create the table, one row per configuration digest with a logged level."""
    op.create_table(
        "configuration_observed_efforts",
        sa.Column("config_digest", sa.Text(), nullable=False),
        sa.Column("efforts", ARRAY(sa.Text()), nullable=False),
        sa.CheckConstraint(
            "config_digest IS NULL OR config_digest ~ '^sha256:[a-f0-9]{64}$'",
            name="config_digest_format",
        ),
        sa.CheckConstraint("cardinality(efforts) > 0", name="efforts_present"),
        sa.PrimaryKeyConstraint(
            "config_digest", name="pk_configuration_observed_efforts"
        ),
    )


def downgrade() -> None:
    """Drop the table: every display reads the shared default again."""
    op.drop_table("configuration_observed_efforts")

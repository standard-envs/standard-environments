"""Name the task families a failed campaign follow was given, so its ask can follow
them again."""

import sqlalchemy as sa
from alembic import op

revision = "c3a9e4f1b726"
down_revision = "f6d09b4e8c21"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add the families as parallel org and name arrays; an existing ask has none."""
    for name in ("family_orgs", "family_names"):
        op.add_column(
            "campaign_follow_asks",
            sa.Column(name, sa.ARRAY(sa.Text()), nullable=False, server_default="{}"),
        )


def downgrade() -> None:
    """Drop the family arrays."""
    for name in ("family_names", "family_orgs"):
        op.drop_column("campaign_follow_asks", name)

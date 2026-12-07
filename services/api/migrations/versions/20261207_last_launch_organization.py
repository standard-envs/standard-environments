"""Add `account_profile_rows.last_launch_organization_id`, the last chosen payer."""

import sqlalchemy as sa
from alembic import op

revision = "9cd2a4aad8f9"
down_revision = "e8b3f6a1d947"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add the column, null for every account until it names an organization."""
    op.add_column(
        "account_profile_rows",
        sa.Column(
            "last_launch_organization_id",
            sa.Uuid(),
            sa.ForeignKey(
                "organizations.organization_id",
                name="fk_account_profile_rows_last_launch_organization",
                ondelete="SET NULL",
            ),
            nullable=True,
        ),
    )


def downgrade() -> None:
    """Drop the column and its foreign key."""
    op.drop_column("account_profile_rows", "last_launch_organization_id")

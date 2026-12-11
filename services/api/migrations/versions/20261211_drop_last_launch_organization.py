"""Drop `account_profile_rows.last_launch_organization_id`, unused since STA-598."""

import sqlalchemy as sa
from alembic import op

revision = "d3e0b6d02a41"
down_revision = "d9a5b3f82c14"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Drop the column; its foreign key goes with it."""
    op.drop_column("account_profile_rows", "last_launch_organization_id")


def downgrade() -> None:
    """Add the column back empty, as `20261207_last_launch_organization` made it."""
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

"""Store the fork policy's checked organization on a new fork draft."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c8e4f2a1b7d9"
down_revision: str | Sequence[str] | None = "1082a1b2c3d4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add the nullable checked organization column and its foreign key."""
    op.add_column(
        "task_drafts",
        sa.Column(
            "organization_id",
            sa.Uuid(),
            sa.ForeignKey(
                "organizations.organization_id",
                name=op.f("fk_task_drafts_organization_id"),
                ondelete="RESTRICT",
            ),
            nullable=True,
        ),
    )


def downgrade() -> None:
    """Drop the fork draft's checked organization column."""
    op.drop_column("task_drafts", "organization_id")

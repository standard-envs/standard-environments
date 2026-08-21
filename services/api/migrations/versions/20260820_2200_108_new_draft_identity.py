"""108: reserve one new-task draft identity per contributor.

Revision ID: 108b1c2d3e4f
Revises: 108a1b2c3d4e
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "108b1c2d3e4f"
down_revision: str | None = "108a1b2c3d4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index(
        "uq_task_drafts_new_identity",
        "task_drafts",
        ["contributor_id", "org", "name"],
        unique=True,
        postgresql_where=sa.text("base_task_id IS NULL"),
    )


def downgrade() -> None:
    op.drop_index("uq_task_drafts_new_identity", table_name="task_drafts")

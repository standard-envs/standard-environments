"""Proposals name their kind, so a chat can store a benchmark list.

Revision ID: 6d2f0b8e41c3
Revises: a93e6b1f2c07
Create Date: 2026-10-31
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "6d2f0b8e41c3"
down_revision: str | Sequence[str] | None = "a93e6b1f2c07"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Every existing proposal is a prompt change."""
    op.add_column(
        "task_qa_proposals",
        sa.Column("kind", sa.Text(), nullable=False, server_default="prompt"),
    )


def downgrade() -> None:
    """Drop the column; a stored list has no reader without it."""
    op.execute("DELETE FROM task_qa_proposals WHERE kind <> 'prompt'")
    op.drop_column("task_qa_proposals", "kind")

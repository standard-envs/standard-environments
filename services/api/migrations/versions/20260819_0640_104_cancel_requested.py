"""104: persist cancellation intent across worker recovery.

Revision ID: 104a1b2c3d4e
Revises: 021a1b2c3d4e

The temporary parent is the current local head. PR 9/ticket 110 owns the next
shared head; integration must rebase this revision onto ``110a1b2c3d4e``
before PR 10 is updated.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "104a1b2c3d4e"
down_revision: str | None = "021a1b2c3d4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "job_submissions",
        sa.Column("cancel_requested_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("job_submissions", "cancel_requested_at")

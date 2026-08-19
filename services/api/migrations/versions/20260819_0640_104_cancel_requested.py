"""104: persist cancellation intent across worker recovery.

Revision ID: 104a1b2c3d4e
Revises: 110a1b2c3d4e
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "104a1b2c3d4e"
down_revision: str | None = "110a1b2c3d4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "job_submissions",
        sa.Column("cancel_requested_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "job_submissions",
        sa.Column("cancellation_started_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "job_submissions",
        sa.Column(
            "terminalization_attempts",
            sa.Integer(),
            server_default="0",
            nullable=False,
        ),
    )


def downgrade() -> None:
    op.drop_column("job_submissions", "terminalization_attempts")
    op.drop_column("job_submissions", "cancellation_started_at")
    op.drop_column("job_submissions", "cancel_requested_at")

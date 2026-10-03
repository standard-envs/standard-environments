"""SN-U10: a remote runner's per-job handle, kept as a row instead of a VM file.
Revision ID: 4c9e6a3b7d2f. Revises: 3b8d5f2a6c1e."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "4c9e6a3b7d2f"
down_revision: str | None = "3b8d5f2a6c1e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create the table; a handle still on a VM disk is copied in on first read."""
    op.create_table(
        "runner_handles",
        # No foreign key: the worker holds the job row FOR UPDATE while the
        # runner saves this row, and an FK check would wait on that lock.
        sa.Column("job_id", sa.Uuid(), primary_key=True),
        sa.Column("provider", sa.Text(), nullable=False),
        sa.Column("handle", sa.Text(), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
    )


def downgrade() -> None:
    """Drop the table; older code rehydrates a running job from its row's
    `external_ref`, which the worker records after every submit."""
    op.drop_table("runner_handles")

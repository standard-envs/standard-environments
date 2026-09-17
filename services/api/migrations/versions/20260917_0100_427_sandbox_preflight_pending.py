"""Defer a gcpbatch job's registry liveness probe to the worker (427)."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "427a1b2c3d4e"
down_revision: str | Sequence[str] | None = "2a95a45b90ec"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "job_submissions",
        sa.Column("sandbox_preflight_pending_at", sa.DateTime(timezone=True)),
    )
    op.add_column(
        "job_submissions",
        sa.Column("sandbox_preflight_deadline_at", sa.DateTime(timezone=True)),
    )


def downgrade() -> None:
    op.drop_column("job_submissions", "sandbox_preflight_deadline_at")
    op.drop_column("job_submissions", "sandbox_preflight_pending_at")

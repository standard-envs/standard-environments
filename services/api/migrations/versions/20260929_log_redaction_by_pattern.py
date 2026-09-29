"""job_submissions.log_redaction_by_pattern: the run kept no per-run key copy and is
scrubbed on read. Revision ID: 184c1d2e3f40. Revises: 1c2a3b4d5e6f."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "184c1d2e3f40"
down_revision: str | None = "1c2a3b4d5e6f"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "job_submissions",
        sa.Column(
            "log_redaction_by_pattern",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )


def downgrade() -> None:
    op.drop_column("job_submissions", "log_redaction_by_pattern")

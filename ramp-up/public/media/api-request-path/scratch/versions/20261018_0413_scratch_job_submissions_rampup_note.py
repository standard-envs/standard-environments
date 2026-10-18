"""scratch: job_submissions.rampup_note

Revision ID: c0ffee000001
Revises: b7e1a6c93f20
Create Date: 2026-10-18 04:13:04.139711+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c0ffee000001"
down_revision: str | None = "b7e1a6c93f20"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add a nullable free-text note to every job (scratch demo only)."""
    op.add_column("job_submissions", sa.Column("rampup_note", sa.Text(), nullable=True))


def downgrade() -> None:
    """Drop the scratch note column."""
    op.drop_column("job_submissions", "rampup_note")

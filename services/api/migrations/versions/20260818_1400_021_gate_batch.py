"""021: require explicit authorization before gate oracle chaining.

Revision ID: 021a1b2c3d4e
Revises: 016a1b2c3d4e
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "021a1b2c3d4e"
down_revision: str | None = "016a1b2c3d4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "validity_gate_runs",
        sa.Column(
            "oracle_authorized",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )
    # Before this column existed every accepted active gate ladder implicitly
    # authorized its clean nop to chain. Preserve that already-accepted
    # contract; only historical terminal rows and all future omitted values
    # take the fail-closed false default.
    op.execute(
        "UPDATE validity_gate_runs AS run "
        "SET oracle_authorized = true "
        "FROM job_submissions AS job "
        "WHERE job.job_id = run.job_id "
        "AND job.status IN ('pending'::run_status, 'running'::run_status)"
    )


def downgrade() -> None:
    op.drop_column("validity_gate_runs", "oracle_authorized")

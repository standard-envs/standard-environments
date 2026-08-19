"""104: retry terminal processing without relaunching or re-chaining paid work.

Revision ID: 104c1d2e3f4a
Revises: 104b1c2d3e4f
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "104c1d2e3f4a"
down_revision: str | None = "104b1c2d3e4f"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    run_status = postgresql.ENUM(
        "pending",
        "running",
        "succeeded",
        "failed",
        "cancelled",
        name="run_status",
        create_type=False,
    )
    op.add_column(
        "job_submissions", sa.Column("terminal_status", run_status, nullable=True)
    )
    op.add_column(
        "job_submissions", sa.Column("terminal_error", sa.Text(), nullable=True)
    )
    op.create_check_constraint(
        "terminal_status_is_terminal",
        "job_submissions",
        "terminal_status IS NULL OR terminal_status IN "
        "('succeeded'::run_status, 'failed'::run_status, 'cancelled'::run_status)",
    )
    op.add_column(
        "validity_gate_runs",
        sa.Column("predecessor_job_id", sa.Uuid(), nullable=True),
    )
    op.create_foreign_key(
        op.f("fk_validity_gate_runs_predecessor_job_id"),
        "validity_gate_runs",
        "job_submissions",
        ["predecessor_job_id"],
        ["job_id"],
        ondelete="RESTRICT",
    )
    op.create_unique_constraint(
        op.f("uq_validity_gate_runs_predecessor_job_id"),
        "validity_gate_runs",
        ["predecessor_job_id"],
    )


def downgrade() -> None:
    op.drop_constraint(
        op.f("uq_validity_gate_runs_predecessor_job_id"),
        "validity_gate_runs",
        type_="unique",
    )
    op.drop_constraint(
        op.f("fk_validity_gate_runs_predecessor_job_id"),
        "validity_gate_runs",
        type_="foreignkey",
    )
    op.drop_column("validity_gate_runs", "predecessor_job_id")
    op.drop_constraint(
        "terminal_status_is_terminal",
        "job_submissions",
        type_="check",
    )
    op.drop_column("job_submissions", "terminal_error")
    op.drop_column("job_submissions", "terminal_status")

"""record which job is gating which task

SPEC 3.4, 8.7. Ticket 010 runs the validity gate server-side, and a gate run is
a normal `job_submissions` row claimed by a normal worker. That row has no task,
and it should not: a lab's job runs thousands of tasks, so a `task_id` column on
the queue would be NULL for the common case and wrong for the rest. A gate run
is the special case -- exactly one task, by construction -- so the association
gets its own narrow table.

**Why not recover it from the trials.** `trials.task_id` is already resolved from
each trial's lock digest, so any run that produced trials is attributable for
free, and for the happy path this table is redundant. It is not redundant for the
case the gate exists to catch: when the harness dies before a trial exists there
are no trials to read, and that is exactly when a `gate_error` has to be written
against the task (SPEC 8.4b, R9). A void that cannot be attributed is a void that
cannot be recorded, which would leave the taxonomy 009 built unreachable from the
only writer that can populate it.

**Why `digest` is copied rather than joined.** It pins what the run was aimed at.
Editing a task writes a new row with a new `task_id`, so a stale gate result
cannot cross versions -- but a re-gate racing an edit can still land against the
row it targeted. The writer compares this value with the task's current digest
and refuses on a mismatch, turning a silent wrong answer into a visible one.

**No columns on `validity_gate_results`.** 009 added every one this ticket
writes, and `task_id` is already that table's primary key, so "re-gating an
unchanged digest updates the existing row" is a structural property rather than
work. This migration adds nothing there.

Revision ID: 010a1b2c3d4e
Revises: 017a1b2c3d4e
Create Date: 2026-08-18 02:00:00.000000+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "010a1b2c3d4e"
down_revision: str | None = "017a1b2c3d4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "validity_gate_runs",
        sa.Column("job_id", sa.Uuid(), nullable=False),
        sa.Column("task_id", sa.Uuid(), nullable=False),
        sa.Column("digest", sa.Text(), nullable=False),
        sa.Column(
            "requested_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "digest IS NULL OR digest ~ '^sha256:[a-f0-9]{64}$'",
            name=op.f("ck_validity_gate_runs_digest_format"),
        ),
        sa.ForeignKeyConstraint(
            ["job_id"],
            ["job_submissions.job_id"],
            name=op.f("fk_validity_gate_runs_job_id"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["task_id"],
            ["tasks.task_id"],
            name=op.f("fk_validity_gate_runs_task_id"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("job_id", name=op.f("pk_validity_gate_runs")),
    )
    op.create_index(
        op.f("ix_validity_gate_runs_task_id"),
        "validity_gate_runs",
        ["task_id"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_validity_gate_runs_task_id"), table_name="validity_gate_runs")
    op.drop_table("validity_gate_runs")

"""135: the check rung (Harbor analyze phase a) for immutable tasks.

Revision ID: 135a1b2c3d4e
Revises: 128a1b2c3d4e

`draft_quality_check_runs` was born draft-only, so `revision_id` was NOT NULL
and there was nowhere to record that a *task's* check ran. That is the only
reason `quality_check_passed` was unreachable on `validity_gate_results` and
therefore why `GateOutcome.PASSING` could not happen for a task at all.

Widening the existing table rather than adding a task-shaped twin is deliberate:
every reader that dispatches on "is this job a quality child" does so by
`job_id` (the worker's non-Task-resolving carve-out, `prepare_gate_run`,
`ingest_trial_result`'s replay guard), and a second table would have had to be
threaded through each of them by hand -- four more places to forget.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "135a1b2c3d4e"
down_revision: str | None = "128a1b2c3d4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "draft_quality_check_runs", sa.Column("task_id", sa.Uuid(), nullable=True)
    )
    op.alter_column(
        "draft_quality_check_runs",
        "revision_id",
        existing_type=sa.Uuid(),
        nullable=True,
    )
    op.create_index(
        "ix_draft_quality_check_runs_task_id",
        "draft_quality_check_runs",
        ["task_id"],
    )
    # Exactly one subject, never both and never neither -- the same invariant
    # `validity_gate_runs` states for the nop/oracle rungs.
    op.create_check_constraint(
        op.f("ck_draft_quality_check_runs_exactly_one_quality_subject"),
        "draft_quality_check_runs",
        "num_nonnulls(task_id, revision_id) = 1",
    )
    # RESTRICT: a sealed check run is evidence, and the append-only trigger
    # refuses the DELETE a cascade would issue.
    op.create_foreign_key(
        "fk_draft_quality_runs_task_digest",
        "draft_quality_check_runs",
        "tasks",
        ["task_id", "digest"],
        ["task_id", "digest"],
        ondelete="RESTRICT",
    )
    op.create_foreign_key(
        "fk_draft_quality_runs_history_task",
        "draft_quality_check_runs",
        "gate_history",
        ["evidence_history_id", "task_id"],
        ["history_id", "task_id"],
        ondelete="RESTRICT",
    )


def downgrade() -> None:
    op.execute(
        """
        DO $$ BEGIN
          IF EXISTS (
            SELECT 1 FROM draft_quality_check_runs WHERE task_id IS NOT NULL
          ) THEN
            RAISE EXCEPTION 'cannot downgrade: durable task check evidence exists';
          END IF;
        END $$;
        """
    )
    op.drop_constraint(
        "fk_draft_quality_runs_history_task",
        "draft_quality_check_runs",
        type_="foreignkey",
    )
    op.drop_constraint(
        "fk_draft_quality_runs_task_digest",
        "draft_quality_check_runs",
        type_="foreignkey",
    )
    op.drop_constraint(
        op.f("ck_draft_quality_check_runs_exactly_one_quality_subject"),
        "draft_quality_check_runs",
        type_="check",
    )
    op.drop_index(
        "ix_draft_quality_check_runs_task_id",
        table_name="draft_quality_check_runs",
    )
    op.alter_column(
        "draft_quality_check_runs",
        "revision_id",
        existing_type=sa.Uuid(),
        nullable=False,
    )
    op.drop_column("draft_quality_check_runs", "task_id")

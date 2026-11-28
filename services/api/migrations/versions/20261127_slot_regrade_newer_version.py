"""A slot's regrade may grade a newer version of its task, so an execution's job need
not run the slot's own version. Revision ID: b4d81f3c6e27. Revises: e63b5d8c41a9."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b4d81f3c6e27"
down_revision: str | None = "e63b5d8c41a9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "run_group_attempt_executions"
_PINNED = "fk_run_group_attempt_executions_job_id_task_id"
_JOB = "fk_run_group_attempt_executions_job_id"
#: The `job_submissions` columns the group summary ask watched before this revision,
#: copied from `c17a6f4b92de`, which a migration may not import.
_ASKED_BEFORE = (
    "status",
    "terminal_status",
    "last_error",
    "environment",
    "external_ref",
    "wait_reason",
    "harbor_job_config",
    "credential_source",
    "source_agent_job_id",
    "retry_of_trial_id",
    "grading_purpose",
    "submitted_at",
    "purged_at",
    "output_dir",
    "retained_output_ref",
    "submitted_by",
)
#: The registry's `job_submissions` columns from this revision on, read by its tests:
#: a group row now lists the task its job ran, which deleting that version clears.
ASK_COLUMNS = {"job_submissions": (*_ASKED_BEFORE, "task_id")}


def _exists(name: str) -> bool:
    """Whether the key *name* is on the table: an upgrade rerun after a failed VALIDATE
    finds the autocommitted swap already made."""
    query = sa.text(
        "SELECT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = :name "
        f"AND conrelid = '{_TABLE}'::regclass)"
    )
    return bool(op.get_bind().scalar(query, {"name": name}))


def _ask_on(columns: Sequence[str]) -> None:
    """Fire the `job_submissions` update ask when any of *columns* moves; replacing
    the trigger blocks writes, not reads, until the commit."""
    old = ", ".join(f"OLD.{column}" for column in columns)
    new = ", ".join(f"NEW.{column}" for column in columns)
    op.execute(
        f"""CREATE OR REPLACE TRIGGER run_group_ask_update AFTER UPDATE
            ON job_submissions FOR EACH ROW WHEN (({old}) IS DISTINCT FROM ({new}))
            EXECUTE FUNCTION run_group_ask_update_job_submissions()"""
    )


def upgrade() -> None:
    """Tie each execution to its job alone; the execution keeps the slot's task id."""
    if not _exists(_JOB):
        op.create_foreign_key(
            _JOB,
            _TABLE,
            "job_submissions",
            ["job_id"],
            ["job_id"],
            ondelete="RESTRICT",
            postgresql_not_valid=True,
        )
    op.execute(f"ALTER TABLE {_TABLE} DROP CONSTRAINT IF EXISTS {_PINNED}")
    # The NOT VALID add's lock ends at this commit; the scan then blocks no writes.
    with op.get_context().autocommit_block():
        op.execute(f"ALTER TABLE {_TABLE} VALIDATE CONSTRAINT {_JOB}")
    # Review finding shown invalid: a task cleared before this line leaves no stale row.
    # Only code starting after this migration writes `job_task_id`, and worker start
    # asks for every row of another shape (`run_group_summaries.ask_for_stale_rows`).
    _ask_on(ASK_COLUMNS["job_submissions"])


def downgrade() -> None:
    """Pin each execution's job to the slot's version again; fails once a slot holds a
    newer version's regrade."""
    op.create_foreign_key(
        _PINNED,
        _TABLE,
        "job_submissions",
        ["job_id", "task_id"],
        ["job_id", "task_id"],
        ondelete="RESTRICT",
    )
    op.drop_constraint(_JOB, _TABLE, type_="foreignkey")
    _ask_on(_ASKED_BEFORE)

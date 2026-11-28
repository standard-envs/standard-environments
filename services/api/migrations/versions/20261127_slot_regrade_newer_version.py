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


def _exists(name: str) -> bool:
    """Whether the key *name* is on the table: an upgrade rerun after a failed VALIDATE
    finds the autocommitted swap already made."""
    query = sa.text(
        "SELECT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = :name "
        f"AND conrelid = '{_TABLE}'::regclass)"
    )
    return bool(op.get_bind().scalar(query, {"name": name}))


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

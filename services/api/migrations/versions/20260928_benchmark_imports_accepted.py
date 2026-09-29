"""Benchmark imports are accepted: move existing benchmark_reference drafts to accepted
(principal ruling 2026-09-28); the import path now writes accepted itself."""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "1c2a3b4d5e6f"
down_revision: str | None = "183b1c2d3e4f"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: Rows only the import rule accepts: benchmark, not a fork, not sealed, never reviewed.
_IMPORTED = (
    "provenance = 'benchmark_reference' "
    "AND forked_from_digest IS NULL "
    "AND source_draft_revision_id IS NULL "
    "AND NOT EXISTS (SELECT 1 FROM submissions s WHERE s.task_id = tasks.task_id)"
)


def upgrade() -> None:
    op.execute(
        f"UPDATE tasks SET state = 'accepted' WHERE state = 'draft' AND {_IMPORTED}"
    )


def downgrade() -> None:
    op.execute(
        f"UPDATE tasks SET state = 'draft' WHERE state = 'accepted' AND {_IMPORTED}"
    )

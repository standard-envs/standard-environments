"""Every version of a fork holds its lineage: fill the versions a push left without it
and queue their families, so stored grades take the original's reward row.
Revision ID: b3e8f17a4d26."""

from alembic import op

revision = "b3e8f17a4d26"
down_revision = "6d2f0b8e41c3"
branch_labels = None
depends_on = None

# Review (#1338), 2026-10-31: no line holds two fork digests or has lost its first
# version (269 lines), and nothing was forked from a filled row (0 tasks, 0 drafts), so
# any match is every match and only these families change. One author pushed all 7,
# and none is pushing while this release runs.
FILL_AND_QUEUE = (
    "WITH filled AS (UPDATE tasks t SET forked_from_digest = f.forked_from_digest"
    " FROM tasks f WHERE f.org = t.org AND f.name = t.name AND f.version < t.version"
    " AND f.forked_from_digest IS NOT NULL AND t.forked_from_digest IS NULL"
    " RETURNING t.org, t.name)"
    " INSERT INTO score_refresh_queue(task_org, task_name)"
    " SELECT DISTINCT org, name FROM filled"
)


def upgrade() -> None:
    """Fill the lineage past the trigger that keeps it immutable, then restore it."""
    op.execute("ALTER TABLE tasks DISABLE TRIGGER trg_tasks_source_fork_lineage")
    op.execute(FILL_AND_QUEUE)
    op.execute("ALTER TABLE tasks ENABLE TRIGGER trg_tasks_source_fork_lineage")


def downgrade() -> None:
    """Keep the lineage: earlier code reads it on a later version as a saved draft's."""

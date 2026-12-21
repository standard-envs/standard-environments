"""Let a fork owner open one version to signed-in readers."""

from collections.abc import Sequence
from pathlib import Path
from runpy import run_path

from alembic import op

revision: str = "c2ecf5e0a471"
down_revision: str = "be97a4d685c1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CHECK = "ck_tasks_public_fork_lineage"
PREVIOUS = run_path(str(Path(__file__).with_name("20261208_member_access_keys.py")))[
    "TASK_KEYS"
]
ANCHOR = "        OR EXISTS (SELECT 1 FROM task_run_returns x"
if PREVIOUS.count(ANCHOR) != 1:
    raise RuntimeError("Expected exactly one task_run_returns clause in task_key_rows")
TASK_KEYS = PREVIOUS.replace(
    ANCHOR,
    f"        OR t.visibility = 'public_fork'\n{ANCHOR}",
)


def upgrade() -> None:
    """Commit the label before use and release the add lock before validation."""
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE task_visibility ADD VALUE IF NOT EXISTS 'public_fork'")
    # bounded: replace the single task_key_rows definition without rewriting rows.
    op.execute(TASK_KEYS)
    # A retry after interrupted validation may find the unvalidated constraint.
    op.execute(f"ALTER TABLE tasks DROP CONSTRAINT IF EXISTS {CHECK}")
    op.create_check_constraint(
        op.f(CHECK),
        "tasks",
        "visibility <> 'public_fork' OR forked_from_digest IS NOT NULL",
        postgresql_not_valid=True,
    )
    with op.get_context().autocommit_block():
        op.execute(f"ALTER TABLE tasks VALIDATE CONSTRAINT {CHECK}")


def downgrade() -> None:
    """Withdraw the publication grant and retain the unused PostgreSQL label."""
    op.drop_constraint(op.f(CHECK), "tasks", type_="check")
    # bounded: only versions with the new grant, none on a repeated downgrade.
    op.execute(
        "UPDATE tasks SET visibility = 'private' WHERE visibility = 'public_fork'"
    )
    # bounded: restore the previous task_key_rows definition.
    op.execute(PREVIOUS)

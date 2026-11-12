"""The stored page flag triggers read the score queue by family, whatever the planner
believes of its size. Revision ID: 9c4e7a2d5f18."""

from pathlib import Path
from runpy import run_path

from alembic import op

revision = "9c4e7a2d5f18"
down_revision = "e7b2c9d4a1f6"
branch_labels = None
depends_on = None

#: The flag functions as 20261106 left them, and the expressions they are built from.
_PAGES = run_path(str(Path(__file__).with_name("20261106_dataset_stored_pages.py")))
_MODEL = run_path(str(Path(__file__).with_name("20261102_model_setup_boards.py")))
_FLAGS = run_path(str(Path(__file__).with_name("20261030_stored_flag_follows_mark.py")))
_TABLES = (*_MODEL["_STORED_PAGES"], _PAGES["_TABLE"])
#: A queue analysed while empty reads as one row, so a join was planned queue-first and
#: scanned it whole per board (2026-11-12); `OFFSET 0` keeps the probe one per task.
# Review (the per-task probe's cost is unmeasured) does not hold: on a copy of production
# the 7,715-trial re-key ran 20 s with these functions under production's statistics, and
# one firing costs 1.2 ms on an empty queue against 0.26 ms joined (PR body).
_BY_FAMILY = (
    "EXISTS (SELECT 1 FROM tasks t WHERE t.task_id = ANY(g.task_ids) AND EXISTS"
    " (SELECT 1 FROM score_refresh_queue q WHERE q.task_org = t.org"
    " AND q.task_name = t.name AND q.failed_at {failed} OFFSET 0))"
)
_REPLACED = {
    _FLAGS["QUEUED"]: _BY_FAMILY.format(failed="IS NULL"),
    _FLAGS["STALE"]: _BY_FAMILY.format(failed="IS NOT NULL"),
}


def _functions(by_family: bool) -> list[str]:
    """Both flag functions over every stored page table, reading the queue by family
    when *by_family*, else as 20261106 left them."""
    functions = list(_MODEL["_flag_functions"](_TABLES))
    if not by_family:
        return functions
    rewritten = functions
    for old, new in _REPLACED.items():
        rewritten = [function.replace(old, new) for function in rewritten]
    if any(after == before for after, before in zip(rewritten, functions, strict=True)):
        raise RuntimeError("a flag function no longer holds its 20261030 queue join")
    return rewritten


def upgrade() -> None:
    """Replace both flag functions with the ones that probe the queue per task."""
    for function in _functions(by_family=True):
        op.execute(function)


def downgrade() -> None:
    """Restore the functions that join the queue."""
    for function in _functions(by_family=False):
        op.execute(function)

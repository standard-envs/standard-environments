"""Drop each public dataset's whole-pool board and its judge pairing: a dataset's boards
now belong to its saved groups, which a group save or a scored trial recalculates."""

from pathlib import Path
from runpy import run_path

from alembic import op

revision = "8d2f4a6c1e37"
down_revision = "5e1b7c2d9a40"
branch_labels = None
depends_on = None


#: The boards keyed by the dataset itself, and every pairing of them.
DROP_POOL_BOARDS = (
    "DELETE FROM analyze_dataset_stats WHERE group_id = dataset_id",
    "DELETE FROM analyze_dataset_judge_stats",
)


def upgrade() -> None:
    """Delete each dataset's whole-pool board and judge pairing."""
    for statement in DROP_POOL_BOARDS:
        op.execute(statement)


def downgrade() -> None:
    """Queue every dataset's first member, so the older release's start-up pass stores
    each whole-pool board again."""
    sibling = Path(__file__).with_name("20261027_public_analyze_boards.py")
    op.execute(run_path(str(sibling))["QUEUE_FAMILIES"])

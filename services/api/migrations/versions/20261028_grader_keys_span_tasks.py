"""Queue every scored family and each dataset's first member, so the start-up pass
rewrites each stored board without grader keys no run group has on two tasks."""

from pathlib import Path
from runpy import run_path

from alembic import op

revision = "1c4cfda5fa5c"
down_revision = "e00393c4d6fd"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Queue the families `20261027_public_analyze_boards` queued, for every board."""
    sibling = Path(__file__).with_name("20261027_public_analyze_boards.py")
    op.execute(run_path(str(sibling))["QUEUE_FAMILIES"])


def downgrade() -> None:
    """Nothing to undo: a queued refresh rebuilds a board from the rows as they are."""

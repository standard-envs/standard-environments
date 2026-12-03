"""Drop the benchmark leaderboard totals for the start pass to store again, as the
builds start folding them (STA-155). Revision ID: 21667f106a41."""

from collections.abc import Sequence

from alembic import op

revision: str = "21667f106a41"
down_revision: str | Sequence[str] | None = "b459c0cfaf31"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: Rows an unmarked holder's score, unpublish, revoke, member drop or role change left
#: stale; the start pass's `backfill_task_totals` stores each rowless benchmark whole.
DROP_BENCHMARK_TOTALS = (
    "DELETE FROM leaderboard_task_totals WHERE owner_kind = 'benchmark'"
)


def upgrade() -> None:
    """Drop every benchmark row, which the start pass stores again; datasets keep
    theirs, since every holding dataset is marked and reads no benchmark access."""
    op.execute(DROP_BENCHMARK_TOTALS)


def downgrade() -> None:
    """Nothing to restore: the older code folds no totals, and its start pass stores
    the dropped rows again too."""

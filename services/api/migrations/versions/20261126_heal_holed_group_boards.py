"""Give every saved benchmark group the board row the drain would insert, so a drain
never inserts one. Revision ID: f6b967361a4f."""

from alembic import op

revision = "f6b967361a4f"
down_revision = "4562dbcff2e7"
branch_labels = None
depends_on = None

# Review finding shown invalid (2026-11-26): a never-graded benchmark still gets its
# legacy row, since its first grade's drain would insert it, which is the deadlock this
# closes; `_renumber_groups` (analyze_stats.py:1514) deletes it if the benchmark later
# saves groups.
#: The unmarked row `_held_boards` inserts for each stored or legacy group with none, in
#: id order, key-sharing its benchmark first so a concurrent delete ends first or waits.
HEAL = (
    "INSERT INTO analyze_group_stats"
    " (benchmark_id, group_id, partition_id, trial_ids, run_group_ids)"
    " SELECT g.benchmark_id, g.group_id, '', '{}'::uuid[], '{}'::uuid[] FROM ("
    " SELECT custom_benchmark_id AS benchmark_id, group_id FROM leaderboard_groups"
    " WHERE custom_benchmark_id IS NOT NULL"
    " UNION ALL SELECT b.benchmark_id, '00000000-0000-0000-0000-000000000000'::uuid"
    " FROM custom_benchmarks b WHERE NOT EXISTS (SELECT 1 FROM leaderboard_groups l"
    " WHERE l.custom_benchmark_id = b.benchmark_id)) g"
    " JOIN custom_benchmarks k ON k.benchmark_id = g.benchmark_id"
    " WHERE NOT EXISTS (SELECT 1 FROM analyze_group_stats s"
    " WHERE s.benchmark_id = g.benchmark_id AND s.group_id = g.group_id)"
    " ORDER BY g.benchmark_id, g.group_id FOR KEY SHARE OF k ON CONFLICT DO NOTHING"
)


def upgrade() -> None:
    """Insert the missing row of every saved benchmark group; rows that exist stay."""
    op.execute(HEAL)


def downgrade() -> None:
    """Keep the rows: each is what the first drain of its group would insert."""

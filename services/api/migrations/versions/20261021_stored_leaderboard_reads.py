"""Store each trial's unpositioned-failure flag and each run's usage receipts, so
leaderboards and rounds read stored outcomes; the projector re-projects older rows."""

from pathlib import Path
from runpy import run_path

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "c4e81b2f7a93"
down_revision = "c4d81e2f6a90"
branch_labels = None
depends_on = None

# Comparison pages read trial_outcomes, so its inserts and updates dirty them. A DELETE
# trigger would blank them on every projector reinsert; trials erase removed trials.
# The retained-usage labels stored beside the totals, as the projector writes them.
LABEL_COLUMNS = (
    ("retained_pricing_basis", sa.Text()),
    ("retained_recorded_cost_scope", sa.Text()),
    ("retained_missing_trajectory_inventory", sa.Boolean()),
)
OUTCOME_SOURCE = ("trial_outcomes", ("trial_id", "task_id", "job_id"))
# A lease upserts a family's state row and each failed attempt updates it, so both dirty
# pages; a success deletes it, which covers a projection that writes no outcome at all.
STATE_SOURCE = "score_refresh_state"
TRIGGERS = ((OUTCOME_SOURCE[0], "INSERT"), (OUTCOME_SOURCE[0], "UPDATE"))
TRIGGERS += ((STATE_SOURCE, "UPDATE"), (STATE_SOURCE, "DELETE"))
# Review finding (PR 1140, no INSERT trigger): a lease does not dirty pages, so after a
# code-hash re-queue a page keeps its correct, older scores until the projection lands
# (seconds; the full re-queue measured 6.7 s), when the outcome insert rebuilds it.
TRANSITIONS = {
    "UPDATE": "OLD TABLE AS old_comparison_rows NEW TABLE AS new_comparison_rows",
    "DELETE": "OLD TABLE AS old_comparison_rows",
}
# A deleted source erases its cached page; a deleted state row is bookkeeping, so it
# only dirties the page.
ERASE = "USING TG_OP = 'DELETE';"
BOOKKEEPING_ERASE = f"USING TG_OP = 'DELETE' AND TG_TABLE_NAME <> '{STATE_SOURCE}';"


def _comparison_reads() -> dict:
    """The comparison-read migration's trigger helpers and source list."""
    return run_path(str(Path(__file__).with_name("20261019_comparison_reads.py")))


def _invalidate(comparison: dict, erase: str) -> str:
    """The comparison-read trigger function with the given DELETE erase rule."""
    sql = comparison["INVALIDATE"].replace(
        "CREATE FUNCTION", "CREATE OR REPLACE FUNCTION"
    )
    if sql.count(ERASE) != 1:
        raise RuntimeError("dirty_comparison_reads no longer has one DELETE erase rule")
    return sql.replace(ERASE, erase)


def _fields(comparison: dict, table: str) -> str:
    """Dependency keys of one source; a state row names its family's task ids."""
    if table == OUTCOME_SOURCE[0]:
        return comparison["transition_fields"](OUTCOME_SOURCE[1])
    family = (
        "ARRAY(SELECT t.task_id FROM tasks t WHERE t.org = task_org "
        "AND t.name = task_name) AS task_ids"
    )
    return comparison["transition_fields"](()).replace(
        "'{}'::uuid[] AS task_ids", family
    )


def upgrade() -> None:
    """Add the projected columns, and make every projection, failed or empty,
    dirty comparison pages."""
    op.add_column(
        "trial_outcomes",
        sa.Column("ungraded", sa.Boolean(), nullable=False, server_default="false"),
    )
    op.add_column("trial_outcomes", sa.Column("usage", JSONB(), nullable=True))
    for name, kind in LABEL_COLUMNS:
        op.add_column("trial_outcomes", sa.Column(name, kind, nullable=True))
    # Not queued here: an old worker could drain the queue before Deploy. The new
    # projector's code hash differs, so it re-queues every family when it starts.
    comparison = _comparison_reads()
    op.execute(_invalidate(comparison, BOOKKEEPING_ERASE))
    for table, event in TRIGGERS:
        fields = _fields(comparison, table).replace("'", "''")
        transition = TRANSITIONS.get(event, "NEW TABLE AS new_comparison_rows")
        op.execute(
            f"CREATE TRIGGER comparison_read_dirty_{event.lower()} AFTER {event} "
            f"ON {table} REFERENCING {transition} FOR EACH STATEMENT "
            f"EXECUTE FUNCTION dirty_comparison_reads('{fields}')"
        )
    op.execute(
        comparison["_activation_sql"](
            (*comparison["SOURCES"], OUTCOME_SOURCE[0], STATE_SOURCE)
        )
    )


def downgrade() -> None:
    """Drop the outcome and state triggers, their activation barrier, the state-row
    erase exception and the columns."""
    comparison = _comparison_reads()
    op.execute(comparison["_activation_sql"](tuple(comparison["SOURCES"])))
    for table, event in TRIGGERS:
        op.execute(f"DROP TRIGGER comparison_read_dirty_{event.lower()} ON {table}")
    op.execute(_invalidate(comparison, ERASE))
    for name, _kind in LABEL_COLUMNS:
        op.drop_column("trial_outcomes", name)
    op.drop_column("trial_outcomes", "usage")
    op.drop_column("trial_outcomes", "ungraded")

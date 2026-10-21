"""Store each trial's unpositioned-failure flag and each run's usage receipts, so
leaderboards and rounds read stored outcomes; the projector re-projects older rows."""

from pathlib import Path
from runpy import run_path

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "c4e81b2f7a93"
down_revision = "a7c3e9b14d20"
branch_labels = None
depends_on = None

# Comparison pages read trial_outcomes, so its inserts and updates dirty them. A DELETE
# trigger would blank them on every projector reinsert; trials erase removed trials.
OUTCOME_SOURCE = ("trial_outcomes", ("trial_id", "task_id", "job_id"))
# A lease inserts a family's state row, a failure updates it ("stale") and a success
# deletes it, which also covers a family whose projection writes no outcome at all.
STATE_SOURCE = "score_refresh_state"
TRIGGERS = ((OUTCOME_SOURCE[0], "INSERT"), (OUTCOME_SOURCE[0], "UPDATE"))
TRIGGERS += ((STATE_SOURCE, "UPDATE"), (STATE_SOURCE, "DELETE"))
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
    """Add the projected columns and the version that wrote each row, and make a
    projection or a failed one dirty comparison pages."""
    op.add_column(
        "trial_outcomes",
        sa.Column("ungraded", sa.Boolean(), nullable=False, server_default="false"),
    )
    op.add_column("trial_outcomes", sa.Column("usage", JSONB(), nullable=True))
    # Not queued here: an old worker could drain the queue before Deploy. Every row
    # starts at version 0, and the new projector re-queues those families at start.
    op.add_column(
        "trial_outcomes",
        sa.Column(
            "projection_version", sa.SmallInteger(), nullable=False, server_default="0"
        ),
    )
    op.create_index(
        "ix_trial_outcomes_projection_version", "trial_outcomes", ["projection_version"]
    )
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
    erase exception, the index and the columns."""
    comparison = _comparison_reads()
    op.execute(comparison["_activation_sql"](tuple(comparison["SOURCES"])))
    for table, event in TRIGGERS:
        op.execute(f"DROP TRIGGER comparison_read_dirty_{event.lower()} ON {table}")
    op.execute(_invalidate(comparison, ERASE))
    op.drop_index("ix_trial_outcomes_projection_version", "trial_outcomes")
    op.drop_column("trial_outcomes", "projection_version")
    op.drop_column("trial_outcomes", "usage")
    op.drop_column("trial_outcomes", "ungraded")

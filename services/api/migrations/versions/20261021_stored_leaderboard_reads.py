"""Store each trial's unpositioned-failure flag and each run's usage receipts, so
leaderboards and rounds read stored outcomes; re-queue every family to fill them."""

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
EVENTS = ("INSERT", "UPDATE")


def _comparison_reads() -> dict:
    """The comparison-read migration's trigger helpers and source list."""
    return run_path(str(Path(__file__).with_name("20261019_comparison_reads.py")))


def upgrade() -> None:
    """Add the two projected columns, make a projection dirty comparison pages,
    and queue every harbor_run family once."""
    op.add_column(
        "trial_outcomes",
        sa.Column("ungraded", sa.Boolean(), nullable=False, server_default="false"),
    )
    op.add_column("trial_outcomes", sa.Column("usage", JSONB(), nullable=True))
    comparison = _comparison_reads()
    table, columns = OUTCOME_SOURCE
    fields = comparison["transition_fields"](columns).replace("'", "''")
    for event in EVENTS:
        transition = (
            "OLD TABLE AS old_comparison_rows NEW TABLE AS new_comparison_rows"
            if event == "UPDATE"
            else "NEW TABLE AS new_comparison_rows"
        )
        op.execute(
            f"CREATE TRIGGER comparison_read_dirty_{event.lower()} AFTER {event} "
            f"ON {table} REFERENCING {transition} FOR EACH STATEMENT "
            f"EXECUTE FUNCTION dirty_comparison_reads('{fields}')"
        )
    op.execute(comparison["_activation_sql"]((*comparison["SOURCES"], table)))
    op.execute(
        "INSERT INTO score_refresh_queue(task_org, task_name) "
        "SELECT t.org, t.name FROM tasks t JOIN job_submissions j "
        "ON j.task_id = t.task_id WHERE j.kind = 'harbor_run' "
        "UNION SELECT t.org, t.name FROM tasks t "
        "JOIN trials r ON r.task_id = t.task_id "
        "JOIN job_submissions j ON j.job_id = r.job_id WHERE j.kind = 'harbor_run'"
    )


def downgrade() -> None:
    """Drop the outcome triggers, the activation barrier on them, and the columns."""
    comparison = _comparison_reads()
    op.execute(comparison["_activation_sql"](tuple(comparison["SOURCES"])))
    for event in EVENTS:
        op.execute(
            f"DROP TRIGGER comparison_read_dirty_{event.lower()} ON {OUTCOME_SOURCE[0]}"
        )
    op.drop_column("trial_outcomes", "usage")
    op.drop_column("trial_outcomes", "ungraded")

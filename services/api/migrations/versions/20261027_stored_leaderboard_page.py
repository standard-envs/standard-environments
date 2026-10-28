"""Store each leaderboard group partition's ranked page and its Zero view beside its
Analyze board, and drop the grant, epoch and per-viewer comparison objects Zero no
longer uses: its query endpoint decides who may read what."""

from pathlib import Path
from runpy import run_path

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY, JSONB

revision = "e7a3c58d1b94"
down_revision = "e00393c4d6fd"
branch_labels = None
depends_on = None

STORED = "analyze_group_stats"
QUEUE = "score_refresh_queue"
NEW_COLUMNS = (
    ("page", JSONB(), None),
    ("task_ids", ARRAY(sa.Uuid()), None),
    ("page_id", sa.Uuid(), None),
    ("named_run_group_ids", ARRAY(sa.Uuid()), None),
    ("page_trial_ids", ARRAY(sa.Uuid()), None),
    ("group_position", sa.Integer(), None),
    ("is_default", sa.Boolean(), sa.false()),
    ("page_orders", JSONB(), None),
    ("scores_updating", sa.Boolean(), sa.false()),
    ("scores_stale", sa.Boolean(), sa.false()),
    ("group_summary", JSONB(), None),
)
FLAGS = """
CREATE OR REPLACE FUNCTION refresh_stored_page_flags() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE v_org text; v_name text;
BEGIN
 IF TG_OP = 'DELETE' THEN v_org := OLD.task_org; v_name := OLD.task_name;
 ELSE v_org := NEW.task_org; v_name := NEW.task_name; END IF;
 UPDATE analyze_group_stats s SET scores_updating = f.updating, scores_stale = f.stale
 FROM (SELECT g.benchmark_id, g.group_id, g.partition_id,
   COALESCE(bool_or(q.task_org IS NOT NULL AND q.failed_at IS NULL), false)
    AS updating,
   COALESCE(bool_or(q.failed_at IS NOT NULL), false) AS stale
  FROM analyze_group_stats g
  LEFT JOIN tasks t ON t.task_id = ANY(g.task_ids)
  LEFT JOIN score_refresh_queue q ON q.task_org = t.org AND q.task_name = t.name
  WHERE g.task_ids && ARRAY(SELECT task_id FROM tasks WHERE tasks.org = v_org
   AND tasks.name = v_name)
  GROUP BY 1, 2, 3) f
 WHERE (s.benchmark_id, s.group_id, s.partition_id) =
   (f.benchmark_id, f.group_id, f.partition_id)
  AND (s.scores_updating, s.scores_stale) IS DISTINCT FROM (f.updating, f.stale);
 RETURN NULL;
END $$;
"""


def _earlier(name: str) -> dict:
    """An earlier migration's helpers and definitions."""
    return run_path(str(Path(__file__).with_name(name)))


def _sync() -> dict:
    """The sync-reads migration: the grant and epoch tables, and their sources."""
    return _earlier("20261018_sync_reads.py")


def _comparison() -> dict:
    """The comparison-reads migration: its tables, trigger helper and sources."""
    return _earlier("20261019_comparison_reads.py")


def _comparison_tables() -> tuple[str, ...]:
    """Every table a `comparison_read_dirty_*` trigger sits on at the previous head."""
    return (*_comparison()["SOURCES"], "trial_outcomes", QUEUE)


def upgrade() -> None:
    """Add the stored view columns and the queue-flag trigger, then drop the grant,
    epoch and comparison triggers, functions and tables."""
    for name, kind, default in NEW_COLUMNS:
        op.add_column(
            STORED,
            sa.Column(name, kind, nullable=default is None, server_default=default),
        )
    op.create_index("ix_analyze_group_stats_page_id", STORED, ["page_id"])
    op.execute(FLAGS)
    # Deferred, so a transaction that queues and deletes a row within itself changes
    # no flag: the flags follow the queue as other sessions see it at commit.
    op.execute(
        f"CREATE CONSTRAINT TRIGGER stored_page_flags AFTER INSERT OR DELETE "
        f"OR UPDATE OF failed_at ON {QUEUE} DEFERRABLE INITIALLY DEFERRED "
        "FOR EACH ROW EXECUTE FUNCTION refresh_stored_page_flags()"
    )
    for table in _sync()["AUTHORIZATION_SOURCES"]:
        for event in ("insert", "update", "delete"):
            op.execute(f"DROP TRIGGER IF EXISTS sync_authorization_{event} ON {table}")
    for table in _comparison_tables():
        for event in ("insert", "update", "delete"):
            op.execute(
                f"DROP TRIGGER IF EXISTS comparison_read_dirty_{event} ON {table}"
            )
    op.execute("DROP FUNCTION IF EXISTS dirty_comparison_reads()")
    op.execute("DROP FUNCTION IF EXISTS set_sync_authorization_enabled(boolean)")
    op.execute("DROP FUNCTION IF EXISTS invalidate_sync_authorization()")
    # Review (PR 1260, defer these drops a release) does not hold: the old worker's
    # comparison consumer logs each failed pass and keeps running, the old
    # /sync/authorize failing only sends Zero reads to REST until Deploy replaces it,
    # and one PR with a downgrade is the chosen shape.
    for table in (
        "comparison_reads",
        "comparison_source_versions",
        "sync_read_grants",
        "sync_authorization_epoch",
    ):
        op.drop_table(table)


def downgrade() -> None:
    """Recreate the grant, epoch and comparison objects as they stood, inactive as a
    fresh install leaves them, and drop the stored view columns."""
    _sync()["upgrade"]()
    comparison = _comparison()
    comparison["upgrade"]()
    l3 = _earlier("20261021_stored_leaderboard_reads.py")
    l22 = _earlier("20261022_in_transaction_scores.py")
    outcome = l3["OUTCOME_SOURCE"][0]
    for event in ("INSERT", "UPDATE"):
        fields = l3["_fields"](comparison, outcome).replace("'", "''")
        transition = l3["TRANSITIONS"].get(event, "NEW TABLE AS new_comparison_rows")
        op.execute(
            f"CREATE TRIGGER comparison_read_dirty_{event.lower()} AFTER {event} "
            f"ON {outcome} REFERENCING {transition} FOR EACH STATEMENT "
            f"EXECUTE FUNCTION dirty_comparison_reads('{fields}')"
        )
    l22["_comparison_triggers"](QUEUE)
    op.drop_column("comparison_reads", "candidate_ids")
    sort = sa.Column("sort", ARRAY(sa.Text()), nullable=True)
    op.add_column("comparison_reads", sort)
    op.execute(f"DROP TRIGGER stored_page_flags ON {QUEUE}")
    op.execute("DROP FUNCTION refresh_stored_page_flags()")
    op.drop_index("ix_analyze_group_stats_page_id", table_name=STORED)
    for name, _kind, _default in reversed(NEW_COLUMNS):
        op.drop_column(STORED, name)

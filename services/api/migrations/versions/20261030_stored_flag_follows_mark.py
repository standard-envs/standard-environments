"""A stored leaderboard page says it is updating while its board carries a stale mark,
so the Zero-served page shows it too. The flag changes only when the mark appears or
goes, never on a bump. Revision ID: 6e1b9d4a7c25."""

from pathlib import Path
from runpy import run_path

from alembic import op

revision = "6e1b9d4a7c25"
down_revision = "d4a7c19e6b52"
branch_labels = None
depends_on = None

MARKED = (
    "EXISTS (SELECT 1 FROM analyze_board_parts p"
    " WHERE p.board_id = g.board_id AND p.part = '[\"stale\"]')"
)
QUEUED = (
    "COALESCE((SELECT bool_or(q.failed_at IS NULL) FROM tasks t"
    " JOIN score_refresh_queue q ON q.task_org = t.org AND q.task_name = t.name"
    " WHERE t.task_id = ANY(g.task_ids)), false)"
)
STALE = (
    "COALESCE((SELECT bool_or(q.failed_at IS NOT NULL) FROM tasks t"
    " JOIN score_refresh_queue q ON q.task_org = t.org AND q.task_name = t.name"
    " WHERE t.task_id = ANY(g.task_ids)), false)"
)
QUEUE_FLAGS = f"""
CREATE OR REPLACE FUNCTION refresh_stored_page_flags() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE v_org text; v_name text;
BEGIN
 IF TG_OP = 'DELETE' THEN v_org := OLD.task_org; v_name := OLD.task_name;
 ELSE v_org := NEW.task_org; v_name := NEW.task_name; END IF;
 UPDATE analyze_group_stats g SET
  scores_updating = {QUEUED} OR {MARKED}, scores_stale = {STALE}
 WHERE g.task_ids && ARRAY(SELECT task_id FROM tasks WHERE tasks.org = v_org
   AND tasks.name = v_name)
  AND (g.scores_updating, g.scores_stale) IS DISTINCT FROM
   ({QUEUED} OR {MARKED}, {STALE});
 RETURN NULL;
END $$;
"""
MARK_FLAGS = f"""
CREATE OR REPLACE FUNCTION refresh_stored_page_mark_flag() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE v_board uuid;
BEGIN
 IF TG_OP = 'DELETE' THEN v_board := OLD.board_id;
 ELSE v_board := NEW.board_id; END IF;
 UPDATE analyze_group_stats g SET scores_updating = {QUEUED} OR {MARKED}
 WHERE g.board_id = v_board
  AND g.scores_updating IS DISTINCT FROM ({QUEUED} OR {MARKED});
 RETURN NULL;
END $$;
"""


def upgrade() -> None:
    """Fold the mark into the queue trigger's flag and add the mark's own trigger."""
    op.execute(QUEUE_FLAGS)
    op.execute(MARK_FLAGS)
    # Insert and delete only: a bump of the mark's digest fires nothing.
    for event, row in (("INSERT", "NEW"), ("DELETE", "OLD")):
        op.execute(
            f"CREATE CONSTRAINT TRIGGER stored_page_mark_flag_{event.lower()} "
            f"AFTER {event} ON analyze_board_parts DEFERRABLE INITIALLY DEFERRED "
            f"FOR EACH ROW WHEN ({row}.part = '[\"stale\"]') "
            "EXECUTE FUNCTION refresh_stored_page_mark_flag()"
        )


def downgrade() -> None:
    """Drop the mark's trigger and restore the queue-only flag function."""
    for event in ("insert", "delete"):
        op.execute(f"DROP TRIGGER stored_page_mark_flag_{event} ON analyze_board_parts")
    op.execute("DROP FUNCTION refresh_stored_page_mark_flag()")
    earlier = run_path(
        str(Path(__file__).with_name("20261027_stored_leaderboard_page.py"))
    )
    op.execute(earlier["FLAGS"])

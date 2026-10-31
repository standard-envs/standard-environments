"""Scoped authorization invalidation for independently prepared model-group pages."""

from alembic import op

_TASK_SETTINGS = """
SELECT s.id FROM leaderboard_model_settings s JOIN changed c ON true
JOIN tasks t ON t.task_id = c.task_id
WHERE (EXISTS (
 SELECT 1 FROM jsonb_each(s.definition->'task_families') f
 WHERE f.value = jsonb_build_array(t.org, t.name)) OR EXISTS (
 SELECT 1 FROM (
  SELECT b.task_id FROM custom_benchmark_tasks b
   WHERE b.benchmark_id = s.custom_benchmark_id
  UNION SELECT m.task_id FROM run_group_tasks m JOIN run_groups r
   ON r.group_id = m.group_id WHERE r.custom_benchmark_id = s.custom_benchmark_id
  UNION SELECT d.task_id FROM canonical_dataset_tasks d
   WHERE d.dataset_id = s.dataset_id
 ) members JOIN tasks member ON member.task_id = members.task_id
 WHERE member.org = t.org AND member.name = t.name))
"""
_RUN_SETTINGS = """
SELECT s.id FROM leaderboard_model_settings s JOIN changed c
 ON s.custom_benchmark_id = c.custom_benchmark_id
UNION SELECT s.id FROM leaderboard_model_settings s
JOIN canonical_dataset_tasks d ON d.dataset_id = s.dataset_id
JOIN run_group_tasks r ON r.task_id = d.task_id
JOIN changed c ON c.group_id = r.group_id
"""

_GROUP_SETTINGS = """
SELECT s.id FROM leaderboard_model_settings s JOIN run_groups r
 ON s.custom_benchmark_id = r.custom_benchmark_id
JOIN changed c ON c.group_id = r.group_id
UNION SELECT s.id FROM leaderboard_model_settings s
JOIN canonical_dataset_tasks d ON d.dataset_id = s.dataset_id
JOIN run_group_tasks r ON r.task_id = d.task_id
JOIN changed c ON c.group_id = r.group_id
"""

_GROUP_TASK_SETTINGS = """
SELECT s.id FROM leaderboard_model_settings s JOIN run_groups r
 ON s.custom_benchmark_id = r.custom_benchmark_id
JOIN changed c ON c.group_id = r.group_id
UNION SELECT s.id FROM leaderboard_model_settings s
JOIN canonical_dataset_tasks d ON d.dataset_id = s.dataset_id
JOIN changed c ON c.task_id = d.task_id
"""

# Review 4432636469: tasks score_refresh_update already watches visibility/state.
# Commit-time project_pending calls mark_model_group_settings through the family
# owner registry, changing dirty/updated_at and requesting the owner rebuild.
#: Each source supplies only settings whose evidence or creator authorization can move.
SOURCES = {
    "task_shares": (
        _TASK_SETTINGS + " AND (s.custom_benchmark_id IS NOT NULL OR "
        "(s.kind = 'custom' AND s.created_by = c.user_id))",
        "task_id, user_id, can_edit",
    ),
    "trials": (_TASK_SETTINGS, "trial_id, task_id, submitted_by, owner_only"),
    "custom_benchmark_shares": (
        "SELECT s.id FROM leaderboard_model_settings s JOIN changed c"
        " ON c.benchmark_id = s.custom_benchmark_id AND c.user_id = s.created_by",
        "benchmark_id, user_id, can_edit",
    ),
    "custom_benchmarks": (
        "SELECT s.id FROM leaderboard_model_settings s JOIN changed c"
        " ON c.benchmark_id = s.custom_benchmark_id",
        "benchmark_id, owner_id, archived_at, deletion_started_at",
    ),
    "users": (
        "SELECT s.id FROM leaderboard_model_settings s JOIN changed c"
        " ON c.user_id = s.created_by",
        "user_id, role, is_active",
    ),
    "user_capabilities": (
        "SELECT s.id FROM leaderboard_model_settings s JOIN changed c"
        " ON c.user_id = s.created_by",
        "user_id, capability",
    ),
    "run_groups": (
        _RUN_SETTINGS,
        "group_id, custom_benchmark_id, submitted_by, owner_only",
    ),
    "run_group_tasks": (_GROUP_TASK_SETTINGS, "group_id, task_id"),
    "run_group_task_revisions": (_GROUP_TASK_SETTINGS, "group_id, task_id"),
    "run_group_jobs": (_GROUP_SETTINGS, "group_id, job_id"),
    "canonical_dataset_tasks": (
        "SELECT s.id FROM leaderboard_model_settings s JOIN changed c"
        " ON c.dataset_id = s.dataset_id",
        "dataset_id, task_id",
    ),
    "custom_benchmark_tasks": (
        "SELECT s.id FROM leaderboard_model_settings s JOIN changed c"
        " ON c.benchmark_id = s.custom_benchmark_id",
        "benchmark_id, task_id",
    ),
}
EVENTS = {
    "INSERT": "NEW TABLE AS new_model_rows",
    "UPDATE": "OLD TABLE AS old_model_rows NEW TABLE AS new_model_rows",
    "DELETE": "OLD TABLE AS old_model_rows",
}
FUNCTION = """
CREATE FUNCTION invalidate_leaderboard_model_settings() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE rows_sql text; changed boolean;
BEGIN
 IF TG_OP = 'UPDATE' THEN
  EXECUTE format('SELECT EXISTS((SELECT %1$s FROM old_model_rows EXCEPT
   SELECT %1$s FROM new_model_rows) UNION ALL (SELECT %1$s FROM new_model_rows
   EXCEPT SELECT %1$s FROM old_model_rows))', TG_ARGV[1]) INTO changed;
  IF NOT changed THEN RETURN NULL; END IF;
 END IF;
 rows_sql := CASE TG_OP
  WHEN 'INSERT' THEN 'SELECT * FROM new_model_rows'
  WHEN 'DELETE' THEN 'SELECT * FROM old_model_rows'
  ELSE 'SELECT * FROM old_model_rows UNION ALL SELECT * FROM new_model_rows' END;
 EXECUTE format($query$
  WITH changed AS (%s), affected AS (%s), invalidated AS (
   UPDATE leaderboard_model_settings s SET dirty = true, aggregate_page = NULL,
    updated_at = clock_timestamp() WHERE s.id IN (SELECT id FROM affected)
   RETURNING s.definition)
  INSERT INTO score_refresh_queue(task_org, task_name)
  SELECT DISTINCT f.value->>0, f.value->>1 FROM invalidated s
   CROSS JOIN LATERAL jsonb_each(s.definition->'task_families') f
 $query$, rows_sql, TG_ARGV[0]);
 RETURN NULL;
END $$;
"""


def upgrade_model_refresh() -> None:
    """Install scoped invalidations and wake the existing family/owner workflow."""
    op.execute(FUNCTION)
    for table, (settings, watched) in SOURCES.items():
        for event, transition in EVENTS.items():
            op.execute(
                f"CREATE TRIGGER model_settings_{event.lower()} "
                f"AFTER {event} ON {table}"
                f" REFERENCING {transition} FOR EACH STATEMENT EXECUTE FUNCTION"
                " invalidate_leaderboard_model_settings("
                f"'{settings.replace(chr(39), chr(39) * 2)}', '{watched}')"
            )


def downgrade_model_refresh() -> None:
    """Remove only model-page invalidations before dropping their settings table."""
    for table in SOURCES:
        for event in EVENTS:
            op.execute(f"DROP TRIGGER model_settings_{event.lower()} ON {table}")
    op.execute("DROP FUNCTION invalidate_leaderboard_model_settings()")

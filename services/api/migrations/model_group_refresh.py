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
_RUN_BENCHMARK_SETTINGS = """
SELECT s.id FROM leaderboard_model_settings s JOIN changed c
 ON s.custom_benchmark_id = c.custom_benchmark_id
"""
_RUN_SETTINGS = (
    _RUN_BENCHMARK_SETTINGS
    + """
UNION SELECT s.id FROM leaderboard_model_settings s JOIN changed c
 ON s.dataset_id = c.dataset_id AND s.created_by = c.submitted_by
WHERE s.kind = 'custom'
"""
)

_GROUP_SETTINGS = """
SELECT s.id FROM leaderboard_model_settings s JOIN run_groups r
 ON s.custom_benchmark_id = r.custom_benchmark_id
JOIN changed c ON c.group_id = r.group_id
UNION SELECT s.id FROM leaderboard_model_settings s
JOIN run_groups r ON r.dataset_id = s.dataset_id AND r.submitted_by = s.created_by
JOIN changed c ON c.group_id = r.group_id
WHERE s.kind = 'custom' AND EXISTS (
 SELECT 1 FROM trial_outcomes o WHERE o.root_agent_job_id = c.job_id AND o.eligible)
"""

_GROUP_TASK_SETTINGS = """
SELECT s.id FROM leaderboard_model_settings s JOIN run_groups r
 ON s.custom_benchmark_id = r.custom_benchmark_id
JOIN changed c ON c.group_id = r.group_id
"""

# Review 4433370730: Zero retransforms resolve current roles and active status.
# Revoked grants remove the row; an inactive account's 401 puts Zero in needs-auth.
# The metadata hook invalidates on removal and restores fallback off connected.
_PRINCIPAL_SETTINGS = """
SELECT s.id FROM leaderboard_model_settings s
JOIN changed c ON c.user_id = s.created_by
WHERE s.dataset_id IS NULL OR s.kind = 'custom'
UNION SELECT s.id FROM leaderboard_model_settings s
JOIN custom_benchmarks b ON b.benchmark_id = s.custom_benchmark_id
JOIN changed c ON c.user_id = b.owner_id
UNION SELECT s.id FROM leaderboard_model_settings s
JOIN custom_benchmark_shares g ON g.benchmark_id = s.custom_benchmark_id
JOIN changed c ON c.user_id = g.user_id
"""

# Reviews 4432636469/4432851702: the 20261027 migration adds task policy watches.
# Native score triggers project changed evidence; model invalidation wakes owners.
#: Each source supplies only settings whose evidence or creator authorization can move.
SOURCES = {
    "task_shares": (
        _TASK_SETTINGS + " AND (s.custom_benchmark_id IS NOT NULL OR "
        "(s.kind = 'custom' AND s.created_by = c.user_id))",
        "task_id, user_id, can_edit",
    ),
    "trials": (
        _TASK_SETTINGS,
        "trial_id, task_id, job_id, task_digest, evaluation_config_digest, "
        "evaluation_config, submitted_by, owner_only",
    ),
    "job_submissions": (
        _TASK_SETTINGS.replace(
            "JOIN tasks t ON t.task_id = c.task_id",
            "JOIN trial_outcomes o ON o.job_id = c.job_id AND o.eligible"
            " JOIN tasks t ON t.task_id = o.task_id",
        ),
        "job_id, submitted_by, harbor_job_config, purged_at",
    ),
    "custom_benchmark_shares": (
        "SELECT s.id FROM leaderboard_model_settings s JOIN changed c"
        " ON c.benchmark_id = s.custom_benchmark_id",
        "benchmark_id, user_id, can_edit",
    ),
    "custom_benchmarks": (
        "SELECT s.id FROM leaderboard_model_settings s JOIN changed c"
        " ON c.benchmark_id = s.custom_benchmark_id",
        "benchmark_id, owner_id, archived_at, deletion_started_at",
    ),
    "users": (_PRINCIPAL_SETTINGS, "user_id, role, is_active"),
    "user_capabilities": (_PRINCIPAL_SETTINGS, "user_id, capability"),
    "leaderboard_model_settings": (
        "SELECT s.id FROM leaderboard_model_settings s JOIN changed c ON c.id = s.id",
        "id, created_by",
    ),
    "run_groups": (
        _RUN_SETTINGS,
        "group_id, dataset_id, custom_benchmark_id, submitted_by, owner_only",
    ),
    "run_group_tasks": (_GROUP_TASK_SETTINGS, "group_id, task_id"),
    "run_group_task_revisions": (_GROUP_TASK_SETTINGS, "group_id, task_id"),
    "run_group_jobs": (_GROUP_SETTINGS, "group_id, job_id"),
    "run_group_attempt_executions": (_GROUP_SETTINGS, "group_id, job_id"),
    # A pin's digest cannot move independently: fk_canonical_dataset_task_exact
    # requires (task_id, task_digest) to match the referenced Task row.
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
   RETURNING s.custom_benchmark_id, s.dataset_id), owners AS (
   SELECT jsonb_build_array(
    CASE WHEN custom_benchmark_id IS NULL THEN 'dataset' ELSE 'benchmark' END,
    COALESCE(custom_benchmark_id, dataset_id)) AS value FROM invalidated
   UNION SELECT value FROM jsonb_array_elements(COALESCE(NULLIF(
    current_setting('ge.model_rebuild_owners', true), '')::jsonb, '[]'::jsonb)))
  SELECT set_config('ge.model_rebuild_owners',
   COALESCE(jsonb_agg(value), '[]'::jsonb)::text, true) FROM owners
 $query$, rows_sql, TG_ARGV[0]);
 RETURN NULL;
END $$;
"""


PERSONAL_DELETE = """
CREATE FUNCTION delete_personal_model_settings() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
 DELETE FROM leaderboard_model_settings
 WHERE dataset_id IS NOT NULL AND kind = 'custom' AND created_by = OLD.user_id;
 RETURN OLD;
END $$;
"""


def _source_events(table: str) -> dict[str, str]:
    """Project inserts; directly clear identity and privacy changes."""
    if table == "leaderboard_model_settings":
        return {"UPDATE": EVENTS["UPDATE"]}
    if table in {"trials", "job_submissions"}:
        return {
            event: transition
            for event, transition in EVENTS.items()
            if event != "INSERT"
        }
    return EVENTS


def upgrade_model_refresh() -> None:
    """Install scoped invalidations and transactional owner rebuild requests."""
    op.execute(FUNCTION)
    op.execute(PERSONAL_DELETE)
    op.execute(
        "CREATE TRIGGER model_settings_personal_delete BEFORE DELETE ON users"
        " FOR EACH ROW EXECUTE FUNCTION delete_personal_model_settings()"
    )
    for table, (settings, watched) in SOURCES.items():
        for event, transition in _source_events(table).items():
            selected = (
                _RUN_BENCHMARK_SETTINGS
                if table == "run_groups" and event == "INSERT"
                else settings
            )
            op.execute(
                f"CREATE TRIGGER model_settings_{event.lower()} "
                f"AFTER {event} ON {table}"
                f" REFERENCING {transition} FOR EACH STATEMENT EXECUTE FUNCTION"
                " invalidate_leaderboard_model_settings("
                f"'{selected.replace(chr(39), chr(39) * 2)}', '{watched}')"
            )


def downgrade_model_refresh() -> None:
    """Remove only model-page invalidations before dropping their settings table."""
    for table in SOURCES:
        for event in _source_events(table):
            op.execute(f"DROP TRIGGER model_settings_{event.lower()} ON {table}")
    op.execute("DROP TRIGGER model_settings_personal_delete ON users")
    op.execute("DROP FUNCTION delete_personal_model_settings()")
    op.execute("DROP FUNCTION invalidate_leaderboard_model_settings()")

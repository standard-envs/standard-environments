"""Close remaining private-family `score_refresh_queue` trigger gaps and prune orphan
`canonical_task_viewer_counts` in-transaction on member delete (STA-441 PR 2)."""

from __future__ import annotations

import re
from pathlib import Path
from runpy import run_path

import sqlalchemy as sa
from alembic import op

revision = "d9a5b3f82c14"
down_revision = "8f3a6d1c50e7"
branch_labels = None
depends_on = None

_HERE = Path(__file__)
_BENCHMARK_ACCESS = run_path(
    str(_HERE.with_name("20261202_benchmark_access_marks_boards.py"))
)
_CREATE = _BENCHMARK_ACCESS["_create"]

NEW, OLD = "NEW TABLE AS new_score_rows", "OLD TABLE AS old_score_rows"

#: Any custom benchmark member insert/update/delete (private, shared, or public).
CUSTOM_BENCHMARK_MEMBERS = (
    "SELECT t.org, t.name, NULL::uuid FROM changed c"
    " JOIN tasks t ON t.task_id = c.task_id"
)
CUSTOM_BENCHMARK_MEMBER_COLUMNS = "benchmark_id, task_id"

#: Any live-ness or owner change on any custom benchmark, across members & groups.
CUSTOM_BENCHMARK_UPDATES = (
    "SELECT DISTINCT f.org, f.name, NULL::uuid FROM new_score_rows n"
    " JOIN old_score_rows o ON o.benchmark_id = n.benchmark_id"
    " JOIN LATERAL ("
    "SELECT t.org, t.name FROM custom_benchmark_tasks m"
    " JOIN tasks t ON t.task_id = m.task_id"
    " WHERE m.benchmark_id = n.benchmark_id"
    " UNION"
    " SELECT t.org, t.name FROM run_groups g"
    " JOIN run_group_tasks m ON m.group_id = g.group_id"
    " JOIN tasks t ON t.task_id = m.task_id"
    " WHERE g.custom_benchmark_id = n.benchmark_id"
    ") f ON true"
    " WHERE (n.visibility, n.archived_at IS NULL, n.deletion_started_at IS NULL,"
    " n.owner_id) IS DISTINCT FROM"
    " (o.visibility, o.archived_at IS NULL, o.deletion_started_at IS NULL, o.owner_id)"
)
CUSTOM_BENCHMARK_UPDATE_COLUMNS = (
    "visibility, archived_at, deletion_started_at, owner_id"
)

#: Coalesce unlocked pending drain-only asks per family via SKIP LOCKED + NOT EXISTS.
COALESCED_QUEUE_FN = """
CREATE OR REPLACE FUNCTION queue_score_refresh() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
 rows_sql text;
 changed boolean;
 queued_insert boolean := COALESCE(TG_ARGV[2]::boolean, TG_OP = 'INSERT');
 is_drain_only boolean := COALESCE(TG_ARGV[3]::boolean, false);
BEGIN
 IF TG_OP = 'UPDATE' THEN
  EXECUTE format(
   'SELECT EXISTS((SELECT %1$s FROM old_score_rows'
   ' EXCEPT SELECT %1$s FROM new_score_rows) UNION ALL'
   ' (SELECT %1$s FROM new_score_rows EXCEPT SELECT %1$s FROM old_score_rows))',
   TG_ARGV[1]) INTO changed;
  IF NOT changed THEN RETURN NULL; END IF;
 END IF;
 rows_sql := CASE TG_OP
  WHEN 'INSERT' THEN 'SELECT * FROM new_score_rows'
  WHEN 'DELETE' THEN 'SELECT * FROM old_score_rows'
  ELSE 'SELECT * FROM old_score_rows UNION ALL SELECT * FROM new_score_rows' END;
 IF is_drain_only THEN
  EXECUTE format($query$
   WITH changed AS (%s),
    families(org, name, job_id) AS (%s),
    wanted AS (
     SELECT DISTINCT org, name, job_id FROM families WHERE org IS NOT NULL
    ),
    locked AS (
     SELECT q.queue_id
     FROM score_refresh_queue q
     JOIN wanted w
       ON w.job_id IS NULL AND q.task_org = w.org AND q.task_name = w.name
     WHERE q.drain_only AND q.job_id IS NULL AND q.failed_at IS NULL
     ORDER BY q.queue_id
     FOR UPDATE OF q SKIP LOCKED
    ),
    bumped AS (
     UPDATE score_refresh_queue q
     SET xact_id = txid_current(),
         queued_by_insert = (q.queued_by_insert AND %L::boolean)
     FROM locked l
     WHERE q.queue_id = l.queue_id
     RETURNING q.task_org, q.task_name
    )
   INSERT INTO score_refresh_queue(
    task_org, task_name, job_id, queued_by_insert, drain_only
   )
    SELECT w.org, w.name, w.job_id, %L::boolean, true
    FROM wanted w
    WHERE w.job_id IS NOT NULL
       OR NOT EXISTS (
        SELECT 1 FROM bumped b
        WHERE b.task_org = w.org AND b.task_name = w.name
       )
  $query$, rows_sql, TG_ARGV[0], queued_insert, queued_insert);
 ELSE
  EXECUTE format($query$
   WITH changed AS (%s), families(org, name, job_id) AS (%s)
   INSERT INTO score_refresh_queue(
    task_org, task_name, job_id, queued_by_insert, drain_only
   )
    SELECT DISTINCT org, name, job_id, %L::boolean, false
    FROM families WHERE org IS NOT NULL
  $query$, rows_sql, TG_ARGV[0], queued_insert);
 END IF;
 RETURN NULL;
END $$;
"""
PRIOR_QUEUE_FN = _BENCHMARK_ACCESS["DRAIN_ONLY_QUEUE"]

#: Hard delete of any custom benchmark queues its families, coalescing drain-only asks.
DELETED_BENCHMARK_FN = """
CREATE OR REPLACE FUNCTION queue_deleted_benchmark()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 WITH wanted AS (
  SELECT DISTINCT org, name FROM (
   SELECT t.org, t.name FROM custom_benchmark_tasks m
   JOIN tasks t ON t.task_id = m.task_id
   WHERE m.benchmark_id = OLD.benchmark_id
   UNION
   SELECT t.org, t.name FROM run_groups g
   JOIN run_group_tasks m ON m.group_id = g.group_id
   JOIN tasks t ON t.task_id = m.task_id
   WHERE g.custom_benchmark_id = OLD.benchmark_id
  ) families
  WHERE org IS NOT NULL
 ),
 locked AS (
  SELECT q.queue_id
  FROM score_refresh_queue q
  JOIN wanted w ON q.task_org = w.org AND q.task_name = w.name
  WHERE q.drain_only AND q.job_id IS NULL AND q.failed_at IS NULL
  ORDER BY q.queue_id
  FOR UPDATE OF q SKIP LOCKED
 ),
 bumped AS (
  UPDATE score_refresh_queue q
  SET xact_id = txid_current()
  FROM locked l
  WHERE q.queue_id = l.queue_id
  RETURNING q.task_org, q.task_name
 )
 INSERT INTO score_refresh_queue(task_org, task_name, queued_by_insert, drain_only)
  SELECT w.org, w.name, true, true
  FROM wanted w
  WHERE NOT EXISTS (
   SELECT 1 FROM bumped b
   WHERE b.task_org = w.org AND b.task_name = w.name
  );
 RETURN OLD;
END $$;
"""
PRIOR_DELETED_BENCHMARK_FN = _BENCHMARK_ACCESS["DELETED"].replace(
    "CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1
)

#: Real DB columns added to existing `score_refresh_update` triggers via `_rewatch`.
_REWATCH_COLUMNS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("job_submissions", ("harbor_job_config", "grading_purpose")),
    ("tasks", ("generated_origin", "contributor_id")),
)

#: Fork run returns queue both parent and fork families on insert, update, or delete.
TASK_RUN_RETURN_FAMILIES = (
    "SELECT c.parent_org, c.parent_name, NULL::uuid FROM changed c"
    " UNION SELECT t.org, t.name, NULL::uuid FROM changed c"
    " JOIN tasks t ON t.task_id = c.fork_task_id"
)
TASK_RUN_RETURN_COLUMNS = "fork_task_id, parent_org, parent_name"

#: Draft revision links affect `AUDIENCES["signed_in"]`; queue job's families on change.
DRAFT_RUN_FAMILIES = (
    "SELECT t.org, t.name, c.job_id FROM changed c"
    " JOIN job_submissions j ON j.job_id = c.job_id"
    " JOIN tasks t ON t.task_id = j.task_id"
    " UNION SELECT t.org, t.name, c.job_id FROM changed c"
    " JOIN trials r ON r.job_id = c.job_id JOIN tasks t ON t.task_id = r.task_id"
)
DRAFT_RUN_COLUMNS = "job_id"

#: Prune orphan viewer counts only when absent from both member and digest-matched
#: source rows, so prune-then-insert repins/reorders never wipe viewer overrides.
PRUNE_ORPHAN_VIEWER_COUNTS_FN = """
CREATE OR REPLACE FUNCTION prune_orphan_canonical_task_viewer_counts()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 DELETE FROM canonical_task_viewer_counts v
 USING (SELECT DISTINCT org, name FROM old_member_rows) d
 WHERE v.task_org = d.org
   AND v.task_name = d.name
   AND NOT EXISTS (
    SELECT 1 FROM canonical_dataset_task_members m
    WHERE m.org = d.org AND m.name = d.name
   )
   AND NOT EXISTS (
    SELECT 1 FROM custom_benchmark_task_members c
    WHERE c.org = d.org AND c.name = d.name
   )
   AND NOT EXISTS (
    SELECT 1 FROM custom_benchmark_tasks bt
    JOIN tasks t ON t.task_id = bt.task_id AND t.digest = bt.task_digest
    WHERE t.org = d.org AND t.name = d.name
   )
   AND NOT EXISTS (
    SELECT 1 FROM canonical_dataset_tasks dt
    JOIN tasks t ON t.task_id = dt.task_id AND t.digest = dt.task_digest
    WHERE t.org = d.org AND t.name = d.name
   );
 RETURN NULL;
END $$;
"""
MEMBER_TABLES = ("canonical_dataset_task_members", "custom_benchmark_task_members")
PRUNE_TRIGGER_NAME = "canonical_task_viewer_counts_prune_delete"

#: Statement triggers installed on upgrade: (table, event, ref, sql, cols, flags).
_TRIGGERS: tuple[tuple[str, str, str, str, str, tuple[str, ...]], ...] = (
    (
        "custom_benchmarks",
        "UPDATE",
        f"{OLD} {NEW}",
        CUSTOM_BENCHMARK_UPDATES,
        CUSTOM_BENCHMARK_UPDATE_COLUMNS,
        ("true", "true"),
    ),
    (
        "custom_benchmark_tasks",
        "INSERT",
        NEW,
        CUSTOM_BENCHMARK_MEMBERS,
        CUSTOM_BENCHMARK_MEMBER_COLUMNS,
        ("true", "true"),
    ),
    (
        "custom_benchmark_tasks",
        "UPDATE",
        f"{OLD} {NEW}",
        CUSTOM_BENCHMARK_MEMBERS,
        CUSTOM_BENCHMARK_MEMBER_COLUMNS,
        ("true", "true"),
    ),
    (
        "custom_benchmark_tasks",
        "DELETE",
        OLD,
        CUSTOM_BENCHMARK_MEMBERS,
        CUSTOM_BENCHMARK_MEMBER_COLUMNS,
        ("true", "true"),
    ),
    (
        "task_run_returns",
        "INSERT",
        NEW,
        TASK_RUN_RETURN_FAMILIES,
        TASK_RUN_RETURN_COLUMNS,
        (),
    ),
    (
        "task_run_returns",
        "UPDATE",
        f"{OLD} {NEW}",
        TASK_RUN_RETURN_FAMILIES,
        TASK_RUN_RETURN_COLUMNS,
        (),
    ),
    (
        "task_run_returns",
        "DELETE",
        OLD,
        TASK_RUN_RETURN_FAMILIES,
        TASK_RUN_RETURN_COLUMNS,
        (),
    ),
    (
        "draft_revision_runs",
        "INSERT",
        NEW,
        DRAFT_RUN_FAMILIES,
        DRAFT_RUN_COLUMNS,
        (),
    ),
    (
        "draft_revision_runs",
        "UPDATE",
        f"{OLD} {NEW}",
        DRAFT_RUN_FAMILIES,
        DRAFT_RUN_COLUMNS,
        (),
    ),
    (
        "draft_revision_runs",
        "DELETE",
        OLD,
        DRAFT_RUN_FAMILIES,
        DRAFT_RUN_COLUMNS,
        (),
    ),
)
_NEW_TABLES = {"task_run_returns", "draft_revision_runs"}
_PRIOR_BENCHMARK_TRIGGERS: tuple[
    tuple[str, str, str, str, str, tuple[str, ...]], ...
] = (
    (
        "custom_benchmarks",
        "UPDATE",
        f"{OLD} {NEW}",
        _BENCHMARK_ACCESS["PUBLIC_FLIPS"],
        _BENCHMARK_ACCESS["PUBLIC_COLUMNS"],
        ("true", "true"),
    ),
    (
        "custom_benchmark_tasks",
        "INSERT",
        NEW,
        _BENCHMARK_ACCESS["MEMBERS"],
        _BENCHMARK_ACCESS["MEMBER_COLUMNS"],
        ("true", "true"),
    ),
    (
        "custom_benchmark_tasks",
        "UPDATE",
        f"{OLD} {NEW}",
        _BENCHMARK_ACCESS["MEMBERS"],
        _BENCHMARK_ACCESS["MEMBER_COLUMNS"],
        ("true", "true"),
    ),
    (
        "custom_benchmark_tasks",
        "DELETE",
        OLD,
        _BENCHMARK_ACCESS["MEMBERS"],
        _BENCHMARK_ACCESS["MEMBER_COLUMNS"],
        ("true", "true"),
    ),
)


def _rewatch(table: str, extra: tuple[str, ...], *, add: bool) -> None:
    """Add or remove *extra* watched columns on *table*'s `score_refresh_update`
    trigger while preserving any columns added by other revisions."""
    definition = op.get_bind().scalar(  # bounded: single-row pg_trigger lookup
        sa.text(
            "SELECT pg_get_triggerdef(oid) FROM pg_trigger"
            f" WHERE tgname = 'score_refresh_update' AND tgrelid = '{table}'::regclass"
        )
    )
    assert isinstance(definition, str), definition
    match = re.search(r", '([^']*)'((?:, '[^']*')*\))$", definition)
    assert match is not None, definition
    columns = [col.strip() for col in match.group(1).split(",") if col.strip()]
    columns = [col for col in columns if col not in extra]
    if add:
        columns.extend(extra)
    op.execute(  # bounded: DDL replacing score_refresh_update trigger
        f"DROP TRIGGER score_refresh_update ON {table}"
    )
    op.execute(  # bounded: DDL re-creating score_refresh_update trigger
        definition[: match.start()].replace("%", "%%")
        + f", '{', '.join(columns)}'{match.group(2)}"
    )


def upgrade() -> None:
    """Install private-family triggers and member-delete orphan cleanup with no DML."""
    op.execute(  # bounded: migration lock guard matching MIGRATION_LOCK_TIMEOUT_SECONDS
        "SET LOCAL lock_timeout = '2s'"
    )
    op.execute(  # bounded: DDL updating queue_score_refresh for drain-only coalescing
        COALESCED_QUEUE_FN
    )
    for table, event, transition, sql, columns, flags in _TRIGGERS:
        op.execute(  # bounded: DDL replacing score_refresh trigger
            f"DROP TRIGGER IF EXISTS score_refresh_{event.lower()} ON {table}"
        )
        op.execute(  # bounded: DDL creating score_refresh trigger
            _CREATE(table, event, transition, sql, columns, flags)
        )
    for table, extra in _REWATCH_COLUMNS:
        _rewatch(table, extra, add=True)
    op.execute(  # bounded: DDL defining trigger function for deleted benchmarks
        DELETED_BENCHMARK_FN
    )
    op.execute(  # bounded: DDL defining trigger function for orphan viewer cleanup
        PRUNE_ORPHAN_VIEWER_COUNTS_FN
    )
    for table in MEMBER_TABLES:
        op.execute(  # bounded: DDL dropping prior member-delete prune trigger
            f"DROP TRIGGER IF EXISTS {PRUNE_TRIGGER_NAME} ON {table}"
        )
        op.execute(  # bounded: DDL creating member-delete orphan-prune trigger
            f"CREATE TRIGGER {PRUNE_TRIGGER_NAME} AFTER DELETE ON {table}"
            " REFERENCING OLD TABLE AS old_member_rows FOR EACH STATEMENT"
            " EXECUTE FUNCTION prune_orphan_canonical_task_viewer_counts()"
        )


def downgrade() -> None:
    """Restore prior triggers and drop member-delete orphan cleanup transactionally."""
    op.execute(  # bounded: migration lock guard matching MIGRATION_LOCK_TIMEOUT_SECONDS
        "SET LOCAL lock_timeout = '2s'"
    )
    for table in MEMBER_TABLES:
        op.execute(  # bounded: DDL dropping member-delete orphan-prune trigger
            f"DROP TRIGGER IF EXISTS {PRUNE_TRIGGER_NAME} ON {table}"
        )
    op.execute(  # bounded: DDL dropping orphan-prune trigger function
        "DROP FUNCTION IF EXISTS prune_orphan_canonical_task_viewer_counts()"
    )
    for table, event, *_ in _TRIGGERS:
        if table in _NEW_TABLES:
            op.execute(  # bounded: DDL dropping added score_refresh trigger
                f"DROP TRIGGER IF EXISTS score_refresh_{event.lower()} ON {table}"
            )
    for table, extra in reversed(_REWATCH_COLUMNS):
        _rewatch(table, extra, add=False)
    op.execute(  # bounded: DDL restoring prior deleted-benchmark trigger function
        PRIOR_DELETED_BENCHMARK_FN
    )
    op.execute(  # bounded: DDL restoring prior queue_score_refresh trigger function
        PRIOR_QUEUE_FN
    )
    for table, event, transition, sql, columns, flags in _PRIOR_BENCHMARK_TRIGGERS:
        op.execute(  # bounded: DDL replacing score_refresh trigger on downgrade
            f"DROP TRIGGER IF EXISTS score_refresh_{event.lower()} ON {table}"
        )
        op.execute(  # bounded: DDL restoring prior score_refresh trigger
            _CREATE(table, event, transition, sql, columns, flags)
        )

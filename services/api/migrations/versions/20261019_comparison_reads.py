"""Bounded live viewer comparison reads with durable source invalidation."""

from pathlib import Path
from runpy import run_path

from alembic import op

revision = "f62c8a1d93b0"
down_revision = "9e1a2b3c4d5f"
branch_labels = None
depends_on = None

# Dependency fields keep transition batching independent of large source payloads.
SOURCES = {
    "custom_benchmarks": ("benchmark_id", "deletion_started_at"),
    "custom_benchmark_tasks": ("benchmark_id", "task_id"),
    "custom_benchmark_shares": ("benchmark_id",),
    "benchmark_membership_snapshots": ("benchmark_id",),
    "run_groups": ("group_id", "custom_benchmark_id"),
    "run_group_tasks": ("group_id", "task_id"),
    "run_group_task_revisions": ("group_id", "task_id"),
    "run_group_jobs": ("group_id", "task_id", "job_id"),
    "run_group_targets": ("group_id",),
    "run_group_attempt_executions": (
        "group_id",
        "task_id",
        "job_id",
        "predecessor_job_id",
    ),
    "tasks": ("task_id", "org", "name"),
    "task_shares": ("task_id",),
    "skill2env_task_origins": ("task_id",),
    "trials": ("trial_id", "task_id", "job_id"),
    # UPDATE compares complete OLD/NEW transition tuples before this key projection.
    # A value/status-only regrade therefore dirties the same trial's benchmark;
    # the projection selects dependencies, not the no-op equality check.
    "trial_rewards": ("trial_id",),
    "trial_criterion_results": ("trial_id",),
    "trial_metric_projections": ("trial_id",),
    "job_submissions": (
        "job_id",
        "task_id",
        "retry_of_job_id",
        "source_agent_job_id",
        "retry_of_trial_id",
        "purged_at",
    ),
    "jobs": ("job_id",),
    "job_env": ("job_id",),
    "job_gateway_routes": ("job_id",),
    "job_model_routes": ("job_id",),
    "draft_revision_runs": ("job_id",),
}

INVALIDATE = """
CREATE FUNCTION dirty_comparison_reads() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE sources text; changed boolean;
BEGIN
 IF NOT EXISTS (SELECT 1 FROM sync_authorization_epoch WHERE id=1 AND enabled) THEN
  -- New benchmarks retain a baseline counter for first-registration races.
  -- Disabled source writes otherwise skip transition scans and dependency walks.
  IF TG_TABLE_NAME = 'custom_benchmarks' AND TG_OP = 'INSERT' THEN
   INSERT INTO comparison_source_versions(benchmark_id)
    SELECT benchmark_id FROM new_comparison_rows ORDER BY benchmark_id
   ON CONFLICT(benchmark_id) DO NOTHING;
  END IF;
  RETURN NULL;
 END IF;
 IF TG_OP = 'UPDATE' THEN
  SELECT EXISTS((TABLE old_comparison_rows EXCEPT TABLE new_comparison_rows)
    UNION ALL (TABLE new_comparison_rows EXCEPT TABLE old_comparison_rows))
    INTO changed;
  IF NOT changed THEN RETURN NULL; END IF;
 END IF;
 sources := CASE TG_OP
  WHEN 'INSERT' THEN 'SELECT ' || TG_ARGV[0] || ' FROM new_comparison_rows'
  WHEN 'DELETE' THEN 'SELECT ' || TG_ARGV[0] || ' FROM old_comparison_rows'
  ELSE 'SELECT ' || TG_ARGV[0] || ' FROM old_comparison_rows UNION SELECT '
       || TG_ARGV[0] || ' FROM new_comparison_rows' END;
 EXECUTE format($query$
 WITH RECURSIVE changed_rows AS (%s), input_jobs AS (
  SELECT DISTINCT unnest(job_ids) AS id FROM changed_rows
 ), input_trials AS (
  SELECT DISTINCT unnest(trial_ids) AS id FROM changed_rows
 ), descendants(id) AS (
  SELECT id FROM input_jobs
  UNION SELECT j.job_id FROM job_submissions j
    WHERE j.retry_of_trial_id IN (SELECT id FROM input_trials)
  UNION SELECT j.job_id FROM job_submissions j
    LEFT JOIN trials parent ON parent.trial_id = j.retry_of_trial_id
    JOIN descendants d
      ON d.id IN (j.retry_of_job_id,j.source_agent_job_id,parent.job_id)
 ), task_keys AS (
  SELECT unnest(task_ids) AS id FROM changed_rows
  UNION SELECT t.task_id FROM trials t
    WHERE t.trial_id IN (SELECT id FROM input_trials)
       OR t.job_id IN (SELECT id FROM descendants)
  UNION SELECT j.task_id FROM job_submissions j
    WHERE j.job_id IN (SELECT id FROM descendants)
 ), families AS (
  SELECT t.org,t.name FROM tasks t WHERE t.task_id IN (SELECT id FROM task_keys)
  UNION SELECT org,name FROM changed_rows WHERE org IS NOT NULL
 ), family_tasks AS (
  SELECT t.task_id FROM tasks t JOIN families f ON t.org=f.org AND t.name=f.name
  UNION SELECT id FROM task_keys
 ), group_ids AS (
  SELECT unnest(group_ids) AS id FROM changed_rows
  UNION SELECT m.group_id FROM run_group_jobs m
    WHERE m.job_id IN (SELECT id FROM descendants)
  UNION SELECT m.group_id FROM run_group_attempt_executions m
    WHERE m.job_id IN (SELECT id FROM descendants)
       OR m.predecessor_job_id IN (SELECT id FROM descendants)
 ), dependencies AS (
  SELECT unnest(benchmark_ids) AS id FROM changed_rows
  UNION SELECT g.custom_benchmark_id FROM run_groups g
    WHERE g.group_id IN (SELECT id FROM group_ids)
  UNION SELECT m.benchmark_id FROM custom_benchmark_tasks m
    WHERE m.task_id IN (SELECT task_id FROM family_tasks)
  UNION SELECT g.custom_benchmark_id FROM run_groups g
    JOIN run_group_tasks m USING(group_id)
    WHERE m.task_id IN (SELECT task_id FROM family_tasks)
 ), bumped AS (
  INSERT INTO comparison_source_versions(benchmark_id, version)
   SELECT benchmark_id,1 FROM custom_benchmarks
   WHERE benchmark_id IN (SELECT id FROM dependencies)
   ORDER BY benchmark_id
  ON CONFLICT(benchmark_id) DO UPDATE
   SET version=comparison_source_versions.version+1
  RETURNING benchmark_id
 )
 UPDATE comparison_reads SET generation=generation+1, attempts=0,
  available_at=CASE WHEN generation=published_generation
    THEN clock_timestamp() ELSE available_at END,
  dirty_since=COALESCE(dirty_since,clock_timestamp()),
  document=CASE WHEN $1 OR (SELECT bool_or(erase) FROM changed_rows)
    THEN NULL ELSE document END,
  state=CASE WHEN $1 OR (SELECT bool_or(erase) FROM changed_rows)
    THEN 'pending' ELSE state END
 WHERE benchmark_id IN (SELECT benchmark_id FROM bumped)
 $query$, sources) USING TG_OP = 'DELETE';
 RETURN NULL;
END $$;
"""


def transition_fields(columns: tuple[str, ...]) -> str:
    """Select only dependency keys from either transition relation."""
    groups = {
        "task_ids": ("task_id",),
        "job_ids": (
            "job_id",
            "predecessor_job_id",
            "retry_of_job_id",
            "source_agent_job_id",
        ),
        "trial_ids": ("trial_id", "retry_of_trial_id"),
        "group_ids": ("group_id",),
        "benchmark_ids": ("benchmark_id", "custom_benchmark_id"),
    }
    fields = []
    for alias, candidates in groups.items():
        selected = [name for name in candidates if name in columns]
        fields.append(
            (
                "ARRAY[" + ",".join(selected) + "]::uuid[]"
                if selected
                else "'{}'::uuid[]"
            )
            + " AS "
            + alias
        )
    fields.extend(
        [
            ("org" if "org" in columns else "NULL::text") + " AS org",
            ("name" if "org" in columns else "NULL::text") + " AS name",
        ]
    )
    removal = [
        name + " IS NOT NULL"
        for name in ("purged_at", "deletion_started_at")
        if name in columns
    ]
    fields.append((" OR ".join(removal) or "false") + " AS erase")
    return ",".join(fields)


def _activation_sql(additional_sources: tuple[str, ...] = ()) -> str:
    """Reuse the authorization lifecycle with this revision's source barriers."""
    migration = run_path(str(Path(__file__).with_name("20261018_sync_reads.py")))
    sql = migration["authorization_trigger_sql"](additional_sources)
    return f"DO $install$ BEGIN\n{sql}\nEND $install$;"


def upgrade() -> None:
    """Install derived snapshots and transactional invalidation before
    preparation starts."""
    op.execute(
        """


CREATE TABLE comparison_reads (
        snapshot_id UUID NOT NULL,
        user_id TEXT NOT NULL,
        benchmark_id UUID NOT NULL,
        request_key TEXT NOT NULL,
        group_id UUID,
        partition_id TEXT,
        revision TEXT,
        "offset" INTEGER NOT NULL,
        candidate_ids TEXT[],
        generation BIGINT DEFAULT '1' NOT NULL,
        published_generation BIGINT DEFAULT '0' NOT NULL,
        authorization_epoch BIGINT NOT NULL,
        state TEXT DEFAULT 'pending' NOT NULL,
        document JSONB,
        updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
        renewed_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
        available_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
        source_version BIGINT DEFAULT 0 NOT NULL,
        lease_id UUID,
 dirty_since TIMESTAMP WITH TIME ZONE DEFAULT now(),
        attempts INTEGER DEFAULT '0' NOT NULL,
        CONSTRAINT pk_comparison_reads PRIMARY KEY (snapshot_id),
        CONSTRAINT uq_comparison_reads_user_id_request_key UNIQUE (user_id,
request_key),
        CONSTRAINT ck_comparison_reads_state CHECK (state IN
('pending','ready','unavailable','failed')),
        CONSTRAINT fk_comparison_reads_user_id FOREIGN KEY(user_id) REFERENCES users
(user_id) ON DELETE CASCADE,
        CONSTRAINT fk_comparison_reads_benchmark_id FOREIGN KEY(benchmark_id)
REFERENCES custom_benchmarks (benchmark_id) ON DELETE CASCADE
)

"""
    )
    op.execute(
        "CREATE INDEX ix_comparison_reads_benchmark ON comparison_reads (benchmark_id)"
    )
    op.execute(
        "CREATE INDEX ix_comparison_reads_work ON comparison_reads (available_at)"
    )
    op.execute("""
CREATE TABLE comparison_source_versions (
 benchmark_id UUID PRIMARY KEY REFERENCES custom_benchmarks(benchmark_id)
  ON DELETE CASCADE,
 version BIGINT NOT NULL DEFAULT 0
)
""")
    op.execute(
        "INSERT INTO comparison_source_versions(benchmark_id) "
        "SELECT benchmark_id FROM custom_benchmarks"
    )
    op.execute(INVALIDATE)
    for table, columns in SOURCES.items():
        fields = transition_fields(columns).replace("'", "''")
        for event in ("INSERT", "UPDATE", "DELETE"):
            transition = (
                "OLD TABLE AS old_comparison_rows NEW TABLE AS new_comparison_rows"
                if event == "UPDATE"
                else "OLD TABLE AS old_comparison_rows"
                if event == "DELETE"
                else "NEW TABLE AS new_comparison_rows"
            )
            op.execute(
                f"CREATE TRIGGER comparison_read_dirty_{event.lower()} AFTER {event} "
                f"ON {table} REFERENCING {transition} FOR EACH STATEMENT "
                f"EXECUTE FUNCTION dirty_comparison_reads('{fields}')"
            )
    op.execute(_activation_sql(tuple(SOURCES)))


def downgrade() -> None:
    """Drop only derived snapshots, leases and their invalidation triggers."""
    op.execute(_activation_sql())
    for table in SOURCES:
        for event in ("insert", "update", "delete"):
            op.execute(f"DROP TRIGGER comparison_read_dirty_{event} ON {table}")
    op.execute("DROP FUNCTION dirty_comparison_reads()")
    op.drop_table("comparison_reads")
    op.drop_table("comparison_source_versions")

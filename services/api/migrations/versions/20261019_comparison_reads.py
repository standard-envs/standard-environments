"""Bounded live viewer comparison reads with durable source invalidation."""

from alembic import op

revision = "f62c8a1d93b0"
down_revision = "9e1a2b3c4d5f"
branch_labels = None
depends_on = None

# Whole-source changes are conservative within affected benchmarks, never globally.
SOURCES = (
    "custom_benchmarks",
    "custom_benchmark_tasks",
    "custom_benchmark_shares",
    "benchmark_membership_snapshots",
    "run_groups",
    "run_group_tasks",
    "run_group_task_revisions",
    "run_group_jobs",
    "run_group_targets",
    "run_group_attempt_executions",
    "tasks",
    "task_shares",
    "skill2env_task_origins",
    "trials",
    "trial_rewards",
    "trial_criterion_results",
    "trial_metric_projections",
    "job_submissions",
    "jobs",
    "job_env",
    "job_gateway_routes",
    "job_model_routes",
    "draft_revision_runs",
)

INVALIDATE = """


CREATE FUNCTION dirty_comparison_reads() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE item jsonb; sources jsonb[]; affected uuid[]; tid uuid; jid uuid; gid uuid;
        bid uuid; trial_key uuid; erase boolean;
BEGIN
 IF NOT EXISTS(SELECT 1 FROM comparison_reads) THEN RETURN CASE WHEN TG_OP =
'DELETE' THEN OLD ELSE NEW END; END IF;
 IF TG_OP = 'UPDATE' AND to_jsonb(OLD) = to_jsonb(NEW) THEN RETURN CASE WHEN TG_OP =
'DELETE' THEN OLD ELSE NEW END; END IF;
 sources := CASE TG_OP WHEN 'INSERT' THEN ARRAY[to_jsonb(NEW)]
            WHEN 'DELETE' THEN ARRAY[to_jsonb(OLD)]
            ELSE ARRAY[to_jsonb(OLD),to_jsonb(NEW)] END;
 erase := TG_OP = 'DELETE' OR
   (TG_TABLE_NAME = 'job_submissions' AND to_jsonb(NEW)->>'purged_at' IS NOT NULL)
OR
   (TG_TABLE_NAME = 'custom_benchmarks' AND to_jsonb(NEW)->>'deletion_started_at' IS
NOT NULL);
 FOREACH item IN ARRAY sources LOOP
  tid := (item->>'task_id')::uuid;
  jid := (item->>'job_id')::uuid;
  gid := (item->>'group_id')::uuid;
  bid := COALESCE(item->>'benchmark_id',item->>'custom_benchmark_id')::uuid;
  trial_key := (item->>'trial_id')::uuid;
  WITH RECURSIVE descendants(id) AS (
   SELECT jid WHERE jid IS NOT NULL
   UNION
   SELECT j.job_id FROM job_submissions j LEFT JOIN trials parent
     ON parent.trial_id = j.retry_of_trial_id JOIN descendants d
     ON d.id IN (j.retry_of_job_id,j.source_agent_job_id,parent.job_id)
  ), task_keys AS (
   SELECT tid AS id WHERE tid IS NOT NULL
   UNION SELECT t.task_id FROM trials t WHERE t.trial_id = trial_key OR t.job_id IN
(SELECT id FROM descendants)
   UNION SELECT j.task_id FROM job_submissions j WHERE j.job_id IN (SELECT id FROM
descendants)
  ), families AS (
   SELECT t.org,t.name FROM tasks t WHERE t.task_id IN (SELECT id FROM task_keys)
   UNION SELECT item->>'org',item->>'name' WHERE TG_TABLE_NAME = 'tasks'
  ), task_ids AS (
   SELECT t.task_id FROM tasks t JOIN families f ON t.org=f.org AND t.name=f.name
   UNION SELECT id FROM task_keys
  ), group_ids AS (
   SELECT gid AS id WHERE gid IS NOT NULL
   UNION SELECT m.group_id FROM run_group_jobs m WHERE m.job_id IN (SELECT id FROM
descendants)
   UNION SELECT m.group_id FROM run_group_attempt_executions m
     WHERE m.job_id IN (SELECT id FROM descendants) OR m.predecessor_job_id IN
(SELECT id FROM descendants)
  )
  SELECT array_agg(DISTINCT r.benchmark_id) INTO affected FROM comparison_reads r
WHERE
   r.benchmark_id = bid OR r.benchmark_id IN
    (SELECT g.custom_benchmark_id FROM run_groups g WHERE g.group_id IN (SELECT id
FROM group_ids)) OR
   r.benchmark_id IN (SELECT m.benchmark_id FROM custom_benchmark_tasks m WHERE
m.task_id IN (SELECT task_id FROM task_ids)) OR
   r.benchmark_id IN (SELECT g.custom_benchmark_id FROM run_groups g JOIN
run_group_tasks m USING(group_id)
                      WHERE m.task_id IN (SELECT task_id FROM task_ids));
  UPDATE comparison_reads SET generation=generation+1, attempts=0,
available_at=now(), dirty_since=COALESCE(dirty_since,now()),
   document=CASE WHEN erase THEN NULL ELSE document END,
   state=CASE WHEN erase THEN 'pending' ELSE state END
   WHERE benchmark_id=ANY(affected);
 END LOOP;
 RETURN CASE WHEN TG_OP = 'DELETE' THEN OLD ELSE NEW END;
END $$;
"""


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
    op.execute(INVALIDATE)
    for table in SOURCES:
        op.execute(
            "CREATE TRIGGER comparison_read_dirty BEFORE INSERT OR UPDATE "
            f"OR DELETE ON {table} "
            "FOR EACH ROW EXECUTE FUNCTION dirty_comparison_reads()"
        )


def downgrade() -> None:
    """Drop only derived snapshots, leases and their invalidation triggers."""
    for table in SOURCES:
        op.execute(f"DROP TRIGGER comparison_read_dirty ON {table}")
    op.execute("DROP FUNCTION dirty_comparison_reads()")
    op.drop_table("comparison_reads")

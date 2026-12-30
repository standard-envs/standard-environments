"""Withdraw public custom benchmark rounds after group revisions (STA-870)."""

from collections.abc import Iterator

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "870a4f16be37"
down_revision = "8b41e6d0c72f"
branch_labels = None
depends_on = None


#: Compare row identity and the inputs the reader uses. Each changed side names
#: direct benchmarks or dependencies, including the known end of a new link.
_DIRECT = ("direct", "benchmark_id")
_GROUP = ("group", "group_id")
_JOB = ("job", "job_id")
_SLOT = ("slot", "slot_id")
_TASK = ("task", "task_id")
_TRIAL = ("trial", "trial_id")
_USER = ("user", "md5(user_id)::uuid")
_IDENTITY = ("identity", "md5(jsonb_build_array(provider, subject)::text)::uuid")
_SOURCES = {
    "stored_benchmark_rounds": ("*", (_DIRECT,)),
    "stored_benchmark_round_rows": ("*", (_DIRECT,)),
    "custom_benchmarks": (
        "benchmark_id, owner_id, visibility, archived_at, deletion_started_at",
        (_DIRECT, ("benchmark", "benchmark_id")),
    ),
    "custom_benchmark_tasks": (
        "benchmark_id, ordinal, task_id, task_digest",
        (_DIRECT, _TASK),
    ),
    "analyze_group_stats": (
        "benchmark_id, group_id, partition_id, board_id",
        (_DIRECT,),
    ),
    "analyze_judge_stats": ("benchmark_id, board_id", (_DIRECT,)),
    "analyze_board_parts": ("board_id, part", (("board", "board_id"),)),
    "score_refresh_queue": (
        "queue_id, task_org, task_name, failed_at IS NOT NULL AS failed",
        (("family", "md5(jsonb_build_array(task_org, task_name)::text)::uuid"),),
    ),
    "users": ("user_id, is_active", (_USER,)),
    "identities": ("provider, subject, user_id", (_USER, _IDENTITY)),
    "identity_deletions": ("provider, subject", (_IDENTITY,)),
    "tasks": (
        "task_id, org, name, version, digest, visibility, state, generated_origin",
        (_TASK, ("family", "md5(jsonb_build_array(org, name)::text)::uuid")),
    ),
    "task_run_returns": (
        "fork_task_id, parent_task_id",
        (("task", "fork_task_id"), ("task", "parent_task_id")),
    ),
    "run_groups": (
        "group_id, custom_benchmark_id, owner_only, paused_at, cancel_requested_at",
        (_GROUP, ("direct", "custom_benchmark_id")),
    ),
    "run_group_tasks": ("group_id, ordinal, task_id, task_digest", (_GROUP,)),
    "run_group_task_revisions": ("group_id, task_id, revision_digest", (_GROUP,)),
    "run_group_jobs": ("job_id, group_id, task_id", (_GROUP, _JOB)),
    "run_group_attempt_slots": ("slot_id, group_id, task_id", (_GROUP, _SLOT)),
    "run_group_attempt_current_executions": (
        "slot_id, attempt_number, job_id",
        (_SLOT, _JOB),
    ),
    "run_group_attempt_executions": (
        "slot_id, attempt_number, group_id, task_id, job_id, automatic_retry_decision",
        (_SLOT, _GROUP, _JOB),
    ),
    "job_submissions": (
        "job_id, task_id, kind, retry_of_job_id, source_agent_job_id, "
        "retry_of_trial_id, grading_purpose, submitted_at, purged_at, status, "
        "failure_reason, failure_stage, failure_retryable, cancel_requested_at, "
        "environment, terminal_status, external_ref, "
        "harbor_job_config->'owner_only' AS private, "
        "harbor_job_config->'skill_overlay'->'owner_only' AS skill_private",
        (_JOB, ("trial", "retry_of_trial_id")),
    ),
    "draft_revision_runs": ("job_id", (_JOB,)),
    "trials": (
        "trial_id, job_id, task_id, task_digest, owner_only, grade_status",
        (_TRIAL, _JOB),
    ),
    "trial_outcomes": (
        "trial_id, job_id, root_agent_job_id, root_trial_id, eligible, ungraded",
        (_TRIAL, _JOB, ("job", "root_agent_job_id"), ("trial", "root_trial_id")),
    ),
    "trial_rewards": ("trial_id, dimension, status", (_TRIAL,)),
}

_TRANSITIONS = {
    "INSERT": "REFERENCING NEW TABLE AS inserted",
    "DELETE": "REFERENCING OLD TABLE AS removed",
    "UPDATE": "REFERENCING OLD TABLE AS removed NEW TABLE AS inserted",
    "TRUNCATE": "",
}


def _capture(table: str) -> str:
    """Compare both transition tables before projecting the affected endpoints."""
    columns, endpoints = _SOURCES[table]
    values = ", ".join(f"('{kind}', {source})" for kind, source in endpoints)
    where = """WHERE part = '["stale"]'""" if table == "analyze_board_parts" else ""
    old = f"SELECT {columns} FROM removed {where}"
    new = f"SELECT {columns} FROM inserted {where}"
    both = f"({old} EXCEPT ALL {new}) UNION ALL ({new} EXCEPT ALL {old})"

    def queue(rows: str) -> str:
        """Deduplicate pending keys within the transaction."""
        return f"""
        INSERT INTO public_benchmark_round_pending (kind, source_id)
        SELECT DISTINCT edge.kind, edge.id FROM ({rows}) delta
        CROSS JOIN LATERAL (VALUES {values}) edge(kind, id)
        WHERE edge.id IS NOT NULL ON CONFLICT DO NOTHING;"""

    return f"""CREATE FUNCTION pbr_{table}() RETURNS trigger
LANGUAGE plpgsql SET jit = off AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN {queue(new)}
    ELSIF TG_OP = 'DELETE' THEN {queue(old)}
    ELSIF TG_OP = 'UPDATE' THEN {queue(both)}
    ELSE
        INSERT INTO public_benchmark_round_pending (kind, source_id)
        VALUES ('truncate', '00000000-0000-0000-0000-000000000000')
        ON CONFLICT DO NOTHING;
    END IF;
    IF FOUND THEN
        INSERT INTO run_group_revision_markers (stage) VALUES (1)
        ON CONFLICT DO NOTHING;
    END IF;
    RETURN NULL;
END $$"""


#: Freeze revision 868a9c4e2d1f through the ordered upsert so downgrade restores it.
_SETTLE = """CREATE OR REPLACE FUNCTION settle_run_group_revisions() RETURNS trigger
LANGUAGE plpgsql SET jit = off AS $$
BEGIN
    DELETE FROM run_group_revision_markers
    WHERE txid = NEW.txid AND stage = NEW.stage;
    IF NOT FOUND THEN
        RETURN NULL;
    END IF;
    IF NEW.stage < 3 THEN
        INSERT INTO run_group_revision_markers (txid, stage)
        VALUES (NEW.txid, NEW.stage + 1)
        ON CONFLICT DO NOTHING;
        RETURN NULL;
    END IF;
    WITH drained AS (
        DELETE FROM run_group_revision_pending
        WHERE txid = NEW.txid
        RETURNING group_id
    )
    INSERT INTO run_group_revisions (group_id, revision)
    SELECT group_id, 1
    FROM drained
    ORDER BY group_id
    ON CONFLICT (group_id) DO UPDATE
    SET revision = run_group_revisions.revision + 1;
"""
_END = """    RETURN NULL;
END;
$$"""

#: Match watches in a fresh READ COMMITTED statement after waiting for publication.
_WITHDRAW = """    IF NOT EXISTS (
        SELECT 1 FROM public_benchmark_round_pending WHERE txid = NEW.txid
    ) THEN RETURN NULL; END IF;
    PERFORM pg_advisory_xact_lock(870, 1);
    WITH changed AS (
        DELETE FROM public_benchmark_round_pending WHERE txid = NEW.txid
        RETURNING kind, source_id
    ), targets AS (
        SELECT source_id AS benchmark_id FROM changed WHERE kind = 'direct'
        UNION
        SELECT w.benchmark_id FROM changed
        JOIN public_benchmark_round_watches w USING (kind, source_id)
        UNION
        SELECT benchmark_id FROM (
            SELECT benchmark_id FROM public_benchmark_rounds
            UNION ALL SELECT benchmark_id FROM public_benchmark_round_asks
            UNION ALL SELECT benchmark_id FROM public_benchmark_round_watches
        ) known WHERE EXISTS (SELECT 1 FROM changed WHERE kind = 'truncate')
    ), withdrawn AS (
        DELETE FROM public_benchmark_rounds r USING targets t
        WHERE r.benchmark_id = t.benchmark_id
    )
    INSERT INTO public_benchmark_round_asks (benchmark_id)
    SELECT benchmark_id FROM targets
    ON CONFLICT (benchmark_id) DO UPDATE SET request_seq = excluded.request_seq;
"""


def _triggers() -> Iterator[str]:
    """Install pass 3, the existing page-key wake and each source's capture."""
    yield _SETTLE + _WITHDRAW + _END
    yield """CREATE TRIGGER pbr_wake AFTER INSERT OR UPDATE
        ON public_benchmark_round_asks FOR EACH ROW
        EXECUTE FUNCTION wake_analyze_page_key_asks()"""
    for table in _SOURCES:
        yield _capture(table)
        for event, transition in _TRANSITIONS.items():
            yield (
                f"CREATE TRIGGER pbr_{event.lower()}_{table} AFTER {event} ON {table} "
                f"{transition} FOR EACH STATEMENT EXECUTE FUNCTION pbr_{table}()"
            )


def upgrade() -> None:
    """Start with requests for live stored pages and no grants."""
    op.create_table(
        "public_benchmark_rounds",
        sa.Column("benchmark_id", sa.Uuid, primary_key=True),
        sa.Column("key", sa.Text, nullable=False),
        sa.Column(
            "page_version",
            sa.Uuid,
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("answer", JSONB, nullable=False),
        sa.Column("generation", sa.BigInteger, nullable=False),
        sa.Column("computed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("request_seq", sa.BigInteger, nullable=False),
    )
    op.create_table(
        "public_benchmark_round_asks",
        sa.Column("benchmark_id", sa.Uuid, primary_key=True),
        sa.Column(
            "request_seq", sa.BigInteger, sa.Identity(cycle=False), nullable=False
        ),
    )
    op.create_table(
        "public_benchmark_round_watches",
        sa.Column("benchmark_id", sa.Uuid, primary_key=True),
        sa.Column("kind", sa.Text, primary_key=True),
        sa.Column("source_id", sa.Uuid, primary_key=True),
    )
    op.create_index(
        "ix_public_benchmark_round_source",
        "public_benchmark_round_watches",
        ["kind", "source_id", "benchmark_id"],
    )
    op.execute("""CREATE TABLE public_benchmark_round_pending (
        txid xid8 NOT NULL DEFAULT pg_current_xact_id(),
        kind text NOT NULL,
        source_id uuid NOT NULL,
        CONSTRAINT pk_public_benchmark_round_pending PRIMARY KEY (txid, kind, source_id)
    )""")
    for ddl in _triggers():
        # bounded: function and trigger definitions for this revision's sources.
        op.execute(ddl)
    # bounded: one outstanding request per existing live public header.
    op.execute("""INSERT INTO public_benchmark_round_asks (benchmark_id)
        SELECT benchmark_id FROM stored_benchmark_rounds
        JOIN custom_benchmarks USING (benchmark_id)
        WHERE visibility = 'public' AND archived_at IS NULL
        AND deletion_started_at IS NULL ON CONFLICT DO NOTHING""")


def downgrade() -> None:
    """Restore the previous marker step and remove the rounds projection."""
    # bounded: restore the pass-3 function from 868a9c4e2d1f.
    op.execute(_SETTLE + _END)
    for table in _SOURCES:
        for event in _TRANSITIONS:
            # bounded: one trigger for this source and event.
            op.execute(f"DROP TRIGGER pbr_{event.lower()}_{table} ON {table}")
        # bounded: one capture function per source.
        op.execute(f"DROP FUNCTION pbr_{table}()")
    for suffix in ("_pending", "_watches", "_asks", "s"):
        op.drop_table(f"public_benchmark_round{suffix}")

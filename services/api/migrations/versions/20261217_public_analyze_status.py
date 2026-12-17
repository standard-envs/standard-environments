"""Store and withdraw shared custom Analyze answers (STA-1034, ADR-0054)."""

from collections.abc import Iterator

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "1034ad5e001a"
down_revision = "e7b4c9a12d38"
branch_labels = None
depends_on = None

#: Each projection lists exactly the fields a change compares, then the ids to
#: notify. Visibility or document changes also withdraw the old answer at commit.
_SOURCES = {
    "custom_benchmarks": (
        "benchmark_id, visibility, archived_at, deletion_started_at",
        "benchmark_id",
    ),
    "custom_benchmark_tasks": ("benchmark_id, task_id", "benchmark_id, task_id"),
    "leaderboard_groups": (
        "custom_benchmark_id, group_id, definition",
        "custom_benchmark_id",
    ),
    "leaderboard_model_settings": ("id, custom_benchmark_id, kind", "id"),
    "analyze_group_stats": (
        "board_id, benchmark_id, group_id, partition_id, computed_at, "
        "trial_ids, run_group_ids, task_ids, is_default",
        "board_id, md5(benchmark_id::text || '/' || group_id::text)::uuid",
    ),
    "analyze_model_stats": (
        "board_id, benchmark_id, settings_id, computed_at, "
        "trial_ids, run_group_ids, task_ids",
        "board_id",
    ),
    "analyze_judge_stats": (
        "board_id, benchmark_id, computed_at, trial_ids, run_group_ids",
        "board_id, md5('judge/' || benchmark_id::text)::uuid",
    ),
    "analyze_board_parts": (
        "board_id, part, digest, CASE WHEN part = '[\"stale\"]' "
        "THEN value->>'why' END AS reason",
        "board_id",
    ),
    "analyze_board_trials": ("board_id, config_key, trial_id", "board_id"),
    "analyze_board_configs": ("board_id, config_key", "board_id"),
    "trials": (
        "trial_id, job_id, task_id, task_digest, owner_only",
        "trial_id, job_id",
    ),
    "trial_outcomes": (
        "trial_id, root_trial_id, outcome_class",
        "trial_id, root_trial_id",
    ),
    "trial_grades": (
        "grade_trial_id, run_trial_id, grading_job_id, reward, status, submitted_at",
        "run_trial_id",
    ),
    "trial_rewards": ("trial_id, dimension, status", "trial_id"),
    "job_env": ("job_id, name, value", "job_id"),
    "job_submissions": (
        "job_id, task_id, retry_of_trial_id, source_agent_job_id, retry_of_job_id, "
        "grading_purpose, purged_at, submitted_at, status, source_evidence_digest, "
        "retained_output_ref, harbor_job_config->'owner_only' AS private, "
        "harbor_job_config->'skill_overlay'->'owner_only' AS skill_private",
        "job_id, retry_of_trial_id",
    ),
    "draft_revision_runs": ("job_id", "job_id"),
    "run_groups": ("group_id, owner_only, custom_benchmark_id", "group_id"),
    "run_group_tasks": ("group_id, task_id", "group_id"),
    "run_group_task_revisions": ("group_id", "group_id"),
    "run_group_jobs": ("group_id, job_id", "job_id"),
    "run_group_attempt_executions": (
        "group_id, job_id, task_id",
        "group_id, job_id",
    ),
    "task_run_returns": ("fork_task_id, parent_task_id", "fork_task_id"),
    "tasks": (
        "task_id, visibility, state, generated_origin, org, name, version, "
        "digest, forked_from_digest",
        "task_id, md5(digest)::uuid",
    ),
    "score_refresh_queue": (
        "task_org, task_name, failed_at IS NOT NULL AS failed",
        "md5(jsonb_build_array(task_org,task_name)::text)::uuid",
    ),
    "analysis_attempts": (
        "analysis_id, position, trial_id, invented_claim_schema, invented_claim",
        "trial_id",
    ),
    "analysis_jobs": ("analysis_id, job_id", "analysis_id"),
    "analyses": (
        "analysis_id, owner_only, public_inputs, group_id, target_kind, status, "
        "created_at, ended_at, skill_overlay_id",
        "analysis_id",
    ),
    "canonical_dataset_tasks": ("dataset_id, task_id", "task_id"),
    "canonical_dataset_publications": ("dataset_id, name", "dataset_id"),
    "dataset_pipeline_runs": (
        "publication_dataset_id, definition_id",
        "publication_dataset_id",
    ),
    "dataset_pipeline_definitions": (
        "definition_id, catalog_dataset_id, family",
        "definition_id",
    ),
}

#: Changes to these sources update status without replacing the document or access.
_STATUS = {
    "score_refresh_queue",
    "trial_outcomes",
    "trial_grades",
    "job_env",
    "analyze_board_trials",
    "analyze_board_configs",
    "analysis_attempts",
    "canonical_dataset_tasks",
    "canonical_dataset_publications",
    "dataset_pipeline_runs",
    "dataset_pipeline_definitions",
}
_TRANSITIONS = {
    "INSERT": "NEW TABLE AS inserted",
    "DELETE": "OLD TABLE AS removed",
    "UPDATE": "OLD TABLE AS removed NEW TABLE AS inserted",
}


def _capture(table: str) -> str:
    """Gather old and new affected ids once per statement, including COPY."""
    columns, ids = _SOURCES[table]
    withdraw = "false" if table in _STATUS else "true"
    predicate = ""
    if table == "analyze_board_parts":
        withdraw = """part <> '["stale"]'"""
        predicate = """WHERE part NOT LIKE '["pageEvidence"%'"""
    old = f"SELECT {columns} FROM removed {predicate}"
    new = f"SELECT {columns} FROM inserted {predicate}"

    def queue(rows: str) -> str:
        """Only the ids and withdrawal bit leave the transition tables."""
        return f"""
        INSERT INTO public_analyze_pending (txid, source_id, withdraw)
        SELECT DISTINCT txid_current(), changed.id, {withdraw} FROM ({rows}) delta
        CROSS JOIN LATERAL unnest(ARRAY[{ids}]) changed(id)
        WHERE changed.id IS NOT NULL ON CONFLICT DO NOTHING;"""

    both = f"({old} EXCEPT ALL {new}) UNION ALL ({new} EXCEPT ALL {old})"
    return f"""CREATE FUNCTION pa_{table}() RETURNS trigger
LANGUAGE plpgsql SET jit = off AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN {queue(new)}
    ELSIF TG_OP = 'DELETE' THEN {queue(old)}
    ELSE {queue(both)}
    END IF;
    IF FOUND THEN
        INSERT INTO public_analyze_markers VALUES (txid_current(), 1)
        ON CONFLICT DO NOTHING;
    END IF;
    RETURN NULL;
END $$"""


_SETTLE = """CREATE FUNCTION settle_public_analyze() RETURNS trigger
LANGUAGE plpgsql SET jit = off AS $$
DECLARE
    changed uuid[];
    withdraw_ids uuid[];
BEGIN
    DELETE FROM public_analyze_markers WHERE txid = NEW.txid AND stage = NEW.stage;
    IF NEW.stage < 5 THEN
        INSERT INTO public_analyze_markers VALUES (NEW.txid, NEW.stage + 1)
        ON CONFLICT DO NOTHING;
        RETURN NULL;
    END IF;
    WITH events AS (
        DELETE FROM public_analyze_pending WHERE txid = NEW.txid
        RETURNING source_id, withdraw
    )
    SELECT array_agg(source_id),
           COALESCE(array_agg(source_id) FILTER (WHERE withdraw), '{}'::uuid[])
    INTO changed, withdraw_ids FROM events;
    IF changed IS NULL THEN RETURN NULL; END IF;
    PERFORM pg_advisory_xact_lock(1034, 1);
    WITH affected AS (
        SELECT i.board_id, i.source_id = ANY(withdraw_ids) AS withdraw
        FROM public_analyze_inputs i
        WHERE i.source_id = ANY(changed)
        UNION ALL
        SELECT board_id, false FROM analyze_group_stats
        WHERE board_id = ANY(changed) OR benchmark_id = ANY(changed)
        UNION ALL
        SELECT board_id, false FROM analyze_model_stats
        WHERE board_id = ANY(changed) OR benchmark_id = ANY(changed)
    ), targets AS (
        SELECT board_id, bool_or(withdraw) AS withdraw FROM affected GROUP BY board_id
    ), closed AS (
        DELETE FROM public_analyze_boards b USING targets t
        WHERE b.board_id = t.board_id AND t.withdraw
    )
    INSERT INTO public_analyze_asks (board_id)
    SELECT board_id FROM targets
    ON CONFLICT (board_id) DO UPDATE SET generation = excluded.generation;
    RETURN NULL;
END $$"""


def triggers() -> Iterator[str]:
    """Install the final settlement and the source projections that request it."""
    yield _SETTLE
    yield """CREATE FUNCTION pa_truncate() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        INSERT INTO public_analyze_pending
            SELECT DISTINCT txid_current(), board_id, true FROM public_analyze_inputs
            ON CONFLICT DO NOTHING;
        INSERT INTO public_analyze_markers VALUES (txid_current(), 1)
            ON CONFLICT DO NOTHING;
        RETURN NULL;
    END $$"""
    yield """CREATE CONSTRAINT TRIGGER public_analyze_marker_step
        AFTER INSERT ON public_analyze_markers DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW EXECUTE FUNCTION settle_public_analyze()"""
    yield """CREATE TRIGGER public_analyze_wake AFTER INSERT OR UPDATE
        ON public_analyze_asks FOR EACH ROW
        EXECUTE FUNCTION wake_analyze_page_key_asks()"""
    for table in _SOURCES:
        yield _capture(table)
        yield (
            f"CREATE TRIGGER pa_truncate_{table} AFTER TRUNCATE ON {table} "
            "FOR EACH STATEMENT EXECUTE FUNCTION pa_truncate()"
        )
        for event, transition in _TRANSITIONS.items():
            yield (
                f"CREATE TRIGGER pa_{event.lower()}_{table} "
                f"AFTER {event} ON {table} REFERENCING {transition} "
                f"FOR EACH STATEMENT EXECUTE FUNCTION pa_{table}()"
            )


def upgrade() -> None:
    """Seed just the requests. The new worker supplies access and status."""
    op.create_table(
        "public_analyze_boards",
        sa.Column("board_id", sa.Uuid, primary_key=True),
        sa.Column("key", sa.Text, nullable=False),
        sa.Column("benchmark_id", sa.Uuid, nullable=False),
        sa.Column("settings_id", sa.Uuid),
        sa.Column("group_id", sa.Uuid),
        sa.Column("partition_id", sa.Text),
        sa.Column("is_default", sa.Boolean, nullable=False),
        sa.Column("computed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("judge_board_id", sa.Uuid),
        sa.Column("judge_computed_at", sa.DateTime(timezone=True)),
        sa.Column("status", JSONB, nullable=False),
    )
    op.create_index(
        "ix_public_analyze_selection",
        "public_analyze_boards",
        ["benchmark_id", "settings_id", "group_id", "partition_id"],
    )
    op.create_table(
        "public_analyze_states",
        sa.Column("board_id", sa.Uuid, primary_key=True),
        sa.Column("key", sa.Text, nullable=False),
        sa.Column("benchmark_id", sa.Uuid, nullable=False),
        sa.Column("settings_id", sa.Uuid),
        sa.Column("group_id", sa.Uuid),
        sa.Column("partition_id", sa.Text),
        sa.Column("is_default", sa.Boolean, nullable=False),
        sa.Column("waiting", sa.Boolean, nullable=False),
    )
    op.create_index(
        "ix_public_analyze_state_selection",
        "public_analyze_states",
        ["benchmark_id", "settings_id", "group_id", "partition_id"],
    )
    op.create_table(
        "public_analyze_inputs",
        sa.Column("source_id", sa.Uuid, primary_key=True),
        sa.Column("board_id", sa.Uuid, primary_key=True),
    )
    op.create_index(
        "ix_public_analyze_inputs_board",
        "public_analyze_inputs",
        ["board_id"],
    )
    op.create_table(
        "public_analyze_asks",
        sa.Column("board_id", sa.Uuid, primary_key=True),
        sa.Column("generation", sa.BigInteger, sa.Identity(), nullable=False),
    )
    op.create_table(
        "public_analyze_pending",
        sa.Column("txid", sa.BigInteger, primary_key=True),
        sa.Column("source_id", sa.Uuid, primary_key=True),
        sa.Column("withdraw", sa.Boolean, primary_key=True),
    )
    op.create_table(
        "public_analyze_markers",
        sa.Column("txid", sa.BigInteger, primary_key=True),
        sa.Column("stage", sa.SmallInteger, primary_key=True),
    )
    for ddl in triggers():
        # bounded: only function and trigger definitions from this revision.
        op.execute(ddl)
    # bounded: one id per existing public main board, no documents or status.
    op.execute("""INSERT INTO public_analyze_asks (board_id)
        SELECT board_id FROM (
            SELECT board_id, benchmark_id FROM analyze_group_stats
            UNION ALL SELECT board_id, benchmark_id FROM analyze_model_stats
        ) m JOIN custom_benchmarks USING(benchmark_id)
        WHERE visibility='public' AND archived_at IS NULL
        AND deletion_started_at IS NULL ON CONFLICT DO NOTHING""")


def downgrade() -> None:
    """Remove only the new projection and its capture."""
    for table in _SOURCES:
        for event in (*_TRANSITIONS, "TRUNCATE"):
            # bounded: one named trigger per source and event in this revision.
            op.execute(f"DROP TRIGGER pa_{event.lower()}_{table} ON {table}")
        op.execute(f"DROP FUNCTION pa_{table}()")
    for suffix in ("markers", "pending", "asks", "inputs", "states", "boards"):
        op.drop_table(f"public_analyze_{suffix}")
    op.execute("DROP FUNCTION pa_truncate()")
    op.execute("DROP FUNCTION settle_public_analyze()")

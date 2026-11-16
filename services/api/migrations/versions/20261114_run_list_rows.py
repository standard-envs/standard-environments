"""Store one row per listed run with its keys and parts, asked for by each commit.
Revision ID: 577af28f5169."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ENUM, JSONB

revision = "577af28f5169"
down_revision = "c7d2e5a19f43"
branch_labels = None
depends_on = None

# Review: "the registry is copied from the service" was shown invalid: a migration is a
# frozen record and cannot import a module that will change after it.
# `test_the_migration_installed_the_registry_and_its_templates` fails when the copies
# drift, so a change to the service's registry needs a new migration.

#: The runs one step reaches from `walked`: the jobs it retries, takes its agent run
#: from, regrades or replaced in a group slot, and the jobs doing that to it.
_LINEAGE_STEP = """
    SELECT s.retry_of_job_id FROM job_submissions s WHERE s.job_id = walked.job_id
    UNION ALL SELECT s.source_agent_job_id FROM job_submissions s
        WHERE s.job_id = walked.job_id
    UNION ALL SELECT t.job_id FROM job_submissions s
        JOIN trials t ON t.trial_id = s.retry_of_trial_id WHERE s.job_id = walked.job_id
    UNION ALL SELECT s.job_id FROM job_submissions s
        WHERE s.retry_of_job_id = walked.job_id
    UNION ALL SELECT s.job_id FROM job_submissions s
        WHERE s.source_agent_job_id = walked.job_id
    UNION ALL SELECT s.job_id FROM trials t
        JOIN job_submissions s ON s.retry_of_trial_id = t.trial_id
        WHERE t.job_id = walked.job_id
    UNION ALL SELECT a.predecessor_job_id FROM run_group_attempt_executions a
        WHERE a.job_id = walked.job_id
    UNION ALL SELECT peer.job_id FROM run_group_attempt_executions a
        JOIN run_group_attempt_executions peer ON peer.slot_id = a.slot_id
        WHERE a.job_id = walked.job_id"""
_GROUP_JOBS = """SELECT m.job_id FROM run_group_jobs m WHERE m.group_id = {group}
    UNION SELECT a.job_id FROM run_group_attempt_executions a
        WHERE a.group_id = {group}"""
#: A task's runs: the submissions naming it, and the imported runs naming none whose
#: trial does, as the calculator reads the task through the trial (`Trial.task_id`).
_TASK_RUNS = """SELECT s.job_id FROM job_submissions s WHERE s.task_id = {task}
    UNION SELECT t.job_id FROM trials t WHERE t.task_id = {task}"""
#: Runs of every version of a task family and of the forks returned to it: what
#: `run_family` counts for a dataset pin and a `family:` key.
_FAMILY_RUNS = f"""SELECT x.job_id FROM tasks v
        CROSS JOIN LATERAL ({_TASK_RUNS.format(task="v.task_id")}) x
        WHERE v.org = {{org}} AND v.name = {{name}}
    UNION SELECT x.job_id FROM task_run_returns f
        CROSS JOIN LATERAL ({_TASK_RUNS.format(task="f.fork_task_id")}) x
        WHERE f.parent_org = {{org}} AND f.parent_name = {{name}}"""
#: Runs of a task and of every task forked from it by digest, which take its reward
#: map row (`reward_keys`), started from the written row's own digest.
_FORK_RUNS = f"""SELECT forked.job_id FROM (WITH RECURSIVE forks(task_id, digest) AS (
            SELECT {{task}}, {{digest}}
            UNION SELECT c.task_id, c.digest FROM forks
                JOIN tasks c ON c.forked_from_digest = forks.digest
        ) SELECT x.job_id FROM forks
            CROSS JOIN LATERAL ({_TASK_RUNS.format(task="forks.task_id")}) x) forked"""
_TASK_LINE = f"""{_FAMILY_RUNS.format(org="{p}.org", name="{p}.name")}
        UNION {_FORK_RUNS.format(task="{p}.task_id", digest="{p}.digest")}"""
#: Runs of a dataset's members, their families and their forks.
_MEMBER_RUNS = f"""SELECT f.job_id FROM canonical_dataset_tasks d
        JOIN tasks p ON p.task_id = d.task_id
        CROSS JOIN LATERAL ({_TASK_LINE.format(p="p")}) f
        WHERE d.dataset_id = {{dataset}}"""
#: Every run in every round of one task review: their counts and leader move together.
_REVIEW_OF = """SELECT x.job_id FROM human_review_collections peer
        JOIN human_review_samples x ON x.collection_id = peer.collection_id
        WHERE peer.scope_key = {scope} AND peer.task_org = {org}
            AND peer.task_name = {name}"""
_REVIEW_RUNS = f"""SELECT x.job_id FROM human_review_collections c
        CROSS JOIN LATERAL ({
    _REVIEW_OF.format(scope="c.scope_key", org="c.task_org", name="c.task_name")
}) x
        WHERE c.collection_id = {{collection}}"""
_JOB_REVIEWS = f"""SELECT x.job_id FROM human_review_samples mine
        CROSS JOIN LATERAL ({_REVIEW_RUNS.format(collection="mine.collection_id")}) x
        WHERE mine.job_id = {{job}}"""
_TRIAL_JOBS = "SELECT t.job_id FROM trials t WHERE t.trial_id = {trial}"
_ROW_JOB = "SELECT {r}.job_id"

#: `run_list_rows.ASK_TABLES` frozen as installed here (`test_run_list_rows.py` ties the
#: two): per table read, the runs a written row `{r}` asks for and its read columns.
ASK_TABLES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    (
        "job_submissions",
        # A deleted row's parents are gone from the table, so it names them itself.
        f"""SELECT {{r}}.job_id UNION ALL SELECT {{r}}.retry_of_job_id
        UNION ALL SELECT {{r}}.source_agent_job_id
        UNION ALL {_TRIAL_JOBS.format(trial="{r}.retry_of_trial_id")}
        UNION ALL {_JOB_REVIEWS.format(job="{r}.job_id")}""",
        (
            "attempts",
            "cancel_requested_at",
            "environment",
            "estimated_usd",
            "external_ref",
            "failure_reason",
            "failure_retryable",
            "failure_stage",
            "finished_at",
            "grading_purpose",
            "harbor_job_config",
            "kind",
            "last_error",
            "purged_at",
            "retry_of_job_id",
            "retry_of_trial_id",
            "source_agent_job_id",
            "started_at",
            "status",
            "submitted_at",
            "submitted_by",
            "task_id",
            "terminal_status",
            "wait_reason",
        ),
    ),
    (
        "jobs",
        _ROW_JOB,
        (
            "cost_usd",
            "harbor_payload",
            "n_cache_tokens",
            "n_cancelled_trials",
            "n_completed_trials",
            "n_errored_trials",
            "n_input_tokens",
            "n_output_tokens",
            "n_pending_trials",
            "n_running_trials",
            "n_total_trials",
        ),
    ),
    ("job_env", _ROW_JOB, ("value",)),
    ("job_outcomes", _ROW_JOB, ("best_display_reward", "solved")),
    (
        "job_gateway_routes",
        _ROW_JOB,
        (
            "deployment_alias",
            "model",
            "model_default_reasoning_effort",
            "model_load_cache_type_kv",
            "model_load_gpu_memory_mode",
            "model_load_llama_extra_args",
            "model_load_speculative_type",
            "model_parallel_slots",
            "model_quantization",
            "model_sampling_reasoning",
            "model_sampling_temperature",
            "model_sampling_top_k",
            "model_sampling_top_p",
            "model_supports_reasoning",
        ),
    ),
    ("draft_revision_runs", _ROW_JOB, ()),
    (
        "trials",
        _ROW_JOB,
        (
            "cost_measurement_source",
            "cost_usd",
            "evaluation_config",
            "evaluation_config_digest",
            "evaluation_config_unrecorded",
            "exception_type",
            "finished_at",
            "harbor_payload",
            "job_id",
            "n_output_tokens",
            "owner_only",
            "started_at",
            "submitted_by",
            "task_id",
        ),
    ),
    ("trial_rewards", _TRIAL_JOBS.format(trial="{r}.trial_id"), ("status", "value")),
    (
        "trial_grades",
        f"""{_TRIAL_JOBS.format(trial="{r}.grade_trial_id")}
        UNION ALL {_TRIAL_JOBS.format(trial="{r}.run_trial_id")}""",
        ("run_trial_id",),
    ),
    (
        "tasks",
        _TASK_LINE.format(p="{r}"),
        (
            "digest",
            "forked_from_digest",
            "name",
            "org",
            "state",
            "title",
            "version",
            "visibility",
        ),
    ),
    (
        "task_run_returns",
        f"""{_TASK_RUNS.format(task="{r}.fork_task_id")}
        UNION {_FAMILY_RUNS.format(org="{r}.parent_org", name="{r}.parent_name")}""",
        (
            "fork_digest",
            "parent_name",
            "parent_org",
            "parent_task_id",
            "parent_version",
        ),
    ),
    (
        "canonical_dataset_tasks",
        f"""SELECT f.job_id FROM tasks p
        CROSS JOIN LATERAL ({_TASK_LINE.format(p="p")}) f
        WHERE p.task_id = {{r}}.task_id""",
        ("task_id",),
    ),
    ("datasets", _MEMBER_RUNS.format(dataset="{r}.dataset_id"), ("name",)),
    (
        "canonical_dataset_publications",
        _MEMBER_RUNS.format(dataset="{r}.dataset_id"),
        ("name",),
    ),
    (
        "dataset_pipeline_runs",
        _MEMBER_RUNS.format(dataset="{r}.publication_dataset_id"),
        ("definition_id", "publication_dataset_id"),
    ),
    (
        "dataset_pipeline_definitions",
        f"""SELECT x.job_id FROM dataset_pipeline_runs pr CROSS JOIN LATERAL ({
            _MEMBER_RUNS.format(dataset="pr.publication_dataset_id")
        }) x WHERE pr.definition_id = {{r}}.definition_id""",
        ("catalog_dataset_id", "family"),
    ),
    ("custom_benchmark_tasks", _TASK_RUNS.format(task="{r}.task_id"), ("task_id",)),
    (
        "skill2env_task_origins",
        # An unapproved task keys every run of each group holding it (unapproved_group).
        f"""{_TASK_RUNS.format(task="{r}.task_id")}
        UNION SELECT g.job_id FROM run_group_tasks t
        CROSS JOIN LATERAL ({_GROUP_JOBS.format(group="t.group_id")}) g
        WHERE t.task_id = {{r}}.task_id""",
        ("security_approved_at",),
    ),
    (
        "run_groups",
        _GROUP_JOBS.format(group="{r}.group_id"),
        ("custom_benchmark_id", "owner_only"),
    ),
    ("run_group_jobs", _ROW_JOB, ("group_id", "task_id")),
    ("run_group_task_revisions", _GROUP_JOBS.format(group="{r}.group_id"), ()),
    (
        "run_group_tasks",
        _GROUP_JOBS.format(group="{r}.group_id"),
        ("machine_result_role", "review_snapshot", "task_id"),
    ),
    (
        "run_group_attempt_slots",
        """SELECT a.job_id FROM run_group_attempt_executions a
        WHERE a.slot_id = {r}.slot_id""",
        ("task_id",),
    ),
    (
        "run_group_attempt_executions",
        "SELECT {r}.job_id UNION ALL SELECT {r}.predecessor_job_id",
        ("group_id", "job_id", "predecessor_job_id", "task_id"),
    ),
    (
        "run_group_attempt_current_executions",
        """SELECT {r}.job_id UNION ALL SELECT a.job_id
        FROM run_group_attempt_executions a WHERE a.slot_id = {r}.slot_id""",
        ("job_id", "updated_at"),
    ),
    (
        "human_review_collections",
        # Read from the row itself, so a deleted round still asks the rounds left.
        f"""{
            _REVIEW_OF.format(
                scope="{r}.scope_key", org="{r}.task_org", name="{r}.task_name"
            )
        }
        UNION SELECT held.job_id FROM jsonb_array_elements({{r}}.coverage) entry
        JOIN run_group_attempt_current_executions held
            ON held.slot_id::text = entry.value ->> 'slot_id'""",
        ("coverage", "scope_key", "task_name", "task_org", "updated_at"),
    ),
    (
        "human_review_samples",
        f"""SELECT {{r}}.job_id
        UNION {_REVIEW_RUNS.format(collection="{r}.collection_id")}""",
        ("collection_id", "job_id", "slot_id"),
    ),
    (
        "human_review_presentations",
        _REVIEW_RUNS.format(collection="{r}.collection_id"),
        ("revision",),
    ),
    (
        "human_review_candidates",
        _REVIEW_RUNS.format(collection="{r}.collection_id"),
        ("presentation_id", "sample_id"),
    ),
    (
        "human_review_decisions",
        f"""SELECT x.job_id FROM human_review_presentations p
        CROSS JOIN LATERAL ({_REVIEW_RUNS.format(collection="p.collection_id")}) x
        WHERE p.presentation_id = {{r}}.presentation_id""",
        (
            "outcome",
            "presentation_id",
            "revision",
            "selected_candidate_ids",
            "shown_task_ids",
        ),
    ),
)


def _walk(seeds: str) -> str:
    """Ask for every run *seeds* selects and every run its steps reach, at once and once
    per run in the commit: a share follows a lineage down, a regrade moves it up."""
    return f"""WITH RECURSIVE lineage(job_id) AS (
        SELECT seed.job_id FROM ({seeds}) AS seed(job_id)
        UNION
        SELECT step.job_id FROM lineage walked
        CROSS JOIN LATERAL ({_LINEAGE_STEP}) AS step(job_id)
        WHERE step.job_id IS NOT NULL
    )
    INSERT INTO run_list_asks (job_id)
    SELECT job_id FROM lineage WHERE job_id IS NOT NULL
    ON CONFLICT (job_id, asked_in) DO NOTHING"""


def ask_sql(
    table: str, key: tuple[str, ...], seeds: str, columns: tuple[str, ...]
) -> tuple[str, ...]:
    """The table's ask function and triggers, all per statement and set-based: an insert
    or delete asks from its rows, an update from each row left with no twin."""
    # Postgres refuses `UPDATE OF` with transition tables, so an update asks from each
    # row whose twin (same key and *columns*) is missing on the other side.
    each = """SELECT asked.job_id FROM {rows} r
        CROSS JOIN LATERAL ({seeds}) AS asked(job_id)"""
    seeds = seeds.format(r="r")
    old, new = (f"ask_{side}_rows" for side in ("old", "new"))
    update = "NULL"
    if columns:

        def moved(rows: str, side: str, other: str) -> str:
            """The *rows* with no row of *other* on the same key and *columns*."""
            on_key = " AND ".join(f"twin.{k} = {side}.{k}" for k in key)
            theirs = ", ".join(f"twin.{c}" for c in columns)
            mine = ", ".join(f"{side}.{c}" for c in columns)
            return f"""(SELECT {side}.* FROM {rows} {side} WHERE NOT EXISTS (
        SELECT 1 FROM {other} twin WHERE {on_key}
            AND ROW({theirs}) IS NOT DISTINCT FROM ROW({mine})))"""

        update = _walk(
            f"{each.format(rows=moved(old, 'o', new), seeds=seeds)}"
            f"\n        UNION {each.format(rows=moved(new, 'n', old), seeds=seeds)}"
        )
    triggers = [
        ("insert", "INSERT", f"NEW TABLE AS {new}"),
        ("delete", "DELETE", f"OLD TABLE AS {old}"),
    ]
    if columns:
        triggers.append(("update", "UPDATE", f"OLD TABLE AS {old} NEW TABLE AS {new}"))
    return (
        f"""CREATE FUNCTION run_list_ask_{table}() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        {_walk(each.format(rows=new, seeds=seeds))};
    ELSIF TG_OP = 'DELETE' THEN
        {_walk(each.format(rows=old, seeds=seeds))};
    ELSE
        {update};
    END IF;
    RETURN NULL;
END;
$$""",
        *(
            f"""CREATE TRIGGER run_list_ask_{name} AFTER {event} ON {table}
    REFERENCING {rows} FOR EACH STATEMENT EXECUTE FUNCTION run_list_ask_{table}()"""
            for name, event, rows in triggers
        ),
    )


#: Asked tables, fewest rows written first (18-day production sample, 2026-11-15):
#: CREATE TRIGGER blocks a table's writers until commit. Unlisted tables wrote fewer.
TRIGGER_ORDER = (
    "jobs",
    "job_env",
    "trial_rewards",
    "trials",
    "canonical_dataset_tasks",
    "dataset_pipeline_definitions",
    "trial_grades",
    "job_outcomes",
    "job_submissions",
    "tasks",
)
_WRITTEN = {table: rank for rank, table in enumerate(TRIGGER_ORDER)}

#: Each asked table's key, which the update trigger matches old to new rows on: its
#: primary key, but for the member table whose deferrable one a reorder permutes.
ASK_KEYS: dict[str, tuple[str, ...]] = {
    "job_submissions": ("job_id",),
    "jobs": ("job_id",),
    "job_env": ("job_id", "name"),
    "job_outcomes": ("job_id", "task_org", "task_name"),
    "job_gateway_routes": ("job_id",),
    "draft_revision_runs": ("job_id",),
    "trials": ("trial_id",),
    "trial_rewards": ("trial_id", "dimension"),
    "trial_grades": ("grade_trial_id",),
    "tasks": ("task_id",),
    "task_run_returns": ("fork_task_id",),
    "canonical_dataset_tasks": ("dataset_id", "ordinal"),
    "datasets": ("dataset_id",),
    "canonical_dataset_publications": ("dataset_id",),
    "dataset_pipeline_runs": ("run_id",),
    "dataset_pipeline_definitions": ("definition_id",),
    "custom_benchmark_tasks": ("benchmark_id", "task_id"),
    "skill2env_task_origins": ("task_id",),
    "run_groups": ("group_id",),
    "run_group_jobs": ("job_id",),
    "run_group_task_revisions": ("group_id", "task_id"),
    "run_group_tasks": ("group_id", "ordinal"),
    "run_group_attempt_slots": ("slot_id",),
    "run_group_attempt_executions": ("slot_id", "attempt_number"),
    "run_group_attempt_current_executions": ("slot_id",),
    "human_review_collections": ("collection_id",),
    "human_review_samples": ("sample_id",),
    "human_review_presentations": ("presentation_id",),
    "human_review_candidates": ("candidate_id",),
    "human_review_decisions": ("presentation_id", "revision"),
}


def upgrade() -> None:
    """Add the ask triggers, busiest table last, then the stored rows, their keys and
    parts, the ask queue and its wake."""
    # The key from `run_list_rows` to `job_submissions` locks it like a trigger does.
    for table, seeds, columns in sorted(
        ASK_TABLES, key=lambda ask: _WRITTEN.get(ask[0], -1)
    ):
        for statement in ask_sql(table, ASK_KEYS[table], seeds, columns):
            op.execute(statement)
    op.create_table(
        "run_list_rows",
        sa.Column(
            "job_id",
            sa.Uuid(),
            sa.ForeignKey("job_submissions.job_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("row", JSONB(), nullable=False),
        sa.Column("submitted_by", sa.Text(), nullable=True),
        sa.Column("submitted_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", ENUM(name="run_status", create_type=False), nullable=False),
        sa.Column("status_rank", sa.SmallInteger(), nullable=False),
        sa.Column("has_reward", sa.Boolean(), nullable=False),
        sa.Column("best_reward", sa.Float(), nullable=True),
        sa.Column("task_id", sa.Uuid(), nullable=True),
        sa.Column("grouped", sa.Boolean(), nullable=False),
        sa.Column("graded", sa.Boolean(), nullable=False),
        sa.Column("purged", sa.Boolean(), nullable=False),
        sa.Column("live_check", sa.Boolean(), nullable=False),
        sa.Column("search_text", sa.Text(), nullable=False),
        sa.Column("search_fields", sa.ARRAY(sa.Text()), nullable=False),
        sa.Column("digest", sa.Text(), nullable=False),
        sa.Column("shape", sa.Text(), nullable=False),
        sa.Column(
            "computed_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )
    op.create_index(
        "ix_run_list_rows_submitted",
        "run_list_rows",
        [sa.text("submitted_at DESC"), sa.text("job_id DESC")],
    )
    op.create_index(
        "ix_run_list_rows_status_rank", "run_list_rows", ["status_rank", "job_id"]
    )
    op.create_index(
        "ix_run_list_rows_reward",
        "run_list_rows",
        ["has_reward", "best_reward", "job_id"],
    )
    op.create_index("ix_run_list_rows_task_id", "run_list_rows", ["task_id"])
    op.create_index(
        "ix_run_list_rows_active",
        "run_list_rows",
        [sa.text("submitted_at DESC")],
        postgresql_where=sa.text("status IN ('pending', 'running')"),
    )
    op.create_index(
        "ix_run_list_rows_search_text",
        "run_list_rows",
        ["search_text"],
        postgresql_using="gin",
        postgresql_ops={"search_text": "gin_trgm_ops"},
    )
    op.create_table(
        "run_list_keys",
        sa.Column(
            "job_id",
            sa.Uuid(),
            sa.ForeignKey("run_list_rows.job_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("key", sa.Text(), primary_key=True),
    )
    op.create_index("ix_run_list_keys_key", "run_list_keys", ["key", "job_id"])
    op.create_table(
        "run_list_parts",
        sa.Column(
            "job_id",
            sa.Uuid(),
            sa.ForeignKey("run_list_rows.job_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("part", sa.Text(), primary_key=True),
        sa.Column("key", sa.Text(), primary_key=True),
        sa.Column("body", JSONB(), nullable=False),
    )
    op.create_index("ix_run_list_parts_key", "run_list_parts", ["key", "job_id"])
    op.create_table(
        "run_list_asks",
        sa.Column(
            "ask_id", sa.BigInteger(), sa.Identity(always=True), primary_key=True
        ),
        sa.Column("job_id", sa.Uuid(), nullable=False),
        sa.Column(
            "asked_in",
            sa.BigInteger(),
            nullable=False,
            server_default=sa.text("(pg_current_xact_id()::text::bigint)"),
        ),
        sa.UniqueConstraint("job_id", "asked_in"),
    )
    op.execute("""
        CREATE FUNCTION wake_run_list_rows() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF EXISTS (SELECT 1 FROM new_asks) THEN
                PERFORM pg_notify('ge_live_changes', 'queue:run-list');
            END IF;
            RETURN NULL;
        END;
        $$;
    """)
    op.execute("""
        CREATE TRIGGER run_list_asks_wake
        AFTER INSERT ON run_list_asks REFERENCING NEW TABLE AS new_asks
        FOR EACH STATEMENT EXECUTE FUNCTION wake_run_list_rows()
    """)


def downgrade() -> None:
    """Drop the triggers and the four tables; nothing reads them yet."""
    for table, _seeds, columns in ASK_TABLES:
        for event in ("insert", "delete", "update")[: 3 if columns else 2]:
            op.execute(f"DROP TRIGGER run_list_ask_{event} ON {table}")
        op.execute(f"DROP FUNCTION run_list_ask_{table}()")
    op.execute("DROP TRIGGER run_list_asks_wake ON run_list_asks")
    op.execute("DROP FUNCTION wake_run_list_rows()")
    op.drop_table("run_list_asks")
    op.drop_table("run_list_parts")
    op.drop_table("run_list_keys")
    op.drop_table("run_list_rows")

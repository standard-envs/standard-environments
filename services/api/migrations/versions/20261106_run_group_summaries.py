"""Store one read per run group, with an ask appended in each commit that changes it."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "e7a2c4b8d15f"
down_revision = "d4f7a1c93e2b"
branch_labels = None
depends_on = None

_DIRECT = """SELECT m.group_id FROM run_group_jobs m WHERE m.job_id = {job}
    UNION SELECT a.group_id FROM run_group_attempt_executions a
    WHERE a.job_id = {job}"""
_REPLACED = """SELECT m.group_id FROM trials t
        JOIN run_group_jobs m ON m.job_id = t.job_id WHERE t.trial_id = {trial}
    UNION SELECT a.group_id FROM trials t
        JOIN run_group_attempt_executions a ON a.job_id = t.job_id
        WHERE t.trial_id = {trial}"""
#: A job's groups, and those of the trial it regrades: a regrade runs in no group but
#: moves its void and no-answer counts.
_JOB_GROUPS = f"{_DIRECT} UNION " + _REPLACED.format(
    trial="(SELECT s.retry_of_trial_id FROM job_submissions s WHERE s.job_id = {job})"
)

#: One row per table the calculator reads: the groups a written row `r` belongs to and
#: the columns it reads. The next table is one more row here.
ASK_TABLES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    (
        "run_groups",
        "SELECT r.group_id",
        (
            "dataset_id",
            "custom_benchmark_id",
            "dataset_manifest_digest",
            "task_set_digest",
            "comparison_fingerprint_version",
            "comparison_fingerprint_digest",
            "comparison_id",
            "selected_task_count",
            "total_task_count",
            "target_count",
            "n_attempts",
            "retry_max_retries",
            "retry_spend_ceiling_usd",
            "planned_trial_count",
            "submitted_by",
            "cancel_requested_at",
            "paused_at",
            "environment",
            "max_concurrency",
            "sandbox_project_id",
            "owner_only",
        ),
    ),
    ("run_group_jobs", "SELECT r.group_id", ()),
    ("run_group_attempt_slots", "SELECT r.group_id", ()),
    ("run_group_attempt_initial_jobs", "SELECT r.group_id", ()),
    # A draft runs in its base task's slot, so its delete (`draft_deletion._remove`)
    # removes this row long after the launch while the group and its child stay.
    ("run_group_task_revisions", "SELECT r.group_id", ()),
    (
        "run_group_attempt_executions",
        "SELECT r.group_id",
        ("job_id", "replaces_trial_id"),
    ),
    (
        "run_group_attempt_current_executions",
        "SELECT s.group_id FROM run_group_attempt_slots s WHERE s.slot_id = r.slot_id",
        ("job_id",),
    ),
    (
        "run_group_placement_decisions",
        "SELECT r.group_id",
        (
            "region",
            "machine_type",
            "quota_paced_metric",
            "quota_paced_headroom",
            "quota_paced_limit",
            "quota_paced_wave_size",
            "quota_paced_group_size",
        ),
    ),
    # Only a group with queued or running work reports a stockout. One mark reaches up
    # to 154 decisions and 3 groups had open work (production, 2026-11-06).
    (
        "gcp_zone_stockouts",
        """SELECT d.group_id FROM run_group_placement_decisions d
           JOIN run_group_attempt_slots s ON s.group_id = d.group_id
           JOIN run_group_attempt_current_executions c ON c.slot_id = s.slot_id
           JOIN job_submissions j ON j.job_id = c.job_id
           WHERE d.machine_type = r.machine_type AND r.zone LIKE d.region || '-%'
             AND j.status IN ('pending', 'running')""",
        ("observed_at",),
    ),
    (
        "job_submissions",
        _DIRECT.format(job="r.job_id")
        + " UNION "
        + _REPLACED.format(trial="r.retry_of_trial_id"),
        (
            "status",
            "terminal_status",
            "last_error",
            "environment",
            "external_ref",
            "wait_reason",
            "harbor_job_config",
            "credential_source",
            "source_agent_job_id",
            "retry_of_trial_id",
            "grading_purpose",
            "submitted_at",
            "purged_at",
        ),
    ),
    (
        "jobs",
        _JOB_GROUPS.format(job="r.job_id"),
        ("cost_usd", "harbor_payload", "n_total_trials", "started_at", "finished_at"),
    ),
    (
        "trials",
        _JOB_GROUPS.format(job="r.job_id"),
        (
            "job_id",
            "exception_type",
            "finished_at",
            "harbor_payload",
            "cost_usd",
            "cost_measurement_source",
            "n_output_tokens",
        ),
    ),
    (
        "trial_rewards",
        _JOB_GROUPS.format(
            job="(SELECT t.job_id FROM trials t WHERE t.trial_id = r.trial_id)"
        ),
        ("dimension", "status"),
    ),
)


def _function(table: str, groups: str) -> str:
    """The table's statement ask: one ask per group per insert or delete, however many
    rows it wrote; each commit appends, so no ask waits on another."""
    return f"""
CREATE FUNCTION run_group_ask_{table}() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        INSERT INTO run_group_summary_asks (group_id)
        SELECT DISTINCT asked.group_id FROM ask_old_rows r
        CROSS JOIN LATERAL ({groups}) AS asked(group_id)
        WHERE asked.group_id IS NOT NULL;
    ELSE
        INSERT INTO run_group_summary_asks (group_id)
        SELECT DISTINCT asked.group_id FROM ask_new_rows r
        CROSS JOIN LATERAL ({groups}) AS asked(group_id)
        WHERE asked.group_id IS NOT NULL;
    END IF;
    RETURN NULL;
END;
$$;
"""


def _update_function(table: str, groups: str) -> str:
    """The table's row ask for an update of a column the calculator reads, which only
    the rows whose columns moved fire."""
    return f"""
CREATE FUNCTION run_group_ask_update_{table}() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    r {table}%ROWTYPE;
BEGIN
    r := NEW;
    INSERT INTO run_group_summary_asks (group_id)
    SELECT DISTINCT asked.group_id FROM ({groups}) AS asked(group_id)
    WHERE asked.group_id IS NOT NULL;
    RETURN NULL;
END;
$$;
"""


def upgrade() -> None:
    """Add the stored row, the ask queue, its wake and one ask trigger per table."""
    op.create_table(
        "run_group_summaries",
        sa.Column(
            "group_id",
            sa.Uuid(),
            sa.ForeignKey("run_groups.group_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("dataset_id", sa.Uuid(), nullable=True),
        sa.Column("custom_benchmark_id", sa.Uuid(), nullable=True),
        sa.Column("submitted_by", sa.Text(), nullable=False),
        sa.Column("owner_only", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("summary", JSONB(), nullable=False),
        sa.Column("detail", JSONB(), nullable=False),
        sa.Column("digest", sa.Text(), nullable=False),
        sa.Column("shape", sa.Text(), nullable=False),
        sa.Column(
            "computed_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )
    op.create_table(
        "run_group_summary_asks",
        sa.Column(
            "ask_id", sa.BigInteger(), sa.Identity(always=True), primary_key=True
        ),
        sa.Column("group_id", sa.Uuid(), nullable=False),
    )
    op.create_index(
        "ix_run_group_summary_asks_group_id", "run_group_summary_asks", ["group_id"]
    )
    op.execute("""
        CREATE FUNCTION wake_run_group_summaries() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            PERFORM pg_notify('ge_live_changes', 'queue:run-group-summaries');
            RETURN NULL;
        END;
        $$;
    """)
    op.execute("""
        CREATE TRIGGER run_group_summary_asks_wake
        AFTER INSERT ON run_group_summary_asks
        FOR EACH ROW EXECUTE FUNCTION wake_run_group_summaries()
    """)
    # A page re-reads on the job's commit, before the pass moves the row, so the row's
    # own write brings it the new numbers: at most once per spacing gap for each group.
    op.execute("""
        CREATE FUNCTION live_change_run_group_summaries() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            PERFORM pg_notify('ge_live_changes', 'run_group:' || NEW.group_id);
            PERFORM pg_notify('ge_live_changes', 'user_runs:' || NEW.submitted_by);
            RETURN NULL;
        END;
        $$;
    """)
    op.execute("""
        CREATE TRIGGER live_change_write
        AFTER INSERT OR UPDATE OF digest ON run_group_summaries
        FOR EACH ROW EXECUTE FUNCTION live_change_run_group_summaries()
    """)
    for table, groups, columns in ASK_TABLES:
        op.execute(_function(table, groups))
        op.execute(
            f"""CREATE TRIGGER run_group_ask_insert AFTER INSERT ON {table}
                REFERENCING NEW TABLE AS ask_new_rows
                FOR EACH STATEMENT EXECUTE FUNCTION run_group_ask_{table}()"""
        )
        op.execute(
            f"""CREATE TRIGGER run_group_ask_delete AFTER DELETE ON {table}
                REFERENCING OLD TABLE AS ask_old_rows
                FOR EACH STATEMENT EXECUTE FUNCTION run_group_ask_{table}()"""
        )
        if columns:
            old = ", ".join(f"OLD.{column}" for column in columns)
            new = ", ".join(f"NEW.{column}" for column in columns)
            op.execute(_update_function(table, groups))
            op.execute(
                f"""CREATE TRIGGER run_group_ask_update AFTER UPDATE ON {table}
                    FOR EACH ROW WHEN (({old}) IS DISTINCT FROM ({new}))
                    EXECUTE FUNCTION run_group_ask_update_{table}()"""
            )


def downgrade() -> None:
    """Drop the triggers and both tables; REST calculates until the next upgrade."""
    for table, _groups, columns in ASK_TABLES:
        if columns:
            op.execute(f"DROP TRIGGER run_group_ask_update ON {table}")
            op.execute(f"DROP FUNCTION run_group_ask_update_{table}()")
        op.execute(f"DROP TRIGGER run_group_ask_delete ON {table}")
        op.execute(f"DROP TRIGGER run_group_ask_insert ON {table}")
        op.execute(f"DROP FUNCTION run_group_ask_{table}()")
    op.execute("DROP TRIGGER run_group_summary_asks_wake ON run_group_summary_asks")
    op.execute("DROP FUNCTION wake_run_group_summaries()")
    op.execute("DROP TRIGGER live_change_write ON run_group_summaries")
    op.execute("DROP FUNCTION live_change_run_group_summaries()")
    op.drop_table("run_group_summary_asks")
    op.drop_table("run_group_summaries")

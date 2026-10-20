"""Stored trial, grade and job outcomes with a same-transaction refresh queue."""

import sqlalchemy as sa
from alembic import op

revision = "a7c3e9b14d20"
down_revision = "f62c8a1d93b0"
branch_labels = None
depends_on = None

#: Per source: how its changed rows (`changed`) name task families, and the columns
#: an UPDATE must touch to matter, so lease and progress writes queue nothing.
SOURCES = {
    "trials": (
        "SELECT t.org, t.name FROM changed c JOIN tasks t ON t.task_id = c.task_id",
        "trial_id, job_id, task_id, task_digest, exception_type, started_at,"
        " finished_at, cost_usd, n_input_tokens, n_cache_tokens, n_output_tokens,"
        " harbor_payload, evaluation_config, evaluation_config_digest",
    ),
    "trial_rewards": (
        "SELECT t.org, t.name FROM changed c JOIN trials r ON r.trial_id = c.trial_id"
        " JOIN tasks t ON t.task_id = r.task_id",
        "trial_id, dimension, value, status",
    ),
    # A job reaches its families through task_id or, for imports with none, its trials.
    "job_submissions": (
        "SELECT t.org, t.name FROM changed c JOIN tasks t ON t.task_id = c.task_id"
        " UNION SELECT t.org, t.name FROM changed c"
        " JOIN trials r ON r.job_id = c.job_id"
        " JOIN tasks t ON t.task_id = r.task_id",
        "job_id, kind, task_id, status, submitted_by, submitted_at, started_at,"
        " purged_at, retry_of_job_id, retry_of_trial_id, source_agent_job_id",
    ),
    "jobs": (
        "SELECT t.org, t.name FROM changed c JOIN job_submissions j"
        " ON j.job_id = c.job_id JOIN tasks t ON t.task_id = j.task_id"
        " UNION SELECT t.org, t.name FROM changed c"
        " JOIN trials r ON r.job_id = c.job_id"
        " JOIN tasks t ON t.task_id = r.task_id",
        "job_id, n_total_trials",
    ),
    "tasks": ("SELECT c.org, c.name FROM changed c", "task_id, org, name, version"),
    "run_group_attempt_executions": (
        "SELECT t.org, t.name FROM changed c JOIN tasks t ON t.task_id = c.task_id",
        "task_id, job_id, predecessor_job_id, attempt_number",
    ),
    "cli_job_imports": (
        "SELECT t.org, t.name FROM changed c"
        " JOIN tasks t ON t.task_id = c.canonical_task_id",
        "source_trial_id, canonical_task_id, projection_kind",
    ),
}

QUEUE = """
CREATE FUNCTION queue_score_refresh() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE rows_sql text; changed boolean;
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
 EXECUTE format($query$
  WITH changed AS (%s), families AS (%s)
  INSERT INTO score_refresh_queue(task_org, task_name)
   SELECT DISTINCT org, name FROM families WHERE org IS NOT NULL
 $query$, rows_sql, TG_ARGV[0]);
 RETURN NULL;
END $$;
"""


def upgrade() -> None:
    """Create the stored outcomes, queue every family with runs, and install the
    triggers that keep them current."""
    op.create_table(
        "trial_outcomes",
        sa.Column("trial_id", sa.Uuid(), nullable=False),
        sa.Column("job_id", sa.Uuid(), nullable=False),
        sa.Column("task_id", sa.Uuid(), nullable=False),
        sa.Column("task_org", sa.Text(), nullable=False),
        sa.Column("task_name", sa.Text(), nullable=False),
        sa.Column("task_version", sa.Integer(), nullable=False),
        sa.Column("task_digest", sa.Text(), nullable=True),
        sa.Column("root_trial_id", sa.Uuid(), nullable=False),
        sa.Column("authoritative", sa.Boolean(), nullable=False),
        sa.Column("eligible", sa.Boolean(), nullable=False),
        sa.Column("outcome_class", sa.Text(), nullable=False),
        sa.Column("no_answer", sa.Boolean(), nullable=False),
        sa.Column("score_reward", sa.Float(), nullable=True),
        sa.Column("display_reward", sa.Float(), nullable=True),
        sa.Column("evaluation_config_digest", sa.Text(), nullable=True),
        sa.Column("contributor_user_id", sa.Text(), nullable=True),
        sa.Column("order_started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("root_agent_job_id", sa.Uuid(), nullable=True),
        sa.Column("root_finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("cost_usd", sa.Float(), nullable=True),
        sa.Column("runtime_seconds", sa.Float(), nullable=True),
        sa.Column("is_imported", sa.Boolean(), nullable=True),
        sa.Column("attempt_count", sa.Integer(), nullable=True),
        sa.Column("retained_total_trajectories", sa.BigInteger(), nullable=True),
        sa.Column("retained_observed_trajectories", sa.BigInteger(), nullable=True),
        sa.Column("retained_estimated_trajectories", sa.BigInteger(), nullable=True),
        sa.Column("retained_estimated_cost_usd", sa.Float(), nullable=True),
        sa.Column("retained_known_prompt_tokens", sa.BigInteger(), nullable=True),
        sa.Column(
            "retained_prompt_tokens_covered_trajectories",
            sa.BigInteger(),
            nullable=True,
        ),
        sa.Column("retained_known_cached_tokens", sa.BigInteger(), nullable=True),
        sa.Column(
            "retained_cached_tokens_covered_trajectories",
            sa.BigInteger(),
            nullable=True,
        ),
        sa.Column("retained_known_completion_tokens", sa.BigInteger(), nullable=True),
        sa.Column(
            "retained_completion_tokens_covered_trajectories",
            sa.BigInteger(),
            nullable=True,
        ),
        sa.Column("retained_known_cost_usd", sa.Float(), nullable=True),
        sa.Column(
            "retained_cost_usd_covered_trajectories", sa.BigInteger(), nullable=True
        ),
        sa.Column(
            "projected_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "outcome_class IN ('failed','void','scored','unscored')",
            name=op.f("ck_trial_outcomes_outcome_class"),
        ),
        sa.ForeignKeyConstraint(
            ["trial_id"],
            ["trials.trial_id"],
            name=op.f("fk_trial_outcomes_trial_id"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("trial_id", name=op.f("pk_trial_outcomes")),
    )
    op.create_index(
        "ix_trial_outcomes_family", "trial_outcomes", ["task_org", "task_name"]
    )
    op.create_index("ix_trial_outcomes_job", "trial_outcomes", ["job_id"])
    op.create_index(
        "ix_trial_outcomes_eligible_config",
        "trial_outcomes",
        ["evaluation_config_digest"],
        postgresql_where=sa.text("eligible"),
    )
    op.create_table(
        "trial_grades",
        sa.Column("grade_trial_id", sa.Uuid(), nullable=False),
        sa.Column("run_trial_id", sa.Uuid(), nullable=False),
        sa.Column("grading_job_id", sa.Uuid(), nullable=False),
        sa.Column("reward", sa.Float(), nullable=True),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("submitted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("counted", sa.Boolean(), nullable=False),
        sa.ForeignKeyConstraint(
            ["grade_trial_id"],
            ["trials.trial_id"],
            name=op.f("fk_trial_grades_grade_trial_id"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("grade_trial_id", name=op.f("pk_trial_grades")),
    )
    op.create_index("ix_trial_grades_run", "trial_grades", ["run_trial_id"])
    op.create_table(
        "job_outcomes",
        sa.Column("job_id", sa.Uuid(), nullable=False),
        sa.Column("task_org", sa.Text(), nullable=False),
        sa.Column("task_name", sa.Text(), nullable=False),
        sa.Column("eligible", sa.Boolean(), nullable=False),
        sa.Column("best_display_reward", sa.Float(), nullable=True),
        sa.Column("trial_count", sa.Integer(), nullable=False),
        sa.Column("graded_count", sa.Integer(), nullable=False),
        sa.Column(
            "projected_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["job_id"],
            ["job_submissions.job_id"],
            name=op.f("fk_job_outcomes_job_id"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint(
            "job_id", "task_org", "task_name", name=op.f("pk_job_outcomes")
        ),
    )
    op.create_table(
        "score_refresh_queue",
        sa.Column(
            "queue_id", sa.BigInteger(), sa.Identity(always=True), nullable=False
        ),
        sa.Column("task_org", sa.Text(), nullable=False),
        sa.Column("task_name", sa.Text(), nullable=False),
        sa.Column(
            "queued_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("queue_id", name=op.f("pk_score_refresh_queue")),
    )
    op.create_index(
        "ix_score_refresh_queue_family",
        "score_refresh_queue",
        ["task_org", "task_name"],
    )
    op.create_table(
        "score_refresh_state",
        sa.Column("task_org", sa.Text(), nullable=False),
        sa.Column("task_name", sa.Text(), nullable=False),
        sa.Column("lease_id", sa.Uuid(), nullable=True),
        sa.Column(
            "available_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("failed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint(
            "task_org", "task_name", name=op.f("pk_score_refresh_state")
        ),
    )
    op.execute(QUEUE)
    for table, (families, watched) in SOURCES.items():
        argument = families.replace("'", "''")
        for event in ("INSERT", "UPDATE", "DELETE"):
            transition = (
                "OLD TABLE AS old_score_rows NEW TABLE AS new_score_rows"
                if event == "UPDATE"
                else "OLD TABLE AS old_score_rows"
                if event == "DELETE"
                else "NEW TABLE AS new_score_rows"
            )
            op.execute(
                f"CREATE TRIGGER score_refresh_{event.lower()} AFTER {event} "
                f"ON {table} REFERENCING {transition} FOR EACH STATEMENT "
                f"EXECUTE FUNCTION queue_score_refresh('{argument}', '{watched}')"
            )
    # After the triggers, so a family first written mid-migration is queued either way.
    op.execute(
        "INSERT INTO score_refresh_queue(task_org, task_name) "
        "SELECT t.org, t.name FROM tasks t JOIN job_submissions j "
        "ON j.task_id = t.task_id WHERE j.kind = 'harbor_run' "
        "UNION SELECT t.org, t.name FROM tasks t "
        "JOIN trials r ON r.task_id = t.task_id "
        "JOIN job_submissions j ON j.job_id = r.job_id WHERE j.kind = 'harbor_run'"
    )


def downgrade() -> None:
    """Drop only derived outcomes, their queue and its triggers."""
    for table in SOURCES:
        for event in ("insert", "update", "delete"):
            op.execute(f"DROP TRIGGER score_refresh_{event} ON {table}")
    op.execute("DROP FUNCTION queue_score_refresh()")
    op.drop_table("score_refresh_state")
    op.drop_table("score_refresh_queue")
    op.drop_table("job_outcomes")
    op.drop_table("trial_grades")
    op.drop_table("trial_outcomes")

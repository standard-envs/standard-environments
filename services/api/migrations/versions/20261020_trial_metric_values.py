"""Stored per-trial metric values, refreshed when their trace or criteria change."""

import sqlalchemy as sa
from alembic import op

revision = "c4e81d27a9f5"
down_revision = "a7c3e9b14d20"
branch_labels = None
depends_on = None

#: Same shape as the score projection's SOURCES: how changed rows name task
#: families, and the columns an UPDATE must touch to matter.
SOURCES = {
    "trial_metric_projections": (
        "SELECT t.org, t.name FROM changed c JOIN trials r ON r.trial_id = c.trial_id"
        " JOIN tasks t ON t.task_id = r.task_id",
        "trial_id, source_revision, extractor_version, document",
    ),
    "trial_criterion_results": (
        "SELECT t.org, t.name FROM changed c JOIN trials r ON r.trial_id = c.trial_id"
        " JOIN tasks t ON t.task_id = r.task_id",
        "trial_id, dimension, criterion_id, score, passed, status, error",
    ),
}
#: A trial's own family, and every family sharing its job: a job's trial count
#: decides whether job-wide gateway usage is one trial's own.
OLD_TRIAL_FAMILIES = (
    "SELECT t.org, t.name FROM changed c JOIN tasks t ON t.task_id = c.task_id"
)
TRIAL_FAMILIES = (
    OLD_TRIAL_FAMILIES + " UNION SELECT t.org, t.name FROM changed c"
    " JOIN trials r ON r.job_id = c.job_id JOIN tasks t ON t.task_id = r.task_id"
)
#: Existing sources whose UPDATE trigger now also watches what the values read: tool
#: classes read agent_name, and a trace's revision reads the digest and output dir.
WIDENED = {
    "trials": (
        TRIAL_FAMILIES,
        "trial_id, job_id, task_id, task_digest, exception_type, started_at,"
        " finished_at, cost_usd, n_input_tokens, n_cache_tokens, n_output_tokens,"
        " harbor_payload, evaluation_config, evaluation_config_digest",
        ", agent_name, artifacts_digest",
    ),
    "job_submissions": (
        "SELECT t.org, t.name FROM changed c JOIN tasks t ON t.task_id = c.task_id"
        " UNION SELECT t.org, t.name FROM changed c"
        " JOIN trials r ON r.job_id = c.job_id"
        " JOIN tasks t ON t.task_id = r.task_id",
        "job_id, kind, task_id, status, submitted_by, submitted_at, started_at,"
        " purged_at, retry_of_job_id, retry_of_trial_id, source_agent_job_id",
        ", output_dir",
    ),
}


_TRANSITIONS = {
    "INSERT": "NEW TABLE AS new_score_rows",
    "UPDATE": "OLD TABLE AS old_score_rows NEW TABLE AS new_score_rows",
    "DELETE": "OLD TABLE AS old_score_rows",
}


def _replace_trigger(table: str, event: str, families: str, watched: str) -> None:
    """Replace one source's trigger for one event with this family query."""
    op.execute(f"DROP TRIGGER score_refresh_{event.lower()} ON {table}")
    op.execute(
        f"CREATE TRIGGER score_refresh_{event.lower()} AFTER {event} ON {table}"
        f" REFERENCING {_TRANSITIONS[event]} FOR EACH STATEMENT"
        " EXECUTE FUNCTION queue_score_refresh("
        f"'{families.replace("'", "''")}', '{watched}')"
    )


def upgrade() -> None:
    """Create the values, watch the two sources they read, and queue every family."""
    op.create_table(
        "trial_metric_values",
        sa.Column("trial_id", sa.Uuid(), nullable=False),
        sa.Column("metric_key", sa.Text(), nullable=False),
        sa.Column("value", sa.Float(), nullable=False),
        sa.Column("complete", sa.Boolean(), nullable=False),
        sa.ForeignKeyConstraint(
            ["trial_id"],
            ["trials.trial_id"],
            name=op.f("fk_trial_metric_values_trial_id"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint(
            "trial_id", "metric_key", name=op.f("pk_trial_metric_values")
        ),
    )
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
    for table, (families, watched, added) in WIDENED.items():
        _replace_trigger(table, "UPDATE", families, watched + added)
    for event in ("INSERT", "DELETE"):
        _replace_trigger("trials", event, TRIAL_FAMILIES, WIDENED["trials"][1])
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
    """Drop only the derived values and the two triggers that fed them."""
    for table, (families, watched, _added) in WIDENED.items():
        old = OLD_TRIAL_FAMILIES if table == "trials" else families
        _replace_trigger(table, "UPDATE", old, watched)
    for event in ("INSERT", "DELETE"):
        _replace_trigger("trials", event, OLD_TRIAL_FAMILIES, WIDENED["trials"][1])
    for table in SOURCES:
        for event in ("insert", "update", "delete"):
            op.execute(f"DROP TRIGGER score_refresh_{event} ON {table}")
    op.drop_table("trial_metric_values")

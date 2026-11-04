"""Live changes: each waited-for row change notifies the subjects pages subscribe to."""

from alembic import op

revision = "e36188757ba4"
down_revision = "7c1d3e9a5b20"
branch_labels = None
depends_on = None

#: The groups a job runs for: its first attempt's membership, or a retried slot's.
_GROUPS_OF_JOB = """SELECT 'run_group:' || m.group_id FROM (
    SELECT g.group_id FROM run_group_jobs g WHERE g.job_id = {job}
    UNION SELECT a.group_id FROM run_group_attempt_executions a
    WHERE a.job_id = {job}) m"""

#: One row per table: the subjects a change names and the columns a page waits on.
#: `r` is the written row (OLD on delete); the next table is one more row here.
LIVE_TABLES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    (
        "job_submissions",
        "SELECT 'job:' || r.job_id UNION ALL SELECT 'user:' || r.submitted_by "
        f"UNION ALL {_GROUPS_OF_JOB.format(job='r.job_id')}",
        (
            "status",
            "wait_reason",
            "external_ref",
            "started_at",
            "finished_at",
            "cancel_requested_at",
            "terminal_status",
            "terminal_error",
            "last_error",
            "failure_stage",
            "failure_reason",
            "placement_held_at",
            "runner_image_started_at",
            "runner_image_digest",
            "runner_image_error",
            "purged_at",
        ),
    ),
    (
        "trials",
        "SELECT 'trial:' || r.trial_id UNION ALL SELECT 'job:' || r.job_id "
        f"UNION ALL {_GROUPS_OF_JOB.format(job='r.job_id')}",
        ("job_id", "started_at", "finished_at", "exception_type", "ingested_at"),
    ),
    (
        "trial_grades",
        "SELECT 'trial:' || r.run_trial_id UNION ALL "
        + _GROUPS_OF_JOB.format(
            job="(SELECT t.job_id FROM trials t WHERE t.trial_id = r.run_trial_id)"
        ),
        ("status", "reward", "counted"),
    ),
    (
        "trial_analyses",
        "SELECT 'trial:' || r.source_trial_id UNION ALL SELECT 'job:' || r.job_id",
        ("report_digest", "error", "result_recorded_at"),
    ),
    (
        "trial_display_projections",
        "SELECT 'trial:' || r.trial_id",
        ("state", "revision", "reason"),
    ),
    (
        "analyses",
        """SELECT 'analysis:' || r.analysis_id
           UNION ALL SELECT 'user:' || r.submitted_by
           UNION ALL SELECT 'run_group:' || r.group_id""",
        ("status", "error", "started_at", "ended_at", "findings_at"),
    ),
    (
        "run_groups",
        "SELECT 'run_group:' || r.group_id UNION ALL SELECT 'user:' || r.submitted_by",
        (
            "cancel_requested_at",
            "paused_at",
            "reopened_at",
            "selected_task_count",
            "planned_trial_count",
        ),
    ),
    (
        "run_group_attempt_executions",
        "SELECT 'run_group:' || r.group_id",
        (
            "job_id",
            "next_attempt_at",
            "automatic_retry_decision",
            "automatic_retry_error",
        ),
    ),
    (
        "run_group_placement_decisions",
        "SELECT 'run_group:' || r.group_id",
        (
            "candidate_index",
            "region",
            "zone",
            "machine_type",
            "quota_paced_metric",
            "quota_paced_headroom",
            "quota_paced_limit",
            "quota_paced_wave_size",
            "quota_paced_group_size",
        ),
    ),
    (
        "gcp_zone_stockouts",
        """SELECT 'run_group:' || d.group_id FROM run_group_placement_decisions d
           WHERE d.machine_type = r.machine_type AND r.zone LIKE d.region || '-%'""",
        ("observed_at", "reason_code"),
    ),
    ("score_refresh_queue", "SELECT 'scores'", ("failed_at",)),
    (
        "dataset_pipeline_runs",
        "SELECT 'pipelines'",
        (
            "status",
            "stage",
            "error_code",
            "started_at",
            "finished_at",
            "task_total",
            "failure_total",
            "publication_dataset_id",
        ),
    ),
    ("user_cli_models", "SELECT 'listings:' || r.user_id", ("versions", "requested")),
    (
        "model_endpoints",
        "SELECT 'endpoints:' || r.user_id",
        (
            "status",
            "label",
            "access",
            "public_url",
            "revoked_at",
            "last_probe_at",
            "probe_reason",
            "studio_load_expires_at",
            "studio_load_phase",
            "studio_load_bytes_loaded",
            "studio_load_bytes_total",
            "studio_load_fraction",
        ),
    ),
    (
        "endpoint_models",
        """SELECT 'endpoints:' || e.user_id FROM model_endpoints e
           WHERE e.endpoint_id = r.endpoint_id""",
        (
            "display_name",
            "gateway_alias",
            "loaded",
            "disappeared_at",
            "gateway_detached_at",
            "judge_certified_at",
            "judge_certification_reason",
            "requested_load_options",
            "context_length",
            "declared_quantization",
            "quantization",
            "sampling_reasoning",
            "sampling_temperature",
            "sampling_top_k",
            "sampling_top_p",
        ),
    ),
    (
        "skill2env_generations",
        "SELECT 'skill2env:' || r.owner_id UNION ALL SELECT 'job:' || r.job_id",
        ("job_id", "stage", "candidates", "error", "completed_at"),
    ),
    (
        "repo_imports",
        """SELECT 'repo_imports:' || s.owner_id FROM repo_sources s
           WHERE s.source_id = r.source_id""",
        ("state", "reason", "finished_at"),
    ),
    # A source's delete cascades to its imports after the source row is gone, so only
    # its own row can still name the owner; no import view reads a source's columns.
    ("repo_sources", "SELECT 'repo_imports:' || r.owner_id", ()),
    (
        "repo_import_tasks",
        """SELECT 'repo_imports:' || s.owner_id FROM repo_imports i
           JOIN repo_sources s ON s.source_id = i.source_id
           WHERE i.import_id = r.import_id""",
        ("state", "task_id", "reason", "trusted"),
    ),
)


def _function(table: str, subjects: str) -> str:
    """The table's notify function; Postgres sends it at commit and folds repeats."""
    return f"""
CREATE FUNCTION live_change_{table}() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    r {table}%ROWTYPE;
    subject text;
BEGIN
    IF TG_OP = 'DELETE' THEN r := OLD; ELSE r := NEW; END IF;
    FOR subject IN {subjects} LOOP
        IF subject IS NOT NULL THEN
            PERFORM pg_notify('ge_live_changes', subject);
        END IF;
    END LOOP;
    RETURN NULL;
END;
$$;
"""


def upgrade() -> None:
    """Add one notify function and two triggers per table; no row is rewritten."""
    for table, subjects, columns in LIVE_TABLES:
        old = ", ".join(f"OLD.{c}" for c in columns)
        new = ", ".join(f"NEW.{c}" for c in columns)
        op.execute(_function(table, subjects))
        op.execute(
            f"""CREATE TRIGGER live_change_write AFTER INSERT OR DELETE ON {table}
                FOR EACH ROW EXECUTE FUNCTION live_change_{table}()"""
        )
        if columns:  # A row that watches no column notifies on insert and delete only.
            op.execute(
                f"""CREATE TRIGGER live_change_update AFTER UPDATE ON {table}
                    FOR EACH ROW WHEN (({old}) IS DISTINCT FROM ({new}))
                    EXECUTE FUNCTION live_change_{table}()"""
            )


def downgrade() -> None:
    """Drop the triggers and their functions; writes then notify nothing."""
    for table, _subjects, _columns in LIVE_TABLES:
        op.execute(f"DROP TRIGGER IF EXISTS live_change_update ON {table}")
        op.execute(f"DROP TRIGGER live_change_write ON {table}")
        op.execute(f"DROP FUNCTION live_change_{table}()")

"""Retry state's triggers, rebuilt from this registry in place of `f0d2dd002eee`'s.

Revises: f0d2dd002eee
"""

from alembic import op

revision = "98f3beea7e7a"
down_revision = "f0d2dd002eee"
branch_labels = None
depends_on = None

# Review note: a migration is a frozen snapshot, so this one copies its helpers and
# `f0d2dd002eee`'s registry (`PREVIOUS_TABLES`) rather than import them.

#: The groups a job runs for (first attempt or retried slot), and those of the job
#: whose trial it regrades: a trial-page regrade joins no group.
_GROUPS_OF_JOB = """SELECT 'run_group_retry:' || m.group_id FROM (
    SELECT g.group_id FROM run_group_jobs g WHERE g.job_id IN ({job}, {root})
    UNION SELECT a.group_id FROM run_group_attempt_executions a
    WHERE a.job_id IN ({job}, {root})) m"""


def _groups_of_job(job: str) -> str:
    """The groups a row of job *job* concerns, and those of the trial it regrades."""
    root = (
        "(SELECT t.job_id FROM job_submissions s JOIN trials t"
        f" ON t.trial_id = s.retry_of_trial_id WHERE s.job_id = {job})"
    )
    return _GROUPS_OF_JOB.format(job=job, root=root)


_OF_TRIAL = "(SELECT t.job_id FROM trials t WHERE t.trial_id = r.trial_id)"
_REGRADED = "(SELECT t.job_id FROM trials t WHERE t.trial_id = r.retry_of_trial_id)"

#: Per table: its name, the subjects a write names, and the columns its update watches.
Registry = tuple[tuple[str, str, tuple[str, ...]], ...]

#: `f0d2dd002eee`'s registry as it ran, which the downgrade rebuilds.
PREVIOUS_TABLES: Registry = (
    (
        "job_submissions",
        _GROUPS_OF_JOB.format(job="r.job_id", root=_REGRADED),
        (
            "status",
            "finished_at",
            "cancel_requested_at",
            "terminal_status",
            "failure_stage",
            "failure_reason",
            "failure_retryable",
            "retained_output_ref",
            "purged_at",
        ),
    ),
    ("jobs", _groups_of_job("r.job_id"), ()),
    ("job_gateway_routes", _groups_of_job("r.job_id"), ()),
    (
        "trials",
        _groups_of_job("r.job_id"),
        ("job_id", "finished_at", "exception_type", "harbor_payload"),
    ),
    ("trial_rewards", _groups_of_job(_OF_TRIAL), ("dimension", "status")),
    (
        "run_groups",
        "SELECT 'run_group_retry:' || r.group_id",
        ("cancel_requested_at", "reopened_at"),
    ),
    (
        "run_group_attempt_executions",
        "SELECT 'run_group_retry:' || r.group_id",
        ("job_id", "automatic_retry_decision", "replaces_trial_id"),
    ),
    (
        "run_group_attempt_current_executions",
        "SELECT 'run_group_retry:' || s.group_id FROM run_group_attempt_slots s"
        " WHERE s.slot_id = r.slot_id",
        ("attempt_number", "job_id"),
    ),
)

#: Per table, the subjects a change names and the columns the retry-state read uses
#: that are written after insert; a table with none hears its inserts and deletes.
RETRY_TABLES: Registry = (
    (
        "job_submissions",
        _GROUPS_OF_JOB.format(job="r.job_id", root=_REGRADED),
        (
            "status",
            "finished_at",
            "cancel_requested_at",
            "terminal_status",
            "failure_stage",
            "failure_reason",
            "failure_retryable",
            "retained_output_ref",
            "purged_at",
        ),
    ),
    ("jobs", _groups_of_job("r.job_id"), ()),
    ("job_gateway_routes", _groups_of_job("r.job_id"), ()),
    (
        "trials",
        _groups_of_job("r.job_id"),
        ("job_id", "finished_at", "exception_type", "harbor_payload"),
    ),
    ("trial_rewards", _groups_of_job(_OF_TRIAL), ("dimension", "status")),
    (
        "run_groups",
        "SELECT 'run_group_retry:' || r.group_id",
        ("cancel_requested_at", "reopened_at"),
    ),
    (
        "run_group_attempt_executions",
        "SELECT 'run_group_retry:' || r.group_id",
        ("job_id", "automatic_retry_decision", "replaces_trial_id"),
    ),
    (
        "run_group_attempt_current_executions",
        "SELECT 'run_group_retry:' || s.group_id FROM run_group_attempt_slots s"
        " WHERE s.slot_id = r.slot_id",
        ("attempt_number", "job_id"),
    ),
)


def _function(table: str, subjects: str) -> str:
    """The table's notify function; Postgres sends it at commit and folds repeats."""
    return f"""
CREATE FUNCTION live_run_group_retry_{table}() RETURNS trigger LANGUAGE plpgsql AS $$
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


def _create(tables: Registry) -> None:
    """Add a notify function and its triggers per table; no row is rewritten."""
    for table, subjects, columns in tables:
        op.execute(_function(table, subjects))
        op.execute(
            f"""CREATE TRIGGER live_run_group_retry_write AFTER INSERT OR DELETE
                ON {table} FOR EACH ROW
                EXECUTE FUNCTION live_run_group_retry_{table}()"""
        )
        if not columns:
            continue
        old = ", ".join(f"OLD.{c}" for c in columns)
        new = ", ".join(f"NEW.{c}" for c in columns)
        # `UPDATE OF` skips a statement that sets none of them; the only BEFORE trigger
        # that edits a row here (`mark_look_at`) writes `look_at`, which none reads.
        op.execute(
            f"""CREATE TRIGGER live_run_group_retry_update
                AFTER UPDATE OF {", ".join(columns)} ON {table}
                FOR EACH ROW WHEN (({old}) IS DISTINCT FROM ({new}))
                EXECUTE FUNCTION live_run_group_retry_{table}()"""
        )


def _drop(tables: Registry) -> None:
    """Drop each table's triggers and notify function."""
    for table, _subjects, columns in tables:
        if columns:
            op.execute(f"DROP TRIGGER live_run_group_retry_update ON {table}")
        op.execute(f"DROP TRIGGER live_run_group_retry_write ON {table}")
        op.execute(f"DROP FUNCTION live_run_group_retry_{table}()")


def upgrade() -> None:
    """Replace `f0d2dd002eee`'s retry triggers with this registry's."""
    _drop(PREVIOUS_TABLES)
    _create(RETRY_TABLES)


def downgrade() -> None:
    """Restore exactly the retry triggers `f0d2dd002eee` created."""
    _drop(RETRY_TABLES)
    _create(PREVIOUS_TABLES)

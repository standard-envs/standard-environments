"""Retry state's triggers, rebuilt from this registry in place of `f0d2dd002eee`'s.
Revision ID: 98f3beea7e7a. Revises: fcc1fa9bc54b."""

import re

from alembic import op

revision = "98f3beea7e7a"
down_revision = "fcc1fa9bc54b"
branch_labels = None
depends_on = None

# Review note shown invalid: importing `f0d2dd002eee`'s registry would let a later edit
# change what this downgrade rebuilds, so `PREVIOUS_TABLES` and the helpers are copied;
# `test_the_head_leaves_exactly_its_registrys_retry_triggers` holds the copy equal to
# the released registry and the downgrade's triggers equal to what it created.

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


#: Every group on a benchmark or campaign: each reads its members for Run again, and a
#: pinned tile retries for a cancelled or compared group as well.
_GROUPS_ON = (
    "SELECT 'run_group_retry:' || g.group_id FROM run_groups g WHERE g.{on} = r.{key}"
)
#: The campaign's groups with a slot for the tile's task or an older version: the read
#: asks a tile of no other, and a tile moves only to a newer one (follow_new_versions).
_GROUPS_HOLDING_TILE = (
    _GROUPS_ON.format(on="campaign_id", key="campaign_id")
    + " AND EXISTS (SELECT 1 FROM run_group_attempt_slots s"
    " JOIN tasks held ON held.task_id = s.task_id"
    " JOIN tasks tile ON tile.task_id = r.task_id"
    " WHERE s.group_id = g.group_id AND held.org = tile.org"
    " AND held.name = tile.name AND held.version <= tile.version)"
)
_OF_TRIAL = "(SELECT t.job_id FROM trials t WHERE t.trial_id = r.trial_id)"
_REGRADED = "(SELECT t.job_id FROM trials t WHERE t.trial_id = r.retry_of_trial_id)"

#: Per table: its name, the subjects a write names, and the columns its update watches.
Registry = tuple[tuple[str, str, tuple[str, ...]], ...]
#: Watched columns, or expressions each led by its column.
Columns = tuple[str, ...]
#: Per table: name, subjects, the primary key an update's old and new rows pair on, and
#: the watched columns.
StatementRegistry = tuple[tuple[str, str, tuple[str, ...], Columns], ...]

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

#: Per table, the subjects a change names, its primary key, and the columns (or
#: expressions led by one) the read uses that a later write can change.
RETRY_TABLES: StatementRegistry = (
    (
        "job_submissions",
        _GROUPS_OF_JOB.format(job="r.job_id", root=_REGRADED),
        ("job_id",),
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
    ("jobs", _groups_of_job("r.job_id"), ("job_id",), ()),
    ("job_gateway_routes", _groups_of_job("r.job_id"), ("job_id",), ()),
    # Only the grader phase's digest marks a shipped run tree (`LOCAL_SHIP_PHASE`).
    (
        "job_provider_phases",
        _groups_of_job("r.job_id") + " WHERE r.phase = 'grader'",
        ("job_id", "phase"),
        ("output_digest",),
    ),
    (
        "trials",
        _groups_of_job("r.job_id"),
        ("trial_id",),
        # Ingest's upsert (results.py:2445) sets `task_id` from its digest lookup.
        ("job_id", "finished_at", "exception_type", "harbor_payload", "task_id"),
    ),
    (
        "trial_rewards",
        _groups_of_job(_OF_TRIAL),
        ("trial_id", "dimension"),
        ("dimension", "status"),
    ),
    (
        "run_groups",
        # A rerun names its source too: its tasks leave the source's newer versions.
        "SELECT 'run_group_retry:' || v.id FROM (VALUES (CAST(r.group_id AS text)),"
        " (r.launch_request ->> 'rerun_of')) AS v(id) WHERE v.id IS NOT NULL",
        ("group_id",),
        # `campaign_id` is nulled by its foreign key when a campaign is deleted
        # (campaigns.py:1246, campaign_reconcile.py:337), as after a lost commit ack.
        ("cancel_requested_at", "reopened_at", "launch_request", "campaign_id"),
    ),
    # Per statement, a reorder looks up its benchmark's groups once: on 2026-11-15 a
    # 100,000-member reorder on 127 groups spent 118 to 230 ms in this trigger.
    (
        "custom_benchmark_tasks",
        _GROUPS_ON.format(on="custom_benchmark_id", key="benchmark_id"),
        ("benchmark_id", "ordinal"),
        ("ordinal", "task_id", "task_digest"),
    ),
    # Review note shown invalid: `_runnable_retry_task` pins a tile's task in any state,
    # so a tile insert or delete wakes whatever its state; an open-only rule failed the
    # "claimed tile delete" case (1 failed, 2 passed). Only `newer_version_task_ids`
    # reads `open`, so an update wakes on that flip and a claim's later steps do not.
    (
        "campaign_tasks",
        _GROUPS_HOLDING_TILE,
        ("campaign_id", "task_id"),
        ("state = 'open'", "task_id"),
    ),
    (
        "campaigns",
        _GROUPS_ON.format(on="campaign_id", key="campaign_id"),
        ("campaign_id",),
        ("status",),
    ),
    (
        "run_group_attempt_executions",
        "SELECT 'run_group_retry:' || r.group_id",
        ("slot_id", "attempt_number"),
        ("job_id", "automatic_retry_decision", "replaces_trial_id"),
    ),
    (
        "run_group_attempt_current_executions",
        "SELECT 'run_group_retry:' || s.group_id FROM run_group_attempt_slots s"
        " WHERE s.slot_id = r.slot_id",
        ("slot_id",),
        ("attempt_number", "job_id"),
    ),
)


def _row_function(table: str, subjects: str) -> str:
    """`f0d2dd002eee`'s per-row notify function, which the downgrade rebuilds."""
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


def _create_rows(tables: Registry) -> None:
    """`f0d2dd002eee`'s per-row triggers: an insert or delete, and a watched update."""
    for table, subjects, columns in tables:
        op.execute(_row_function(table, subjects))
        op.execute(
            f"""CREATE TRIGGER live_run_group_retry_write AFTER INSERT OR DELETE
                ON {table} FOR EACH ROW
                EXECUTE FUNCTION live_run_group_retry_{table}()"""
        )
        if not columns:
            continue
        old = ", ".join(f"OLD.{c}" for c in columns)
        new = ", ".join(f"NEW.{c}" for c in columns)
        named = ", ".join(dict.fromkeys(c.split()[0] for c in columns))
        op.execute(
            f"""CREATE TRIGGER live_run_group_retry_update
                AFTER UPDATE OF {named} ON {table}
                FOR EACH ROW WHEN (({old}) IS DISTINCT FROM ({new}))
                EXECUTE FUNCTION live_run_group_retry_{table}()"""
        )


def _drop_rows(tables: Registry) -> None:
    """Drop `f0d2dd002eee`'s per-row triggers and notify function."""
    for table, _subjects, columns in tables:
        if columns:
            op.execute(f"DROP TRIGGER live_run_group_retry_update ON {table}")
        op.execute(f"DROP TRIGGER live_run_group_retry_write ON {table}")
        op.execute(f"DROP FUNCTION live_run_group_retry_{table}()")


def _notify(rows: str, subjects: str) -> str:
    """Notify each subject once for *rows*, reduced first to the fields `r` reads."""
    fields = ", ".join(dict.fromkeys(re.findall(r"\br\.(\w+)", subjects)))
    return f"""PERFORM pg_notify('ge_live_changes', x.subject) FROM (
        SELECT DISTINCT w.subject FROM (SELECT DISTINCT {fields} FROM {rows}) r
        CROSS JOIN LATERAL ({subjects}) AS w(subject)
        WHERE w.subject IS NOT NULL) x;"""


def _function(table: str, subjects: str, key: tuple[str, ...], columns: Columns) -> str:
    """The table's per-statement notify function: inserted or deleted rows, or updated
    rows whose watched values moved, each paired with its old row by *key*."""
    paired = " AND ".join(f"o.{k} = n.{k}" for k in key)
    old = ", ".join(f"o.{c}" for c in columns)
    new = ", ".join(f"n.{c}" for c in columns)
    moved = (
        f"(SELECT n.* FROM retry_new n WHERE NOT EXISTS (SELECT 1 FROM retry_old o"
        f" WHERE {paired} AND ({old}) IS NOT DISTINCT FROM ({new}))) AS moved"
    )
    update = (
        f"ELSIF TG_OP = 'UPDATE' THEN {_notify(moved, subjects)}" if columns else ""
    )
    return f"""
CREATE FUNCTION live_run_group_retry_{table}() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN {_notify("retry_new", subjects)}
    ELSIF TG_OP = 'DELETE' THEN {_notify("retry_old", subjects)}
    {update}
    END IF;
    RETURN NULL;
END;
$$;
"""


def _create(tables: StatementRegistry) -> None:
    """Add a notify function and its per-statement triggers per table; no row is
    rewritten, and a statement names each subject once whatever rows it touched."""
    for table, subjects, key, columns in tables:
        op.execute(_function(table, subjects, key, columns))
        for event, rows in (
            ("INSERT", "NEW TABLE AS retry_new"),
            ("DELETE", "OLD TABLE AS retry_old"),
            ("UPDATE", "OLD TABLE AS retry_old NEW TABLE AS retry_new"),
        ):
            if event == "UPDATE" and not columns:
                continue
            op.execute(
                f"""CREATE TRIGGER live_run_group_retry_{event.lower()}
                    AFTER {event} ON {table} REFERENCING {rows} FOR EACH STATEMENT
                    EXECUTE FUNCTION live_run_group_retry_{table}()"""
            )


def _drop(tables: StatementRegistry) -> None:
    """Drop each table's per-statement triggers and notify function."""
    for table, _subjects, _key, columns in tables:
        for event in (
            ("insert", "delete", "update") if columns else ("insert", "delete")
        ):
            op.execute(f"DROP TRIGGER live_run_group_retry_{event} ON {table}")
        op.execute(f"DROP FUNCTION live_run_group_retry_{table}()")


def upgrade() -> None:
    """Replace `f0d2dd002eee`'s retry triggers with this registry's."""
    _drop_rows(PREVIOUS_TABLES)
    _create(RETRY_TABLES)


def downgrade() -> None:
    """Restore exactly the retry triggers `f0d2dd002eee` created."""
    _drop(RETRY_TABLES)
    _create_rows(PREVIOUS_TABLES)

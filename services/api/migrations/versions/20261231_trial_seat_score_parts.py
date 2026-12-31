"""Store trial seat-score parts and source-transaction withdrawal markers."""

from __future__ import annotations

from pathlib import Path
from runpy import run_path

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "1952b4e7c9d1"
down_revision = "e19c7d0a3f26"
branch_labels = None
depends_on = None

_RUN_LIST = run_path(str(Path(__file__).with_name("20261114_run_list_rows.py")))
_LINEAGE_STEP = _RUN_LIST["_LINEAGE_STEP"]
_ORIGIN_RUNS = run_path(
    str(Path(__file__).with_name("20261123_stamp_generated_origin.py"))
)["_ORIGIN_RUNS"]

# Frozen source registry; a migration must not import a changing service registry.
SOURCES = (
    (
        "job_submissions",
        ("job_id",),
        "SELECT {r}.job_id UNION ALL SELECT {r}.retry_of_job_id\n"
        "        UNION ALL SELECT {r}.source_agent_job_id\n"
        "        UNION ALL SELECT t.job_id FROM trials t WHERE "
        "t.trial_id = {r}.retry_of_trial_id\n"
        "        UNION ALL SELECT x.job_id FROM human_review_samples mine\n"
        "        CROSS JOIN LATERAL (SELECT x.job_id FROM human_review_collections c\n"
        "        CROSS JOIN LATERAL (SELECT x.job_id "
        "FROM human_review_collections peer\n"
        "        JOIN human_review_samples x ON x.collection_id = peer.collection_id\n"
        "        WHERE peer.scope_key = c.scope_key AND peer.task_org = c.task_org\n"
        "            AND peer.task_name = c.task_name) x\n"
        "        WHERE c.collection_id = mine.collection_id) x\n"
        "        WHERE mine.job_id = {r}.job_id",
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
    ("draft_revision_runs", ("job_id",), "SELECT {r}.job_id", ()),
    (
        "trials",
        ("trial_id",),
        "SELECT {r}.job_id",
        (
            "cost_measurement_source",
            "cost_usd",
            "evaluation_config",
            "evaluation_config_digest",
            "evaluation_config_unrecorded",
            "exception_type",
            "finished_at",
            "grade_status",
            "harbor_payload",
            "job_id",
            "n_output_tokens",
            "owner_only",
            "started_at",
            "submitted_by",
            "task_id",
        ),
    ),
    (
        "trial_rewards",
        ("trial_id", "dimension"),
        "SELECT t.job_id FROM trials t WHERE t.trial_id = {r}.trial_id",
        ("status", "value"),
    ),
    (
        "trial_team_members",
        ("trial_id", "seat_name"),
        "SELECT t.job_id FROM trials t WHERE t.trial_id = {r}.trial_id",
        ("activity_state", "observed_reasoning", "planned_cli", "planned_reasoning"),
    ),
    (
        "trial_seat_grade_reports",
        ("grade_trial_id",),
        "SELECT t.job_id FROM trials t WHERE t.trial_id = {r}.grade_trial_id",
        ("contract_version", "status"),
    ),
    (
        "trial_seat_grades",
        ("grade_trial_id", "seat_name"),
        "SELECT t.job_id FROM trials t WHERE t.trial_id = {r}.grade_trial_id",
        ("score", "grader_not_used"),
    ),
    (
        "tasks",
        ("task_id",),
        "SELECT x.job_id FROM tasks v\n"
        "        CROSS JOIN LATERAL (SELECT s.job_id FROM "
        "job_submissions s WHERE s.task_id = v.task_id\n"
        "    UNION SELECT t.job_id FROM trials t WHERE t.task_id = v.task_id) x\n"
        "        WHERE v.org = {r}.org AND v.name = {r}.name\n"
        "    UNION SELECT x.job_id FROM task_run_returns f\n"
        "        CROSS JOIN LATERAL (SELECT s.job_id FROM "
        "job_submissions s WHERE s.task_id = "
        "f.fork_task_id\n"
        "    UNION SELECT t.job_id FROM trials t WHERE t.task_id = f.fork_task_id) x\n"
        "        WHERE f.parent_org = {r}.org AND f.parent_name = {r}.name\n"
        "        UNION SELECT forked.job_id FROM (WITH "
        "RECURSIVE forks(task_id, digest) AS (\n"
        "            SELECT {r}.task_id, {r}.digest\n"
        "            UNION SELECT c.task_id, c.digest FROM forks\n"
        "                JOIN tasks c ON c.forked_from_digest = forks.digest\n"
        "        ) SELECT x.job_id FROM forks\n"
        "            CROSS JOIN LATERAL (SELECT s.job_id FROM "
        "job_submissions s WHERE s.task_id = "
        "forks.task_id\n"
        "    UNION SELECT t.job_id FROM trials t "
        "WHERE t.task_id = forks.task_id) x) forked",
        (
            "digest",
            "forked_from_digest",
            "generated_origin",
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
        ("fork_task_id",),
        "SELECT s.job_id FROM job_submissions s WHERE s.task_id = {r}.fork_task_id\n"
        "    UNION SELECT t.job_id FROM trials t WHERE t.task_id = {r}.fork_task_id\n"
        "        UNION SELECT x.job_id FROM tasks v\n"
        "        CROSS JOIN LATERAL (SELECT s.job_id FROM "
        "job_submissions s WHERE s.task_id = v.task_id\n"
        "    UNION SELECT t.job_id FROM trials t WHERE t.task_id = v.task_id) x\n"
        "        WHERE v.org = {r}.parent_org AND v.name = {r}.parent_name\n"
        "    UNION SELECT x.job_id FROM task_run_returns f\n"
        "        CROSS JOIN LATERAL (SELECT s.job_id FROM "
        "job_submissions s WHERE s.task_id = "
        "f.fork_task_id\n"
        "    UNION SELECT t.job_id FROM trials t WHERE t.task_id = f.fork_task_id) x\n"
        "        WHERE f.parent_org = {r}.parent_org "
        "AND f.parent_name = {r}.parent_name",
        (
            "fork_digest",
            "parent_name",
            "parent_org",
            "parent_task_id",
            "parent_version",
        ),
    ),
    (
        "custom_benchmarks",
        ("benchmark_id",),
        "SELECT g.job_id FROM run_groups held\n"
        "        CROSS JOIN LATERAL (SELECT m.job_id FROM "
        "run_group_jobs m WHERE m.group_id = "
        "held.group_id\n"
        "    UNION SELECT a.job_id FROM run_group_attempt_executions a\n"
        "        WHERE a.group_id = held.group_id) g\n"
        "        WHERE held.custom_benchmark_id = {r}.benchmark_id\n"
        "        UNION SELECT x.job_id FROM custom_benchmark_tasks m\n"
        "        CROSS JOIN LATERAL (SELECT s.job_id FROM "
        "job_submissions s WHERE s.task_id = m.task_id\n"
        "    UNION SELECT t.job_id FROM trials t WHERE t.task_id = m.task_id) x\n"
        "        WHERE m.benchmark_id = {r}.benchmark_id",
        ("archived_at", "deletion_started_at", "visibility"),
    ),
    (
        "custom_benchmark_tasks",
        ("benchmark_id", "task_id"),
        "SELECT s.job_id FROM job_submissions s WHERE s.task_id = {r}.task_id\n"
        "    UNION SELECT t.job_id FROM trials t WHERE t.task_id = {r}.task_id",
        ("task_id",),
    ),
    (
        "skill2env_task_origins",
        ("task_id",),
        "SELECT s.job_id FROM job_submissions s WHERE s.task_id = {r}.task_id\n"
        "    UNION SELECT t.job_id FROM trials t WHERE t.task_id = {r}.task_id\n"
        "        UNION SELECT g.job_id FROM run_group_tasks t\n"
        "        CROSS JOIN LATERAL (SELECT m.job_id FROM "
        "run_group_jobs m WHERE m.group_id = "
        "t.group_id\n"
        "    UNION SELECT a.job_id FROM run_group_attempt_executions a\n"
        "        WHERE a.group_id = t.group_id) g\n"
        "        WHERE t.task_id = {r}.task_id",
        ("security_approved_at",),
    ),
    (
        "run_groups",
        ("group_id",),
        "SELECT m.job_id FROM run_group_jobs m WHERE m.group_id = {r}.group_id\n"
        "    UNION SELECT a.job_id FROM run_group_attempt_executions a\n"
        "        WHERE a.group_id = {r}.group_id",
        ("custom_benchmark_id", "owner_only"),
    ),
    ("run_group_jobs", ("job_id",), "SELECT {r}.job_id", ("group_id", "task_id")),
    (
        "run_group_task_revisions",
        ("group_id", "task_id"),
        "SELECT m.job_id FROM run_group_jobs m WHERE m.group_id = {r}.group_id\n"
        "    UNION SELECT a.job_id FROM run_group_attempt_executions a\n"
        "        WHERE a.group_id = {r}.group_id",
        (),
    ),
    (
        "run_group_tasks",
        ("group_id", "ordinal"),
        "SELECT m.job_id FROM run_group_jobs m WHERE m.group_id = {r}.group_id\n"
        "    UNION SELECT a.job_id FROM run_group_attempt_executions a\n"
        "        WHERE a.group_id = {r}.group_id",
        ("machine_result_role", "review_snapshot", "task_id"),
    ),
    (
        "run_group_attempt_slots",
        ("slot_id",),
        "SELECT a.job_id FROM run_group_attempt_executions a\n   "
        "     WHERE a.slot_id = {r}.slot_id",
        ("task_id",),
    ),
    (
        "run_group_attempt_executions",
        ("slot_id", "attempt_number"),
        "SELECT {r}.job_id UNION ALL SELECT {r}.predecessor_job_id",
        ("group_id", "job_id", "predecessor_job_id", "task_id"),
    ),
    (
        "run_group_attempt_current_executions",
        ("slot_id",),
        "SELECT {r}.job_id UNION ALL SELECT a.job_id\n"
        "        FROM run_group_attempt_executions a WHERE a.slot_id = {r}.slot_id",
        ("job_id", "updated_at"),
    ),
)


def _lineage(seeds: str) -> str:
    """Walk the same job lineage as the run-list asks."""
    return f"""WITH RECURSIVE lineage(job_id) AS (
        SELECT seed.job_id FROM ({seeds}) seed(job_id)
        UNION SELECT step.job_id FROM lineage walked
        CROSS JOIN LATERAL ({_LINEAGE_STEP}) step(job_id)
        WHERE step.job_id IS NOT NULL
    )"""


def _mark(seeds: str, scopes: tuple[str, ...] | None) -> str:
    """Ask each affected job and retain the scopes tied to its transaction's ask."""
    if scopes is None:
        lineage = f"""WITH RECURSIVE lineage(job_id, scope) AS (
        SELECT seed.job_id, seed.scope FROM ({seeds}) seed(job_id, scope)
        UNION SELECT step.job_id, walked.scope FROM lineage walked
        CROSS JOIN LATERAL ({_LINEAGE_STEP}) step(job_id)
        WHERE step.job_id IS NOT NULL
    )"""
        marks = (
            "SELECT r.job_id, l.scope, r.ask_id "
            "FROM resolved r JOIN lineage l USING (job_id)"
        )
    else:
        lineage = _lineage(seeds)
        values = ", ".join(f"('{scope}')" for scope in scopes)
        marks = (
            "SELECT r.job_id, scope.name, r.ask_id FROM resolved r "
            f"CROSS JOIN (VALUES {values}) AS scope(name)"
        )
    return f"""{lineage},
    jobs AS (SELECT DISTINCT job_id FROM lineage WHERE job_id IS NOT NULL),
    asked AS (
        INSERT INTO run_list_asks (job_id) SELECT job_id FROM jobs
        ON CONFLICT (job_id, asked_in) DO NOTHING RETURNING job_id, ask_id
    ),
    resolved AS (
        SELECT job_id, ask_id FROM asked
        UNION ALL SELECT a.job_id, a.ask_id FROM jobs j
        JOIN run_list_asks a ON a.job_id = j.job_id
            AND a.asked_in = pg_current_xact_id()::text::bigint
        WHERE NOT EXISTS (SELECT 1 FROM asked ins WHERE ins.job_id = j.job_id)
    )
    INSERT INTO trial_seat_score_pending (job_id, scope, ask_id)
    {marks}
    ON CONFLICT (job_id, scope, ask_id) DO NOTHING"""


def capture_sql(
    table: str, key: tuple[str, ...], seeds: str, columns: tuple[str, ...]
) -> tuple[str, ...]:
    """Build transition triggers over the source's changed old and new rows."""
    source = seeds.format(r="r")
    each = "SELECT asked.job_id FROM {rows} r CROSS JOIN LATERAL ({seed}) asked(job_id)"
    old, new = "seat_old_rows", "seat_new_rows"

    def changed(rows: str, side: str, other: str, compare: tuple[str, ...]) -> str:
        """Select changed rows against their transition-table twins."""
        match = " AND ".join(f"twin.{name} = {side}.{name}" for name in key)
        theirs = ", ".join(f"twin.{name}" for name in compare) or "1"
        mine = ", ".join(f"{side}.{name}" for name in compare) or "1"
        return f"""(SELECT {side}.* FROM {rows} {side} WHERE NOT EXISTS (
            SELECT 1 FROM {other} twin WHERE {match}
            AND ROW({theirs}) IS NOT DISTINCT FROM ROW({mine})))"""

    def update_seeds(compare: tuple[str, ...], seed: str) -> str:
        """Seed a changed row from both versions, including changed primary keys."""
        return " UNION ".join(
            each.format(rows=changed(rows, side, other, compare), seed=seed)
            for rows, side, other in ((old, "o", new), (new, "n", old))
        )

    scopes = (
        ("counted",)
        if table in {"trial_seat_grade_reports", "trial_seat_grades", "trial_rewards"}
        else ("activity", "counted")
    )
    insert = _mark(each.format(rows=new, seed=source), scopes)
    delete = _mark(each.format(rows=old, seed=source), scopes)
    watched = {
        # Review: the parts contract excludes provenance; state changes mark both
        # scopes while provenance stays on the source row.
        "trial_team_members": ("activity_state",),
        # Review: reward value alone changes neither counted selection nor seat scores;
        # complete_grade reads status and dimension, and seat grades hold the scores.
        "trial_rewards": ("status",),
        # Review: trial detail selects by replacement job submission order, not
        # Analyze's outcome finish time; S3B must withhold ambiguous same-job grades.
        "trials": ("job_id", "owner_only", "submitted_by", "task_id"),
        "job_submissions": (
            "grading_purpose",
            "harbor_job_config",
            "purged_at",
            "retry_of_job_id",
            "retry_of_trial_id",
            "source_agent_job_id",
            "submitted_by",
            "task_id",
        ),
        "run_group_attempt_current_executions": ("job_id",),
    }.get(table, columns)
    updates = update_seeds(watched, source)
    if table == "tasks" and "generated_origin" in columns:
        updates += " UNION " + update_seeds(
            ("generated_origin",), _ORIGIN_RUNS.format(r="r")
        )
    counted = {
        "trials": ("grade_status",),
        "job_submissions": ("status", "submitted_at"),
    }.get(table)
    if counted:
        updates = f"""SELECT affected.job_id, scope.name FROM ({updates}) affected
            CROSS JOIN (VALUES ('activity'), ('counted')) scope(name)
            UNION SELECT affected.job_id, 'counted' FROM
            ({update_seeds(counted, source)}) affected"""
        update = _mark(updates, None)
    else:
        update = _mark(updates, scopes)
    function = f"""CREATE FUNCTION seat_score_capture_{table}() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN {insert};
    ELSIF TG_OP = 'DELETE' THEN {delete};
    ELSE {update}; END IF;
    RETURN NULL;
END;
$$"""
    events = [
        ("insert", "INSERT", f"NEW TABLE AS {new}"),
        ("delete", "DELETE", f"OLD TABLE AS {old}"),
    ]
    events.append(("update", "UPDATE", f"OLD TABLE AS {old} NEW TABLE AS {new}"))
    return (
        function,
        *(
            f"CREATE TRIGGER seat_score_{name} AFTER {event} ON {table} "
            f"REFERENCING {rows} FOR EACH STATEMENT "
            f"EXECUTE FUNCTION seat_score_capture_{table}()"
            for name, event, rows in events
        ),
    )


def upgrade() -> None:
    """Create empty parts and pending tables and install transaction capture."""
    op.execute("SET LOCAL lock_timeout = '2s'")
    op.create_table(
        "trial_seat_score_parts",
        sa.Column(
            "subject_trial_id",
            sa.Uuid(),
            sa.ForeignKey("trials.trial_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("part", sa.Text(), primary_key=True),
        sa.Column("subject_job_id", sa.Uuid()),
        sa.Column("subject_purged", sa.Boolean()),
        sa.Column(
            "root_trial_id",
            sa.Uuid(),
            sa.ForeignKey("trials.trial_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("root_job_id", sa.Uuid(), nullable=False),
        sa.Column("root_purged", sa.Boolean(), nullable=False),
        sa.Column(
            "grade_trial_id",
            sa.Uuid(),
            sa.ForeignKey("trials.trial_id", ondelete="CASCADE"),
        ),
        sa.Column("grade_job_id", sa.Uuid()),
        sa.Column("grade_purged", sa.Boolean()),
        sa.Column("payload", JSONB()),
        sa.CheckConstraint(
            "payload IS NULL OR COALESCE(jsonb_typeof(payload) = 'object' "
            "AND jsonb_typeof(payload->'version') = 'number', false)",
            name="ck_trial_seat_score_parts_payload",
        ),
        sa.CheckConstraint(
            """(part = 'activity' AND subject_trial_id = root_trial_id
            AND subject_job_id IS NULL AND subject_purged IS NULL
            AND grade_trial_id IS NULL AND grade_job_id IS NULL
            AND grade_purged IS NULL AND payload IS NOT NULL)
            OR (part = 'counted' AND subject_trial_id = root_trial_id
            AND subject_job_id IS NULL AND subject_purged IS NULL
            AND grade_trial_id IS NOT NULL AND grade_job_id IS NOT NULL
            AND grade_purged IS NOT NULL AND payload IS NOT NULL)
            OR (part = 'root_link' AND subject_trial_id <> root_trial_id
            AND subject_job_id IS NOT NULL AND subject_purged IS NOT NULL
            AND grade_trial_id IS NULL AND grade_job_id IS NULL
            AND grade_purged IS NULL AND payload IS NULL)""",
            name="ck_trial_seat_score_parts_shape",
        ),
    )
    for column in (
        "subject_job_id",
        "root_job_id",
        "root_trial_id",
        "grade_job_id",
        "grade_trial_id",
    ):
        op.create_index(
            f"ix_trial_seat_score_parts_{column}", "trial_seat_score_parts", [column]
        )  # bounded: fixed set of new-table indexes.
    op.create_table(
        "trial_seat_score_pending",
        sa.Column("job_id", sa.Uuid(), primary_key=True),
        sa.Column("scope", sa.Text(), primary_key=True),
        sa.Column("ask_id", sa.BigInteger(), primary_key=True),
        sa.CheckConstraint(
            "scope IN ('activity', 'counted')", name="ck_trial_seat_score_pending_scope"
        ),
    )
    for table, key, seeds, columns in SOURCES:
        for statement in capture_sql(table, key, seeds, columns):
            op.execute(statement)  # bounded: fixed source tables and statement events.
        op.execute(
            f"ALTER FUNCTION seat_score_capture_{table}() SET jit = off"
        )  # bounded: fixed source tables.


def downgrade() -> None:
    """Remove the capture triggers and the two emptyable projection tables."""
    op.execute("SET LOCAL lock_timeout = '2s'")
    for table, _key, _seeds, _columns in reversed(SOURCES):
        for event in ("insert", "delete", "update"):
            op.execute(
                f"DROP TRIGGER seat_score_{event} ON {table}"
            )  # bounded: fixed source tables and events.
        op.execute(
            f"DROP FUNCTION seat_score_capture_{table}()"
        )  # bounded: fixed source tables.
    op.drop_table("trial_seat_score_pending")
    op.drop_table("trial_seat_score_parts")

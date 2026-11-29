"""Give accounts the published-benchmark key and ask for runs when a benchmark moves.
Revision ID: c8e4a17b93d6."""

from alembic import op

revision = "c8e4a17b93d6"
down_revision = "f3a91c7d2e58"
branch_labels = None
depends_on = None

# Frozen copies of `services/user_permissions.py`, held equal by
# `test_the_database_holds_the_functions_and_triggers_this_module_states`.
_OPEN = "ARRAY['bench:open'] ||\n                "
KEYS = f"""CREATE OR REPLACE FUNCTION user_permission_keys(target text) RETURNS text[]
LANGUAGE sql STABLE AS $$
    SELECT CASE WHEN NOT u.is_active OR EXISTS (
            SELECT 1 FROM identities i JOIN identity_deletions d
                ON d.provider = i.provider AND d.subject = i.subject
            WHERE i.user_id = u.user_id
        ) THEN ARRAY[]::text[]
        ELSE
            CASE u.role
            WHEN 'contributor' THEN ARRAY['audience:public', 'audience:signed_in']
            WHEN 'lab' THEN ARRAY['audience:public', 'audience:signed_in']
            WHEN 'dev' THEN ARRAY['audience:public', 'audience:signed_in', 'audience:evidence']
            WHEN 'admin' THEN ARRAY['audience:public', 'audience:signed_in', 'audience:evidence']
            END
            || ('user:' || u.user_id)
            || CASE WHEN u.role IN ('admin', 'dev') THEN ARRAY[]::text[] ELSE
                {_OPEN}ARRAY(SELECT 'bench_owner:' || b.benchmark_id FROM custom_benchmarks b
                    WHERE b.owner_id = u.user_id ORDER BY 1)
                || ARRAY(SELECT 'bench:' || held.benchmark_id FROM (
                    SELECT b.benchmark_id FROM custom_benchmarks b
                    WHERE b.owner_id = u.user_id
                    UNION SELECT s.benchmark_id FROM custom_benchmark_shares s
                    WHERE s.user_id = u.user_id) held ORDER BY 1)
            END
        END
    FROM users u WHERE u.user_id = target
$$"""  # noqa: E501

_REFRESH = """CREATE OR REPLACE FUNCTION refresh_user_permissions(targets text[])
RETURNS void LANGUAGE plpgsql AS $$
BEGIN
    IF cardinality(targets) = 0 THEN
        RETURN;
    END IF;
    PERFORM 1 FROM users WHERE user_id = ANY(targets)
        ORDER BY user_id FOR NO KEY UPDATE;
{update}
END;
$$"""
REFRESH = _REFRESH.format(
    update="""\
    -- OFFSET 0 keeps the subquery whole, so each account's keys are built once.
    UPDATE users u SET permissions = built.keys,
        permissions_generation = u.permissions_generation + 1
    FROM (SELECT user_id, user_permission_keys(user_id) AS keys FROM users
        WHERE user_id = ANY(targets) OFFSET 0) built
    WHERE u.user_id = built.user_id AND u.permissions IS DISTINCT FROM built.keys;"""
)
# What f3a91c7d2e58 installed, for the downgrade.
_FIRST_REFRESH = _REFRESH.format(
    update="""    UPDATE users SET permissions = user_permission_keys(user_id),
        permissions_generation = permissions_generation + 1
    WHERE user_id = ANY(targets)
        AND permissions IS DISTINCT FROM user_permission_keys(user_id);"""
)
_EVERY_ACCOUNT = "SELECT refresh_user_permissions(ARRAY(SELECT user_id FROM users))"

# A frozen copy of the `custom_benchmarks` row of `services/run_list_rows.py`'s
# `ASK_TABLES`, held equal by `test_the_benchmark_migration_installs_the_live_ask`.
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
_TASK_RUNS = """SELECT s.job_id FROM job_submissions s WHERE s.task_id = {task}
    UNION SELECT t.job_id FROM trials t WHERE t.task_id = {task}"""
_SEEDS = f"""SELECT g.job_id FROM run_groups held
        CROSS JOIN LATERAL ({_GROUP_JOBS.format(group="held.group_id")}) g
        WHERE held.custom_benchmark_id = r.benchmark_id
        UNION SELECT x.job_id FROM custom_benchmark_tasks m
        CROSS JOIN LATERAL ({_TASK_RUNS.format(task="m.task_id")}) x
        WHERE m.benchmark_id = r.benchmark_id"""
_COLUMNS = ("archived_at", "deletion_started_at", "visibility")
_OLD, _NEW = "ask_old_rows", "ask_new_rows"
_EVENTS = (
    ("insert", "INSERT", f"NEW TABLE AS {_NEW}"),
    ("delete", "DELETE", f"OLD TABLE AS {_OLD}"),
    ("update", "UPDATE", f"OLD TABLE AS {_OLD} NEW TABLE AS {_NEW}"),
)


def _each(rows: str) -> str:
    """The runs each row of *rows* asks for."""
    return f"""SELECT asked.job_id FROM {rows} r
        CROSS JOIN LATERAL ({_SEEDS}) AS asked(job_id)"""


def _walk(seeds: str) -> str:
    """Ask for every run *seeds* selects and every run its steps reach."""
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


def _moved(rows: str, side: str, other: str) -> str:
    """Rows of *rows* with no twin in *other* sharing the key and the read columns."""
    theirs = ", ".join(f"twin.{column}" for column in _COLUMNS)
    mine = ", ".join(f"{side}.{column}" for column in _COLUMNS)
    return f"""(SELECT {side}.* FROM {rows} {side} WHERE NOT EXISTS (
        SELECT 1 FROM {other} twin WHERE twin.benchmark_id = {side}.benchmark_id
            AND ROW({theirs}) IS NOT DISTINCT FROM ROW({mine})))"""


def ask_sql() -> tuple[str, ...]:
    """The benchmark ask function and its three statement triggers."""
    before, after = _each(_moved(_OLD, "o", _NEW)), _each(_moved(_NEW, "n", _OLD))
    update = _walk(f"{before}\n        UNION {after}")
    return (
        f"""CREATE FUNCTION run_list_ask_custom_benchmarks() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        {_walk(_each(_NEW))};
    ELSIF TG_OP = 'DELETE' THEN
        {_walk(_each(_OLD))};
    ELSE
        {update};
    END IF;
    RETURN NULL;
END;
$$""",
        *(
            f"CREATE TRIGGER run_list_ask_{name} AFTER {event} ON custom_benchmarks\n"
            f"    REFERENCING {rows} FOR EACH STATEMENT"
            " EXECUTE FUNCTION run_list_ask_custom_benchmarks()"
            for name, event, rows in _EVENTS
        ),
    )


def upgrade() -> None:
    """Add the benchmark ask, install the key and the one-build refresh, then rewrite
    every account's keys."""
    # The triggers lock `custom_benchmarks` first: a benchmark write holding that table
    # waits in its refresh for account rows, so locking those rows first can deadlock.
    for statement in ask_sql():
        op.execute(statement)
    op.execute(KEYS)
    op.execute(REFRESH)
    op.execute(_EVERY_ACCOUNT)


def downgrade() -> None:
    """Drop the benchmark ask, restore both functions and rewrite every account."""
    for name, _event, _rows in _EVENTS:
        op.execute(f"DROP TRIGGER run_list_ask_{name} ON custom_benchmarks")
    op.execute("DROP FUNCTION run_list_ask_custom_benchmarks()")
    op.execute(KEYS.replace(_OPEN, ""))
    op.execute(_FIRST_REFRESH)
    op.execute(_EVERY_ACCOUNT)

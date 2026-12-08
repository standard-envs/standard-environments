"""Give a shared organization's members its private tasks and benchmarks' keys.

Revision ID: e6b3f1a8d427
"""

from collections.abc import Sequence
from pathlib import Path
from runpy import run_path

from alembic import op

revision: str = "e6b3f1a8d427"
down_revision: str | Sequence[str] | None = "e83b5d0c7f14"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: The lines each function gains: its downgrade is the same function without them.
TASK_MEMBERS = """\
        UNION SELECT 'org_member:' || o.organization_id FROM organizations o
            WHERE NOT audience.signed_in AND t.generated_origin IS DISTINCT FROM 'unapproved'
                AND o.organization_id = t.organization_id AND o.kind = 'shared'
"""  # noqa: E501
BENCHMARK_MEMBERS = """\
        UNION SELECT 'org_member:' || o.organization_id FROM organizations o
            WHERE o.organization_id = b.organization_id AND o.kind = 'shared'
                AND b.archived_at IS NULL
                AND b.deletion_started_at IS NULL
"""
ACCOUNT_MEMBERS = """\
                || ARRAY(SELECT 'org_member:' || m.organization_id
                    FROM organization_members m
                    JOIN organizations o ON o.organization_id = m.organization_id
                    WHERE m.user_id = u.user_id AND o.kind = 'shared' ORDER BY 1)
"""

TASK_KEYS = f"""CREATE OR REPLACE FUNCTION task_key_rows(targets uuid[])
RETURNS TABLE (task_id uuid, key text)
LANGUAGE sql STABLE AS $$
    SELECT t.task_id, held.key
    FROM tasks t
    CROSS JOIN LATERAL (SELECT
        t.visibility = 'benchmark'
        OR (t.visibility = 'listed' AND t.state = 'accepted')
        OR EXISTS (SELECT 1 FROM task_run_returns x
            JOIN tasks p ON p.task_id = x.parent_task_id
            WHERE x.fork_task_id = t.task_id AND p.visibility = 'benchmark')
        OR (t.generated_origin IS DISTINCT FROM 'unapproved' AND EXISTS (SELECT 1 FROM custom_benchmark_tasks m
            JOIN custom_benchmarks b ON b.benchmark_id = m.benchmark_id
            WHERE m.task_id = t.task_id AND b.visibility = 'public'
                AND b.archived_at IS NULL AND b.deletion_started_at IS NULL))
        AS signed_in) audience
    CROSS JOIN LATERAL (
        SELECT 'audience:evidence'
        UNION SELECT 'audience:signed_in' WHERE audience.signed_in
        UNION SELECT 'user:' || t.contributor_id WHERE NOT audience.signed_in
        UNION SELECT 'user:' || s.user_id FROM task_shares s
            WHERE NOT audience.signed_in AND t.visibility IN ('collaborative', 'rfq_submitted', 'shared')
                AND s.task_id = t.task_id
        UNION SELECT 'bench:' || m.benchmark_id FROM custom_benchmark_tasks m
            WHERE NOT audience.signed_in AND t.generated_origin IS DISTINCT FROM 'unapproved' AND m.task_id = t.task_id
{TASK_MEMBERS}    ) held(key)
    WHERE t.task_id = ANY(targets)
$$"""  # noqa: E501
TASK_RUN_KEYS = f"""CREATE OR REPLACE FUNCTION task_run_key_rows(targets uuid[])
RETURNS TABLE (task_id uuid, key text)
LANGUAGE sql STABLE AS $$
    SELECT t.task_id, held.key
    FROM tasks t
    CROSS JOIN LATERAL (SELECT
        t.visibility = 'benchmark'
        OR (t.visibility = 'listed' AND t.state = 'accepted')
        OR (t.generated_origin IS DISTINCT FROM 'unapproved' AND EXISTS (SELECT 1 FROM custom_benchmark_tasks m
            JOIN custom_benchmarks b ON b.benchmark_id = m.benchmark_id
            WHERE m.task_id = t.task_id AND b.visibility = 'public'
                AND b.archived_at IS NULL AND b.deletion_started_at IS NULL))
        AS signed_in) audience
    CROSS JOIN LATERAL (
        SELECT 'audience:evidence'
        UNION SELECT 'audience:signed_in' WHERE audience.signed_in
        UNION SELECT 'user:' || t.contributor_id WHERE NOT audience.signed_in
        UNION SELECT 'user:' || s.user_id FROM task_shares s
            WHERE NOT audience.signed_in AND t.visibility IN ('collaborative', 'rfq_submitted', 'shared')
                AND s.task_id = t.task_id
        UNION SELECT 'bench_edit:' || m.benchmark_id FROM custom_benchmark_tasks m
            JOIN custom_benchmarks b ON b.benchmark_id = m.benchmark_id
            WHERE NOT audience.signed_in AND t.generated_origin IS DISTINCT FROM 'unapproved' AND m.task_id = t.task_id
                AND b.archived_at IS NULL AND b.deletion_started_at IS NULL
{TASK_MEMBERS}    ) held(key)
    WHERE t.task_id = ANY(targets) AND EXISTS (SELECT 1 FROM custom_benchmark_tasks c WHERE c.task_id = t.task_id)
$$"""  # noqa: E501
BENCHMARK_KEYS = f"""\
CREATE OR REPLACE FUNCTION custom_benchmark_key_rows(targets uuid[])
RETURNS TABLE (benchmark_id uuid, key text)
LANGUAGE sql STABLE AS $$
    SELECT b.benchmark_id, held.key
    FROM custom_benchmarks b
    CROSS JOIN LATERAL (
        SELECT 'audience:evidence'
        UNION SELECT 'bench:' || b.benchmark_id
        UNION SELECT 'bench:open'
            WHERE b.visibility = 'public'
                AND b.archived_at IS NULL
                AND b.deletion_started_at IS NULL
{BENCHMARK_MEMBERS}    ) held(key)
    WHERE b.benchmark_id = ANY(targets)
$$"""
ACCOUNT_KEYS = f"""CREATE OR REPLACE FUNCTION user_permission_keys(target text) RETURNS text[]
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
            WHEN 'admin' THEN ARRAY['audience:public', 'audience:signed_in', 'audience:evidence', 'audience:owner']
            END
            || ('user:' || u.user_id)
            || CASE WHEN u.role IN ('admin', 'dev') THEN ARRAY[]::text[] ELSE
                ARRAY['bench:open'] ||
                ARRAY(SELECT 'bench_owner:' || b.benchmark_id FROM custom_benchmarks b
                    WHERE b.owner_id = u.user_id ORDER BY 1)
                || ARRAY(SELECT 'bench:' || held.benchmark_id FROM (
                    SELECT b.benchmark_id FROM custom_benchmarks b
                    WHERE b.owner_id = u.user_id
                    UNION SELECT s.benchmark_id FROM custom_benchmark_shares s
                    WHERE s.user_id = u.user_id) held ORDER BY 1)
                || ARRAY(SELECT 'bench_edit:' || s.benchmark_id
                    FROM custom_benchmark_shares s
                    WHERE s.user_id = u.user_id AND s.can_edit
                        AND u.role IN ('contributor') ORDER BY 1)
{ACCOUNT_MEMBERS}            END
        END
    FROM users u WHERE u.user_id = target
$$"""  # noqa: E501
FUNCTIONS = (
    (TASK_KEYS, TASK_MEMBERS),
    (TASK_RUN_KEYS, TASK_MEMBERS),
    (BENCHMARK_KEYS, BENCHMARK_MEMBERS),
    (ACCOUNT_KEYS, ACCOUNT_MEMBERS),
)

#: What a membership write refreshes: the trigger prefix, its id column, and the ids a
#: row `r` names.
REFRESHES = (
    (
        "user_permissions",
        "user_id",
        "SELECT r.user_id FROM organizations o\n"
        "                WHERE o.organization_id = r.organization_id"
        " AND o.kind = 'shared'",
    ),
    (
        "behind_fork_asks",
        "benchmark_id",
        "SELECT b.benchmark_id FROM organizations g\n"
        "                JOIN custom_benchmarks b ON b.owner_id = r.user_id\n"
        "                WHERE g.organization_id = r.organization_id\n"
        "                    AND g.kind = 'shared'",
    ),
)
COLUMNS = "organization_id, user_id"


def _refresh_sql(prefix: str, column: str, named: str) -> str:
    """The function that refreshes what each changed membership names."""
    old, new = f"{prefix}_old_rows", f"{prefix}_new_rows"
    moved = f"""(
                (SELECT {COLUMNS} FROM {old}
                    EXCEPT SELECT {COLUMNS} FROM {new})
                UNION ALL
                (SELECT {COLUMNS} FROM {new}
                    EXCEPT SELECT {COLUMNS} FROM {old})
            )"""

    def refresh(rows: str) -> str:
        """Refresh every id *rows* name."""
        return f"""PERFORM refresh_{prefix}(ARRAY(
            SELECT DISTINCT named.{column} FROM {rows} r
            CROSS JOIN LATERAL ({named}) AS named({column})))"""

    return f"""CREATE FUNCTION {prefix}_organization_members() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        {refresh(new)};
    ELSIF TG_OP = 'DELETE' THEN
        {refresh(old)};
    ELSE
        {refresh(moved)};
    END IF;
    RETURN NULL;
END;
$$"""


def _fork_change(rows: str) -> str:
    """Queue the changed accounts for the worker that rebuilds fork origins."""
    # Review finding (a personal membership queues a rebuild too) is invalid: the new
    # account's own row queues one in that commit, and the worker serves both at once.
    # So is the one that a role in the rows breaks its replay: they hold `COLUMNS`.
    return f"""WITH changed_rows AS ({rows})
    INSERT INTO benchmark_member_fork_changes (source, rows)
    SELECT 'users', jsonb_agg(to_jsonb(r)) FROM changed_rows r
    HAVING count(*) > 0;"""


def _fork_sql() -> str:
    """The function that queues the changed accounts and wakes that worker."""
    old, new = "member_fork_old_rows", "member_fork_new_rows"
    moved = f"""(SELECT {COLUMNS} FROM {old} EXCEPT SELECT {COLUMNS} FROM {new})
        UNION ALL
        (SELECT {COLUMNS} FROM {new} EXCEPT SELECT {COLUMNS} FROM {old})"""
    return f"""CREATE FUNCTION member_fork_organization_members() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        {_fork_change(f"SELECT {COLUMNS} FROM {new}")}
    ELSIF TG_OP = 'DELETE' THEN
        {_fork_change(f"SELECT {COLUMNS} FROM {old}")}
    ELSE
        {_fork_change(moved)}
    END IF;
    IF FOUND THEN
        PERFORM pg_notify('ge_live_changes', 'queue:behind-forks');
    END IF;
    RETURN NULL;
END;
$$"""


#: Each trigger function on `organization_members`, by its prefix.
TRIGGERS = (
    *((prefix, _refresh_sql(prefix, *rest)) for prefix, *rest in REFRESHES),
    ("member_fork", _fork_sql()),
)
EVENTS = (
    ("INSERT", "NEW TABLE AS {0}_new_rows"),
    ("DELETE", "OLD TABLE AS {0}_old_rows"),
    ("UPDATE", "OLD TABLE AS {0}_old_rows\n    NEW TABLE AS {0}_new_rows"),
)

#: The revision whose `_create` writes a `queue_score_refresh()` trigger.
_BOARDS = run_path(
    str(Path(__file__).with_name("20261202_benchmark_access_marks_boards.py"))
)
#: Each family in a slot of the account's own benchmarks that another member has a
#: version of: the account's stored boards count a regrade on it only while a member.
BOARD_FAMILIES = (
    "SELECT t.org, t.name, NULL::uuid FROM changed c"
    " JOIN organizations o ON o.organization_id = c.organization_id"
    " AND o.kind = 'shared'"
    " JOIN custom_benchmarks b ON b.owner_id = c.user_id"
    " JOIN run_groups g ON g.custom_benchmark_id = b.benchmark_id"
    " JOIN run_group_tasks m ON m.group_id = g.group_id"
    " JOIN tasks t ON t.task_id = m.task_id"
    " JOIN tasks v ON v.org = t.org AND v.name = t.name"
    " AND v.organization_id = c.organization_id"
    " AND v.contributor_id IS DISTINCT FROM c.user_id"
    # And each task with a run retried or regraded on such a version, when the account
    # reads its benchmark's runs: the stored run count includes it only for a member.
    " UNION SELECT v.org, v.name, NULL::uuid FROM changed c"
    " JOIN organizations o ON o.organization_id = c.organization_id"
    " AND o.kind = 'shared'"
    " JOIN tasks v ON v.organization_id = c.organization_id"
    " AND v.contributor_id IS DISTINCT FROM c.user_id"
    " JOIN job_submissions j ON j.task_id = v.task_id"
    " LEFT JOIN trials s ON s.trial_id = j.retry_of_trial_id"
    " JOIN job_submissions p ON p.job_id IN"
    " (j.retry_of_job_id, j.source_agent_job_id, s.job_id)"
    " AND p.task_id IS DISTINCT FROM v.task_id"
    " JOIN tasks t ON t.org = v.org AND t.name = v.name"
    " JOIN run_group_tasks m ON m.task_id = t.task_id"
    " JOIN run_groups g ON g.group_id = m.group_id"
    " JOIN custom_benchmarks b ON b.benchmark_id = g.custom_benchmark_id"
    # Review finding (a teammate's private benchmark is left out) shown invalid:
    # membership opens that benchmark but none of its runs (`shared_group`).
    " AND (b.owner_id = c.user_id OR b.visibility = 'public'"
    " OR EXISTS (SELECT 1 FROM custom_benchmark_shares x"
    " WHERE x.benchmark_id = b.benchmark_id AND x.user_id = c.user_id))"
)
BOARD_EVENTS = (
    ("INSERT", _BOARDS["NEW"]),
    ("DELETE", _BOARDS["OLD"]),
    ("UPDATE", f"{_BOARDS['OLD']} {_BOARDS['NEW']}"),
)

_SHARED = "organizations o WHERE o.kind = 'shared' AND o.organization_id ="
#: Rewrite the keys of each shared organization's tasks, benchmarks and members.
KEY_REFRESHES = (
    "SELECT refresh_task_keys(ARRAY(SELECT t.task_id FROM tasks t"
    f" WHERE EXISTS (SELECT 1 FROM {_SHARED} t.organization_id)))",
    "SELECT refresh_task_run_keys(ARRAY(SELECT t.task_id FROM tasks t"
    f" WHERE EXISTS (SELECT 1 FROM {_SHARED} t.organization_id)))",
    "SELECT refresh_custom_benchmark_keys(ARRAY(SELECT b.benchmark_id"
    " FROM custom_benchmarks b"
    f" WHERE EXISTS (SELECT 1 FROM {_SHARED} b.organization_id)))",
    "SELECT refresh_user_permissions(ARRAY(SELECT m.user_id"
    " FROM organization_members m"
    f" WHERE EXISTS (SELECT 1 FROM {_SHARED} m.organization_id)))",
)


def _refresh_keys() -> None:
    """Rewrite the keys of everything in a shared organization."""
    for statement in KEY_REFRESHES:
        # bounded: shared organizations' rows alone; production had none on 2026-12-08.
        op.execute(statement)


def upgrade() -> None:
    """Add the members' keys, and keep them current as people join and leave."""
    for prefix, function in TRIGGERS:
        # bounded: DDL only; defines functions or triggers and touches no rows.
        op.execute(function)
        for event, rows in EVENTS:
            # bounded: DDL only; defines functions or triggers and touches no rows.
            op.execute(
                f"CREATE TRIGGER {prefix}_{event.lower()} AFTER {event}"
                f" ON organization_members\n    REFERENCING {rows.format(prefix)}\n"
                "    FOR EACH STATEMENT EXECUTE FUNCTION"
                f" {prefix}_organization_members()"
            )
    for event, rows in BOARD_EVENTS:
        # bounded: DDL only; defines functions or triggers and touches no rows.
        op.execute(
            _BOARDS["_create"](
                "organization_members", event, rows, BOARD_FAMILIES, COLUMNS
            )
        )
    for function, _ in FUNCTIONS:
        # bounded: DDL only; defines functions or triggers and touches no rows.
        op.execute(function)
    _refresh_keys()


def downgrade() -> None:
    """Drop the triggers and take the members' keys away again."""
    for event, _rows in BOARD_EVENTS:
        # bounded: DDL only; drops functions or triggers and touches no rows.
        op.execute(
            f"DROP TRIGGER IF EXISTS score_refresh_{event.lower()}"
            " ON organization_members"
        )
    for prefix, _ in TRIGGERS:
        for event, _rows in EVENTS:
            # bounded: DDL only; drops functions or triggers and touches no rows.
            op.execute(f"DROP TRIGGER {prefix}_{event.lower()} ON organization_members")
        # bounded: DDL only; drops functions or triggers and touches no rows.
        op.execute(f"DROP FUNCTION {prefix}_organization_members()")
    for function, members in FUNCTIONS:
        # bounded: DDL only; defines functions or triggers and touches no rows.
        op.execute(function.replace(members, ""))
    _refresh_keys()

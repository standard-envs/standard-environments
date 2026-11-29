"""Each task's stored keys (`task_keys`), the rule `task_access.visible_to` answers:
the SQL that builds them and the triggers that rewrite them in the writer's commit."""

from __future__ import annotations

from ge_api.db.tables.tasks import GENERATED_ORIGIN_UNAPPROVED
from ge_api.services.key_triggers import trigger_sql
from ge_api.services.run_visibility import EVIDENCE_KEY, audience_keys
from ge_core.models.review import ReviewState
from ge_core.models.task import SHARE_SCOPED, TaskVisibility
from ge_core.ports.identity import Principal, Role

#: The key every active account holds, operators too.
SIGNED_IN_KEY = audience_keys(Principal(user_id="", role=Role.CONTRIBUTOR))[-1]

#: Each table whose write changes a task's keys: the tasks a row `r` names, and the
#: columns an update must change before it names any task.
SOURCES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    (
        "tasks",
        # A parent that stops being curated closes the forks returned to it.
        "SELECT r.task_id UNION ALL SELECT x.fork_task_id FROM task_run_returns x\n"
        "                WHERE x.parent_task_id = r.task_id",
        ("task_id", "contributor_id", "visibility", "state", "generated_origin"),
    ),
    ("task_shares", "SELECT r.task_id", ("task_id", "user_id")),
    ("custom_benchmark_tasks", "SELECT r.task_id", ("benchmark_id", "task_id")),
    (
        "custom_benchmarks",
        "SELECT m.task_id FROM custom_benchmark_tasks m\n"
        "                WHERE m.benchmark_id = r.benchmark_id",
        ("benchmark_id", "visibility", "archived_at", "deletion_started_at"),
    ),
    ("task_run_returns", "SELECT r.fork_task_id", ("fork_task_id", "parent_task_id")),
)


def _keys_select(named: str) -> str:
    """The keys of the tasks *named* matches, one row each: the operators' key always,
    then `audience:signed_in` when every account reads the task, else its readers."""
    # Review finding (`bench:<id>` opens a member to its benchmark's owner, whom
    # `visible_to` asks for a share) stands as decided: access follows the benchmark
    # with no per-viewer exception, and a member is only ever its owner's own task
    # (`test_a_benchmark_owner_who_is_not_the_author_opens_its_members`).
    curated, listed = TaskVisibility.BENCHMARK.value, TaskVisibility.LISTED.value
    scoped = ", ".join(f"'{value}'" for value in sorted(v.value for v in SHARE_SCOPED))
    approved = f"t.generated_origin IS DISTINCT FROM '{GENERATED_ORIGIN_UNAPPROVED}'"
    return f"""SELECT t.task_id, held.key
    FROM tasks t
    CROSS JOIN LATERAL (SELECT
        t.visibility = '{curated}'
        OR (t.visibility = '{listed}' AND t.state = '{ReviewState.ACCEPTED.value}')
        OR EXISTS (SELECT 1 FROM task_run_returns x
            JOIN tasks p ON p.task_id = x.parent_task_id
            WHERE x.fork_task_id = t.task_id AND p.visibility = '{curated}')
        OR ({approved} AND EXISTS (SELECT 1 FROM custom_benchmark_tasks m
            JOIN custom_benchmarks b ON b.benchmark_id = m.benchmark_id
            WHERE m.task_id = t.task_id AND b.visibility = 'public'
                AND b.archived_at IS NULL AND b.deletion_started_at IS NULL))
        AS signed_in) audience
    CROSS JOIN LATERAL (
        SELECT '{EVIDENCE_KEY}'
        UNION SELECT '{SIGNED_IN_KEY}' WHERE audience.signed_in
        UNION SELECT 'user:' || t.contributor_id WHERE NOT audience.signed_in
        UNION SELECT 'user:' || s.user_id FROM task_shares s
            WHERE NOT audience.signed_in AND t.visibility IN ({scoped})
                AND s.task_id = t.task_id
        UNION SELECT 'bench:' || m.benchmark_id FROM custom_benchmark_tasks m
            WHERE NOT audience.signed_in AND {approved} AND m.task_id = t.task_id
    ) held(key)
    WHERE {named}"""


def _rows_sql() -> str:
    """The function that builds the named tasks' keys."""
    return f"""CREATE FUNCTION task_key_rows(targets uuid[])
RETURNS TABLE (task_id uuid, key text)
LANGUAGE sql STABLE AS $$
    {_keys_select("t.task_id = ANY(targets)")}
$$"""


#: Rewrites the named tasks' keys, first locking each one's operator key row in id
#: order: a refresh waits out another writer of the task there, and no request locks it.
_REFRESH = f"""CREATE FUNCTION refresh_task_keys(targets uuid[]) RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
    IF cardinality(targets) = 0 THEN
        RETURN;
    END IF;
    PERFORM 1 FROM task_keys
        WHERE task_id = ANY(targets) AND key = '{EVIDENCE_KEY}'
        ORDER BY task_id FOR UPDATE;
    DELETE FROM task_keys k WHERE k.task_id = ANY(targets) AND NOT EXISTS (
        SELECT 1 FROM task_key_rows(targets) w
        WHERE w.task_id = k.task_id AND w.key = k.key);
    INSERT INTO task_keys (task_id, key)
        SELECT w.task_id, w.key FROM task_key_rows(targets) w
        ON CONFLICT DO NOTHING;
END;
$$"""


def backfill_sql() -> str:
    """The statement that writes every task's keys into an empty `task_keys`, with no
    row locks: the migration's `CREATE TRIGGER`s hold writers off until it commits."""
    return f"INSERT INTO task_keys (task_id, key)\n    {_keys_select('true')}"


def task_key_sql() -> tuple[str, ...]:
    """Every statement that installs the stored keys: the two functions, then each
    source table's refresh function and triggers."""
    return (
        _rows_sql(),
        _REFRESH,
        *(
            statement
            for table, named, columns in SOURCES
            for statement in trigger_sql("task_keys", "task_id", table, named, columns)
        ),
    )

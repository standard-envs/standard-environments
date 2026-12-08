"""Each task's stored keys (`task_keys`, `task_access.visible_to`) and each custom
member's run keys (`task_run_keys`, `runnable_to`): their SQL and commit triggers."""

from __future__ import annotations

from ge_api.db.tables.tasks import GENERATED_ORIGIN_UNAPPROVED
from ge_api.services.key_triggers import trigger_sql
from ge_api.services.run_visibility import EVIDENCE_KEY, MEMBER_KEY, audience_keys
from ge_core.models.review import ReviewState
from ge_core.models.task import SHARE_SCOPED, TaskVisibility
from ge_core.ports.identity import Principal, Role

#: The key every active account holds, operators too.
SIGNED_IN_KEY = audience_keys(Principal(user_id="", role=Role.CONTRIBUTOR))[-1]
#: A live benchmark's run key, held by each account its edit share lets run members.
BENCH_EDIT_KEY = "bench_edit:"
#: The tasks that carry run keys: custom benchmark members, the page that reads them.
MEMBER_TASKS = (
    "EXISTS (SELECT 1 FROM custom_benchmark_tasks c WHERE c.task_id = t.task_id)"
)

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


def _keys_select(named: str, *, runnable: bool = False) -> str:
    """The keys of the tasks *named* matches, one row each: the operators' key always,
    then `audience:signed_in` when every account reads (*runnable*: runs) the task."""
    # Review finding (`bench:<id>` opens a member to its benchmark's owner, whom
    # `visible_to` asks for a share) stands as decided: access follows the benchmark
    # with no per-viewer exception, and a member is only ever its owner's own task
    # (`test_a_benchmark_owner_who_is_not_the_author_opens_its_members`).
    curated, listed = TaskVisibility.BENCHMARK.value, TaskVisibility.LISTED.value
    scoped = ", ".join(f"'{value}'" for value in sorted(v.value for v in SHARE_SCOPED))
    approved = f"t.generated_origin IS DISTINCT FROM '{GENERATED_ORIGIN_UNAPPROVED}'"
    accepted = ReviewState.ACCEPTED.value
    published = f"(t.visibility = '{listed}' AND t.state = '{accepted}')"
    # `runnable_to` drops the returned fork and grants a member through an edit share
    # on a live benchmark (`shared_task(edit=True)`), where reads take any share.
    returned = (
        ""
        if runnable
        else f"""
        OR EXISTS (SELECT 1 FROM task_run_returns x
            JOIN tasks p ON p.task_id = x.parent_task_id
            WHERE x.fork_task_id = t.task_id AND p.visibility = '{curated}')"""
    )
    benchmarks = (
        f"""'{BENCH_EDIT_KEY}' || m.benchmark_id FROM custom_benchmark_tasks m
            JOIN custom_benchmarks b ON b.benchmark_id = m.benchmark_id
            WHERE NOT audience.signed_in AND {approved} AND m.task_id = t.task_id
                AND b.archived_at IS NULL AND b.deletion_started_at IS NULL"""
        if runnable
        else f"""'bench:' || m.benchmark_id FROM custom_benchmark_tasks m
            WHERE NOT audience.signed_in AND {approved} AND m.task_id = t.task_id"""
    )
    return f"""SELECT t.task_id, held.key
    FROM tasks t
    CROSS JOIN LATERAL (SELECT
        t.visibility = '{curated}'
        OR {published}{returned}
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
        UNION SELECT {benchmarks}
        UNION SELECT '{MEMBER_KEY}' || o.organization_id FROM organizations o
            WHERE NOT audience.signed_in AND {approved}
                AND o.organization_id = t.organization_id AND o.kind = 'shared'
    ) held(key)
    WHERE {named}"""


def run_keys_select(named: str) -> str:
    """The run keys of the custom members *named* matches, one row each."""
    return _keys_select(f"{named} AND {MEMBER_TASKS}", runnable=True)


def _rows_sql(table: str) -> str:
    """The function that builds the named tasks' keys, or `task_run_keys`' run keys."""
    named = "t.task_id = ANY(targets)"
    select = run_keys_select(named) if table == "task_run_keys" else _keys_select(named)
    return f"""CREATE FUNCTION {table.removesuffix("s")}_rows(targets uuid[])
RETURNS TABLE (task_id uuid, key text)
LANGUAGE sql STABLE AS $$
    {select}
$$"""


def _refresh_sql(table: str) -> str:
    """Rewrites the named tasks' rows in *table*, first locking each task's operator key
    row in `task_keys`, in id order: a refresh waits out another writer of the task."""
    rows = f"{table.removesuffix('s')}_rows"
    return f"""CREATE FUNCTION refresh_{table}(targets uuid[]) RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
    IF cardinality(targets) = 0 THEN
        RETURN;
    END IF;
    PERFORM 1 FROM task_keys
        WHERE task_id = ANY(targets) AND key = '{EVIDENCE_KEY}'
        ORDER BY task_id FOR UPDATE;
    DELETE FROM {table} k WHERE k.task_id = ANY(targets) AND NOT EXISTS (
        SELECT 1 FROM {rows}(targets) w
        WHERE w.task_id = k.task_id AND w.key = k.key);
    INSERT INTO {table} (task_id, key)
        SELECT w.task_id, w.key FROM {rows}(targets) w
        ON CONFLICT DO NOTHING;
END;
$$"""


def _key_sql(table: str) -> tuple[str, ...]:
    """Every statement that installs *table*: the two functions, then each source
    table's refresh function and triggers."""
    return (
        _rows_sql(table),
        _refresh_sql(table),
        *(
            statement
            for source, named, columns in SOURCES
            for statement in trigger_sql(table, "task_id", source, named, columns)
        ),
    )


def task_key_sql() -> tuple[str, ...]:
    """Every statement that installs the stored keys."""
    return _key_sql("task_keys")


def task_run_key_sql() -> tuple[str, ...]:
    """Every statement that installs the stored run keys; `task_keys` statements fire
    first by trigger name, so a run-key refresh finds the operator row they lock."""
    return _key_sql("task_run_keys")

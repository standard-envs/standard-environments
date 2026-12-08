"""Authorization and inventory boundaries for human review."""

import operator
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from human_review_session_support import REVIEWER
from sqlalchemy.sql import operators, visitors

from ge_api.db.tables import RunGroup
from ge_api.services import human_review_access as access


def _has_filter(statement, column, op, value):
    """Match a column, comparison operator and literal in a SQL expression tree."""
    return any(
        getattr(getattr(node, "left", None), "name", None) == column
        and getattr(node, "operator", None) is op
        and getattr(getattr(node, "right", None), "value", None) == value
        for node in visitors.iterate(statement)
    )


async def test_archived_benchmark_allows_read_but_rejects_write(monkeypatch):
    """An editor can read archived reviews, but cannot record new ones."""
    group_id, benchmark_id, task_id = uuid4(), uuid4(), uuid4()
    group = SimpleNamespace(
        group_id=group_id, custom_benchmark_id=benchmark_id, submitted_by="owner"
    )
    benchmark = SimpleNamespace(archived_at=object(), deletion_started_at=None)
    session = SimpleNamespace()
    session.get = AsyncMock(return_value=group)

    async def execute(statement):
        """Return the benchmark only when the statement selects its id."""
        assert _has_filter(statement, "benchmark_id", operator.eq, benchmark_id)
        return SimpleNamespace(first=lambda: (benchmark, True))

    async def scalars(statement):
        """Answer the task and visibility reads for the requested task."""
        if statement.column_descriptions[0]["expr"] is access.Task:
            assert _has_filter(statement, "group_id", operator.eq, group_id)
            assert _has_filter(statement, "task_id", operator.eq, task_id)
            return [SimpleNamespace(task_id=task_id)]
        assert _has_filter(statement, "task_id", operators.in_op, [task_id])
        return [task_id]

    session.execute = AsyncMock(side_effect=execute)
    session.scalars = AsyncMock(side_effect=scalars)
    monkeypatch.setattr(access, "can_see_run_group", AsyncMock(return_value=True))
    assert await access._authorize(session, REVIEWER, group_id, task_id) == (
        group,
        False,
    )
    with pytest.raises(access.HumanReviewReadOnly, match="read-only"):
        await access._authorize(session, REVIEWER, group_id, task_id, write=True)
    session.get.assert_any_await(RunGroup, group_id)


async def test_authorize_rejects_missing_group_and_invisible_tasks(monkeypatch):
    """A missing group or a task without visibility never reaches the caller."""
    group_id, task_id = uuid4(), uuid4()
    session = SimpleNamespace(get=AsyncMock(return_value=None))
    with pytest.raises(access.HumanReviewNotFound, match="group"):
        await access._authorize(session, REVIEWER, group_id, task_id)
    group = SimpleNamespace(custom_benchmark_id=None, submitted_by=REVIEWER.user_id)
    session.get.return_value = group

    async def scalars(statement):
        """Expose the task in its group but hide it from this principal."""
        if statement.column_descriptions[0]["expr"] is access.Task:
            assert _has_filter(statement, "group_id", operator.eq, group_id)
            assert _has_filter(statement, "task_id", operator.eq, task_id)
            return [SimpleNamespace(task_id=task_id)]
        assert _has_filter(statement, "task_id", operators.in_op, [task_id])
        return []

    session.scalars = AsyncMock(side_effect=scalars)
    monkeypatch.setattr(access, "can_see_run_group", AsyncMock(return_value=True))
    with pytest.raises(access.HumanReviewNotFound, match="task"):
        await access._authorize(session, REVIEWER, group_id, task_id)


async def test_scope_separates_owner_private_and_shared_benchmarks():
    """The scope retains an owner only for owner and private benchmark groups."""
    group_id, benchmark_id = uuid4(), uuid4()
    group = SimpleNamespace(
        group_id=group_id, submitted_by="alice", custom_benchmark_id=None
    )
    result = SimpleNamespace(one=lambda: (True, "local", "scope-key"))

    async def execute(statement):
        """Read scope metadata only for this group's id."""
        assert _has_filter(statement, "group_id", operator.eq, group_id)
        return result

    session = SimpleNamespace(execute=AsyncMock(side_effect=execute))
    assert await access._scope(session, group) == access._Scope(
        None, "alice", "local", "scope-key"
    )
    group.custom_benchmark_id = benchmark_id
    assert await access._scope(session, group) == access._Scope(
        benchmark_id, "alice", "local", "scope-key"
    )
    result.one = lambda: (False, "local", "scope-key")
    assert await access._scope(session, group) == access._Scope(
        benchmark_id, None, "local", "scope-key"
    )


async def test_task_family_requires_matching_task():
    """The task's organization and name identify its version family."""
    task_id = uuid4()
    task = SimpleNamespace(org="acme", name="judge")
    session = SimpleNamespace(get=AsyncMock(return_value=task))
    assert await access._task_family(session, task_id) == ("acme", "judge")
    session.get.assert_awaited_once_with(access.Task, task_id)
    session.get.return_value = None
    with pytest.raises(access.HumanReviewNotFound, match="task"):
        await access._task_family(session, task_id)


async def test_sample_versions_maps_samples_by_slot():
    """Results follow sample ids even when the query returns slots in reverse order."""
    sample_a, sample_b, slot_a, slot_b, task_a, task_b = (uuid4() for _ in range(6))
    samples = [
        SimpleNamespace(sample_id=sample_a, slot_id=slot_a),
        SimpleNamespace(sample_id=sample_b, slot_id=slot_b),
    ]

    async def execute(statement):
        """Return exactly the slots selected by the statement."""
        selected = next(
            value
            for value in statement.compile().params.values()
            if isinstance(value, list)
        )
        assert set(selected) == {slot_a, slot_b}
        assert _has_filter(statement, "slot_id", operators.in_op, selected)
        return [(slot_b, task_b, 3), (slot_a, task_a, 1)]

    session = SimpleNamespace(execute=AsyncMock(side_effect=execute))
    assert await access.sample_versions(session, iter(samples)) == {
        sample_a: (task_a, 1),
        sample_b: (task_b, 3),
    }


def test_newest_contract_and_revisions_use_launch_time_and_version():
    """Select the newest launch, breaking contract ties by task version."""
    task_a, task_b = uuid4(), uuid4()

    def row(task_id, time, version, digest, snapshot):
        """Build the parts of an inventory row read by the selection helpers."""
        return SimpleNamespace(
            group=SimpleNamespace(created_at=time),
            version=SimpleNamespace(version=version),
            task=SimpleNamespace(
                task_id=task_id, task_digest=digest, review_snapshot=snapshot
            ),
        )

    rows = [
        row(task_a, 1, 1, "old", None),
        row(task_a, 2, 1, "new", {"executed_task_digest": "draft"}),
        row(task_b, 2, 2, "published", {}),
    ]
    assert access._contract_task(rows) is rows[2].task
    assert access._newest_revisions(rows) == {task_a: "draft", task_b: "published"}


async def test_inventory_refuses_missing_contract_and_multiple_attempts():
    """A launch without a captured contract or with retries cannot be reviewed."""
    group_id, task_id = uuid4(), uuid4()
    group = SimpleNamespace(group_id=group_id, n_attempts=1)

    task = SimpleNamespace(review_snapshot=None)

    async def scalar(statement):
        """Read a launch task only when both group and task ids match."""
        assert _has_filter(statement, "group_id", operator.eq, group_id)
        assert _has_filter(statement, "task_id", operator.eq, task_id)
        return task

    session = SimpleNamespace(scalar=AsyncMock(side_effect=scalar))
    with pytest.raises(access.HumanReviewConflict, match="no captured"):
        await access._inventory(session, group, task_id)
    task.review_snapshot = {"digest": "contract"}
    group.n_attempts = 2
    with pytest.raises(access.HumanReviewConflict, match="one attempt"):
        await access._inventory(session, group, task_id)


async def test_authorize_refuses_nonowner_writes(monkeypatch):
    """A user with visible tasks but no edit rights cannot save a review."""
    group_id, task_id = uuid4(), uuid4()
    group = SimpleNamespace(custom_benchmark_id=None, submitted_by="someone-else")
    session = SimpleNamespace(get=AsyncMock(return_value=group))

    async def scalars(statement):
        """Return the selected task when the group and visibility queries match."""
        if statement.column_descriptions[0]["expr"] is access.Task:
            assert _has_filter(statement, "group_id", operator.eq, group_id)
            assert _has_filter(statement, "task_id", operator.eq, task_id)
            return [SimpleNamespace(task_id=task_id)]
        assert _has_filter(statement, "task_id", operators.in_op, [task_id])
        return [task_id]

    session.scalars = AsyncMock(side_effect=scalars)
    monkeypatch.setattr(access, "can_see_run_group", AsyncMock(return_value=True))
    assert await access._authorize(session, REVIEWER, group_id, task_id) == (
        group,
        False,
    )
    with pytest.raises(access.HumanReviewReadOnly, match="Edit"):
        await access._authorize(session, REVIEWER, group_id, task_id, write=True)


def test_groups_in_scopes_benchmark_and_private_owner():
    """Shared and private benchmark predicates carry their scope boundaries."""
    benchmark_id = uuid4()
    shared = access._groups_in(access._Scope(benchmark_id, None, "local", "shared"))
    private = access._groups_in(
        access._Scope(benchmark_id, "alice", "local", "private")
    )
    shared_params = shared.compile().params.values()
    private_params = private.compile().params.values()
    assert benchmark_id in shared_params and "local" in shared_params
    assert (
        benchmark_id in private_params
        and "local" in private_params
        and "alice" in private_params
    )
    assert "NOT" in str(shared).upper()
    assert "NOT" not in str(private).upper()


async def test_collection_and_samples_filter_requested_identifiers():
    """Round and sample lookups retain their scope, family and collection filters."""
    collection_id = uuid4()
    scope = access._Scope(None, "alice", "local", "owner:alice")
    collection, sample = object(), object()

    async def scalar(statement):
        """Return the requested round only if all scope and family ids are present."""
        params = statement.compile().params.values()
        assert all(
            value in params for value in (scope.key, "org", "task", collection_id)
        )
        assert _has_filter(statement, "collection_id", operator.eq, collection_id)
        assert _has_filter(statement, "scope_key", operator.eq, scope.key)
        assert _has_filter(statement, "task_org", operator.eq, "org")
        assert _has_filter(statement, "task_name", operator.eq, "task")
        assert "DESC" in str(statement) and statement._limit_clause.value == 1
        return collection

    async def scalars(statement):
        """Return samples only for the requested collection, in sample order."""
        assert _has_filter(statement, "collection_id", operator.eq, collection_id)
        assert "ORDER BY" in str(statement) and "sample_id" in str(statement)
        return [sample]

    session = SimpleNamespace(
        scalar=AsyncMock(side_effect=scalar), scalars=AsyncMock(side_effect=scalars)
    )
    assert (
        await access._collection(session, scope, ("org", "task"), collection_id)
        is collection
    )
    assert await access._samples(session, collection_id) == [sample]


async def test_inventory_identity_changes_when_captured_contract_changes(monkeypatch):
    """Even with no final runs, changing the captured contract changes identity."""
    group_id, task_id = uuid4(), uuid4()
    group = SimpleNamespace(group_id=group_id, n_attempts=1)
    task = SimpleNamespace(review_snapshot={"digest": "first"}, task_digest="source")
    scope = access._Scope(None, "alice", "local", "owner:alice")

    async def scalar(statement):
        """Read only the requested launch's task."""
        assert _has_filter(statement, "group_id", operator.eq, group_id)
        assert _has_filter(statement, "task_id", operator.eq, task_id)
        return task

    async def execute(statement):
        """No final jobs means no trial can match the requested job ids."""
        params = statement.compile().params.values()
        assert any(value == [] for value in params)
        return SimpleNamespace(all=lambda: [])

    session = SimpleNamespace(
        scalar=AsyncMock(side_effect=scalar), execute=AsyncMock(side_effect=execute)
    )
    scope_mock = AsyncMock(return_value=scope)
    family_mock = AsyncMock(return_value=("org", "task"))
    rows_mock = AsyncMock(return_value=[])
    monkeypatch.setattr(access, "_scope", scope_mock)
    monkeypatch.setattr(access, "_task_family", family_mock)
    monkeypatch.setattr(access, "_inventory_rows", rows_mock)
    first = await access._inventory(session, group, task_id)
    task.review_snapshot["digest"] = "second"
    second = await access._inventory(session, group, task_id)
    assert first[:3] == (scope, task, []) and first[3] != second[3]
    scope_mock.assert_awaited_with(session, group)
    family_mock.assert_awaited_with(session, task_id)
    rows_mock.assert_awaited_with(session, scope, [("org", "task")])


async def test_review_event_bump_targets_scope_and_task_family():
    """Bump one event per matching group with a stable conflict update order."""
    scope = access._Scope(None, "alice", "local", "owner:alice")

    async def execute(statement):
        """Accept only an ordered scope- and family-filtered revision upsert."""
        params = statement.compile().params.values()
        assert all(value in params for value in ("alice", "local", "org", "task"))
        sql = str(statement).upper()
        assert "SELECT DISTINCT" in sql and "ORDER BY RUN_GROUPS.GROUP_ID" in sql
        assert "ON CONFLICT" in sql and "REVISION +" in sql

    session = SimpleNamespace(execute=AsyncMock(side_effect=execute))
    await access._touch_review_events(session, scope, ("org", "task"))
    session.execute.assert_awaited_once()

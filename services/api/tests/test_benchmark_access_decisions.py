"""Mocked benchmark access decisions and requested lock order; no database."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from custom_benchmarks_unit_support import ADMIN, OWNER
from selected_reads_support import Reads, bound

from ge_api.db.tables import CustomBenchmark, CustomBenchmarkTask, RunGroup, Task
from ge_api.services import benchmark_access as access
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role


async def test_lock_in_id_order_requests_mixed_modes_in_selected_order() -> None:
    """The sorted ID read is followed by one lock per row, with its selected mode."""
    first, second = UUID(int=1), UUID(int=2)
    where = CustomBenchmark.benchmark_id.in_([second, first])
    exclusive = CustomBenchmark.owner_id == OWNER.user_id
    session = Reads(
        {
            ("benchmark_id", "_no_label"): [[(first, True), (second, False)]],
            ("benchmark_id",): [[(first,)], [(second,)]],
        }
    )
    execute = AsyncMock(wraps=session.execute)
    session.execute = execute

    await access.lock_in_id_order(session, where, exclusive)

    read, first_lock, second_lock = [args.args[0] for args in execute.await_args_list]
    assert read.whereclause.compare(where)
    assert read.selected_columns[1].compare(exclusive)
    assert tuple(col.key for col in read._order_by_clauses) == ("benchmark_id",)
    assert read._for_update_arg is None
    assert bound(first_lock) == [first]
    assert bound(second_lock) == [second]
    assert first_lock._for_update_arg.read is False
    assert second_lock._for_update_arg.read is True


@pytest.mark.parametrize(
    ("role", "archived", "deleting", "expected"),
    [
        (Role.CONTRIBUTOR, False, False, True),
        (Role.ADMIN, False, False, True),
        (Role.DEV, False, False, True),
        (Role.LAB, False, False, False),
        (Role.CONTRIBUTOR, True, False, False),
        (Role.CONTRIBUTOR, False, True, False),
    ],
)
def test_edit_grants_require_write_role_and_live_benchmark(
    role: Role, archived: bool, deleting: bool, expected: bool
) -> None:
    """A role and the benchmark's live state both determine edit eligibility."""
    principal = Principal(user_id="recipient", role=role)
    now = datetime(2026, 12, 8, tzinfo=UTC)
    row = SimpleNamespace(
        archived_at=now if archived else None,
        deletion_started_at=now if deleting else None,
    )
    assert access.edit_grant_applies(principal, row) is expected


@pytest.mark.parametrize("principal", [OWNER, ADMIN])
async def test_task_owner_and_operator_need_no_benchmark_grant_lock(
    monkeypatch: pytest.MonkeyPatch, principal: Principal
) -> None:
    """Direct authority does not request a shared benchmark row lock."""
    row = SimpleNamespace(task_id=uuid4(), contributor_id=OWNER.user_id)
    session = Reads({})
    lock = AsyncMock()
    monkeypatch.setattr(access, "lock_in_id_order", lock)

    await access.lock_task_benchmark_grants(session, row, principal)

    lock.assert_not_awaited()
    assert not session.asked


async def test_foreign_task_lock_passes_membership_and_edit_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Lock only benchmarks holding this task, with edit selecting exclusive mode."""
    principal = Principal(user_id="editor", role=Role.CONTRIBUTOR)
    row = SimpleNamespace(task_id=uuid4(), contributor_id=OWNER.user_id)
    edit = sa.column("editor", sa.Boolean)
    public = sa.column("published", sa.Boolean)
    grant = Mock(return_value=edit)
    lock = AsyncMock()
    monkeypatch.setattr(access, "benchmark_grant", grant)
    monkeypatch.setattr(access, "public_benchmark", Mock(return_value=public))
    monkeypatch.setattr(access, "lock_in_id_order", lock)
    session = Reads({})

    await access.lock_task_benchmark_grants(session, row, principal)

    grant.assert_called_once_with(principal, CustomBenchmark.benchmark_id, edit=True)
    lock.assert_awaited_once()
    locked_session, condition, mode = lock.await_args.args
    assert locked_session is session
    assert mode is edit
    assert len(condition.clauses) == 2
    membership, permission = condition.clauses
    assert membership.compare(
        CustomBenchmark.benchmark_id.in_(
            sa.select(CustomBenchmarkTask.benchmark_id).where(
                CustomBenchmarkTask.task_id == row.task_id
            )
        )
    )
    assert permission.compare(sa.or_(edit, public).self_group())


def test_saved_benchmark_context_uses_the_exact_benchmark() -> None:
    """Stored evaluation reads use their benchmark context rather than an account."""
    benchmark = uuid4()

    clause = access.shared_group(None, benchmark_id=benchmark)

    assert benchmark in bound(clause)
    assert "public" in bound(clause)
    private = clause.clauses[0]
    assert private.operator is sa.sql.operators.inv
    assert any(
        isinstance(node, sa.Column) and node.compare(RunGroup.owner_only.expression)
        for node in sa.sql.visitors.iterate(private)
    )
    assert len(clause.clauses) == 2


def test_operator_evaluation_access_is_direct() -> None:
    """Operators do not need to join a benchmark's sharing predicate."""
    assert isinstance(access.benchmark_evaluation_access(ADMIN), sa.sql.elements.True_)


def test_slot_version_access_keeps_exact_version_or_current_read_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The slot keeps its own version; other versions use the stored read context."""
    benchmark = uuid4()
    job_task = sa.column("job_task", sa.Uuid)
    slot_task = sa.column("slot_task", sa.Uuid)
    allowed = sa.column("readable", sa.Boolean)
    visible = Mock(return_value=allowed)
    monkeypatch.setattr(access, "visible_to", visible)

    clause = access.slot_version_readable(
        OWNER, job_task, slot_task, benchmark_id=benchmark
    )

    visible.assert_called_once_with(OWNER, benchmark_id=benchmark)
    exact, other = clause.clauses
    assert exact.compare(job_task.is_not_distinct_from(slot_task))
    assert other.element.element.whereclause.compare(
        sa.and_(Task.task_id == job_task, allowed)
    )


@pytest.mark.parametrize("missing", [False, True])
async def test_shared_group_read_refuses_missing_or_owner_only_without_lookup(
    missing: bool,
) -> None:
    """No share lookup is requested for an absent or owner-only group."""
    group = None if missing else SimpleNamespace(group_id=uuid4(), owner_only=True)
    session = Reads({})

    assert await access.may_read_shared_group(session, group, OWNER) is False
    assert not session.asked


@pytest.mark.parametrize("granted", [False, True])
async def test_shared_group_read_checks_current_grant_for_exact_group(
    granted: bool,
) -> None:
    """The read follows the current grant answer for the requested group."""
    group = SimpleNamespace(group_id=uuid4(), owner_only=False)
    session = Reads({("_no_label",): [granted]})

    assert await access.may_read_shared_group(session, group, OWNER) is granted

    (statement,) = session.asked[("_no_label",)]
    assert group.group_id in bound(statement)
    assert OWNER.user_id in bound(statement)


@pytest.mark.parametrize(
    ("visibility", "own", "granted", "expected"),
    [
        (TaskVisibility.PRIVATE, True, False, True),
        (TaskVisibility.PRIVATE, False, True, True),
        (TaskVisibility.PRIVATE, False, False, False),
        (TaskVisibility.LISTED, True, True, False),
    ],
)
async def test_private_save_uses_only_needed_edit_grant(
    monkeypatch: pytest.MonkeyPatch,
    visibility: TaskVisibility,
    own: bool,
    granted: bool,
    expected: bool,
) -> None:
    """Private saves use ownership first, otherwise an exact Edit grant."""
    row = SimpleNamespace(
        task_id=uuid4(),
        visibility=visibility,
        contributor_id=OWNER.user_id if own else "another-owner",
    )
    grant = Mock(return_value=sa.column("granted", sa.Boolean))
    monkeypatch.setattr(access, "shared_task", grant)
    session = Reads({("granted",): [granted]})

    assert await access.may_save_private_task(session, row, OWNER) is expected

    if visibility is TaskVisibility.PRIVATE and not own:
        grant.assert_called_once_with(OWNER, row.task_id, edit=True)
        (statement,) = session.asked[("granted",)]
        assert statement.selected_columns[0].compare(grant.return_value)
    else:
        grant.assert_not_called()
        assert not session.asked

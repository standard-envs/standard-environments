"""A benchmark takes only task versions its owner contributed, never one shared with
them, so no owner can later lose a member task of their own benchmark."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest
from custom_benchmarks_unit_support import (
    CAPABILITY,
    DOMAINS,
    OWNER,
    Scalars,
    Session,
    benchmark,
    task,
)
from custom_benchmarks_unit_support import member_locks as member_locks
from custom_benchmarks_unit_support import notices as notices
from sqlalchemy.sql import operators

import ge_api.services.custom_benchmarks as cb
from ge_api.db.tables import CustomBenchmarkTask, Task

pytestmark = pytest.mark.usefixtures("member_locks")


def _keeps(criterion: Any, row: Task) -> bool:
    """Whether *row* passes one `==` or `IN` criterion; any other kind fails."""
    value = getattr(row, criterion.left.key)
    if criterion.operator is operators.eq:
        return value == criterion.right.value
    assert criterion.operator is operators.in_op, criterion
    return value in criterion.right.value


class HeldTasks(Session):
    """A session whose task read applies the statement's own WHERE to the rows held."""

    def __init__(self, *held: Task, **queued: Any) -> None:
        """Hold *held* as the stored tasks; *queued* answers every other read."""
        super().__init__(**queued)
        self.held = held

    async def scalars(self, statement: Any) -> Scalars:
        """The held tasks the statement selects, else the next queued batch."""
        if statement.column_descriptions[0]["entity"] is not Task:
            return await super().scalars(statement)
        return Scalars(
            row
            for row in self.held
            if all(_keeps(each, row) for each in statement._where_criteria)
        )


@pytest.fixture
def marks(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """The board marking a member write ends with, which these tests only count."""
    mark = AsyncMock()
    monkeypatch.setattr(cb, "_rewrite_members", AsyncMock(return_value=set()))
    monkeypatch.setattr(cb, "_mark_member_boards", mark)
    return mark


async def _add(write: str, session: Session, *versions: Task) -> None:
    """Put *versions* in a benchmark of the owner's: an existing one, or a new one."""
    references = [(version.task_id, version.digest) for version in versions]
    if write == "create":
        fields = cb.BenchmarkFields(
            "Ledger", "Books", (DOMAINS[0],), (CAPABILITY,), (), ()
        )
        await cb.create_custom_benchmark(session, OWNER, fields, references)
    else:
        edit = cb.append_owned_tasks if write == "append" else cb.replace_owned_tasks
        await edit(session, OWNER, benchmark().benchmark_id, references)


def _session(write: str, *held: Task) -> HeldTasks:
    """The stored tasks and the other reads *write* makes on the way to a new member."""
    if write == "create":
        return HeldTasks(*held, executes=[[(0,)]])
    live = benchmark()
    return HeldTasks(*held, scalar=[live, live], scalars=[[]], executes=[[(0,)]])


@pytest.mark.parametrize("write", ["append", "replace", "create"])
async def test_a_task_only_shared_with_the_owner_is_refused(
    write: str, marks: AsyncMock, notices: AsyncMock
) -> None:
    """Naming another author's task, even beside an owned one, is refused with that
    reason, and no row, mark or notice follows."""
    owned, shared = task("owned"), task("shared", contributor_id="author-2")
    session = _session(write, owned, shared)

    with pytest.raises(
        cb.CustomBenchmarkInvalid,
        match="exact task versions belonging to this benchmark's owner",
    ):
        await _add(write, session, owned, shared)

    assert (session.added, marks.await_count, notices.await_count) == ([], 0, 0)


@pytest.mark.parametrize("write", ["append", "create"])
async def test_the_owners_own_task_goes_in(write: str, marks: AsyncMock) -> None:
    """The owner's own version becomes the one member, and its boards are marked."""
    owned, shared = task("owned"), task("shared", contributor_id="author-2")
    session = _session(write, owned, shared)

    await _add(write, session, owned)

    members = [row for row in session.added if isinstance(row, CustomBenchmarkTask)]
    assert [(row.task_id, row.task_digest) for row in members] == [
        (owned.task_id, owned.digest)
    ]
    marks.assert_awaited_once()

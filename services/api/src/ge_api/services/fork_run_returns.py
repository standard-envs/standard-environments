"""Count an unedited fork's runs on the Library task it was forked from."""

from __future__ import annotations

from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import ScoreRefreshQueue, Task, TaskRunReturn
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal


class ForkRunReturnMissing(LookupError):
    """No task has this id."""


class ForkRunReturnRefused(ValueError):
    """The task is not an unedited fork of a Library task."""


async def _library_parent(session: AsyncSession, fork: Task) -> Task:
    """*fork*'s Library parent; a task that ran other files is refused."""
    if fork.forked_from_digest is None:
        raise ForkRunReturnRefused("this task is not a fork")
    if fork.version != 1 or fork.source_draft_revision_id is not None:
        raise ForkRunReturnRefused(
            "this fork was edited, so its runs are of different files"
        )
    parent = await session.scalar(
        sa.select(Task).where(Task.digest == fork.forked_from_digest)
    )
    if parent is None or parent.visibility != TaskVisibility.BENCHMARK:
        raise ForkRunReturnRefused("this fork's parent is not a Library task")
    return parent


def _refresh_family(session: AsyncSession, org: str, name: str) -> None:
    """Queue the `org/name` family, which marks the boards holding it for a rebuild."""
    session.add(ScoreRefreshQueue(task_org=org, task_name=name))


async def return_runs(
    session: AsyncSession, principal: Principal, fork_task_id: UUID
) -> TaskRunReturn:
    """Count the fork's runs on its parent's benchmarks; repeating changes nothing."""
    fork = await session.get(Task, fork_task_id)
    if fork is None:
        raise ForkRunReturnMissing(f"no task {fork_task_id}")
    parent = await _library_parent(session, fork)
    inserted = await session.scalar(
        insert(TaskRunReturn)
        .values(
            fork_task_id=fork.task_id,
            fork_digest=fork.digest,
            parent_task_id=parent.task_id,
            parent_org=parent.org,
            parent_name=parent.name,
            parent_version=parent.version,
            returned_by=principal.user_id,
        )
        .on_conflict_do_nothing(index_elements=[TaskRunReturn.fork_task_id])
        .returning(TaskRunReturn.fork_task_id)
    )
    if inserted is not None:
        _refresh_family(session, parent.org, parent.name)
    return await session.get_one(TaskRunReturn, fork_task_id)


async def undo_return(session: AsyncSession, fork_task_id: UUID) -> None:
    """Stop counting the fork's runs on its parent's benchmarks, if returned."""
    found = await session.get(TaskRunReturn, fork_task_id)
    if found is None:
        return
    await session.delete(found)
    _refresh_family(session, found.parent_org, found.parent_name)

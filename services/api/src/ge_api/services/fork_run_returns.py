"""Count an unedited fork's runs on the Library task it was forked from."""

from __future__ import annotations

import logging
from collections.abc import Iterable
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute, aliased

from ge_api.db.base import uuid_array
from ge_api.db.tables import (
    CustomBenchmarkTask,
    ScoreRefreshQueue,
    Task,
    TaskEnvironmentImage,
    TaskRunReturn,
)
from ge_api.services.fork_lineage import unedited_forks
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal
from ge_core.ports.storage import ObjectStorage

logger = logging.getLogger(__name__)


class ForkRunReturnMissing(LookupError):
    """No task has this id."""


class ForkRunReturnRefused(ValueError):
    """The task is not an unedited fork of a Library task, or its images differ."""


_IMAGES_DIFFER = (
    "this fork binds its images differently from its parent, "
    "so a later run could use another environment"
)


async def bound_images(session: AsyncSession, task_id: UUID) -> set[UUID]:
    """The image rows one task version is bound to, resolved or not."""
    return set(
        await session.scalars(
            sa.select(TaskEnvironmentImage.image_id).where(
                TaskEnvironmentImage.task_id == task_id
            )
        )
    )


async def _library_parent(
    session: AsyncSession, principal: Principal, storage: ObjectStorage, fork: Task
) -> Task:
    """*fork*'s Library parent; a task that ran other files is refused."""
    if fork.forked_from_digest is None:
        raise ForkRunReturnRefused("this task is not a fork")
    if fork.task_id not in await unedited_forks(
        session, principal, storage, [fork.task_id]
    ):
        raise ForkRunReturnRefused(
            "this fork was edited, so its runs are of different files"
        )
    parent = await session.scalar(
        sa.select(Task).where(Task.digest == fork.forked_from_digest)
    )
    if parent is None or parent.visibility != TaskVisibility.BENCHMARK:
        raise ForkRunReturnRefused("this fork's parent is not a Library task")
    # Review finding shown invalid: GCP Batch maps images globally, but a return also
    # counts later runs on any allowed lane, so only identical bindings keep them in
    # one environment, and a Batch-only fork with pins of its own stays refused. Runs
    # from before a republish count: no board groups by the image a run used.
    if await bound_images(session, fork.task_id) != await bound_images(
        session, parent.task_id
    ):
        raise ForkRunReturnRefused(_IMAGES_DIFFER)
    return parent


def _refresh_family(session: AsyncSession, org: str, name: str) -> None:
    """Queue the `org/name` family, which marks the boards holding it for a rebuild."""
    session.add(ScoreRefreshQueue(task_org=org, task_name=name))


async def return_runs(
    session: AsyncSession,
    principal: Principal,
    storage: ObjectStorage,
    fork_task_id: UUID,
) -> TaskRunReturn:
    """Count the fork's runs on its parent's benchmarks and commit, refusing if the
    images then differ; repeating changes nothing."""
    fork = await session.get(Task, fork_task_id)
    if fork is None:
        raise ForkRunReturnMissing(f"no task {fork_task_id}")
    parent = await _library_parent(session, principal, storage, fork)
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
    # Commit, then revalidate: whichever of this and an image re-import commits second
    # removes the other's stale return, so a row gone by the read below is refused.
    await session.commit()
    await revalidate_returns(session, [fork_task_id])
    await session.commit()
    row = await session.get(TaskRunReturn, fork_task_id, populate_existing=True)
    if row is None:
        raise ForkRunReturnRefused(_IMAGES_DIFFER)
    return row


async def return_removed_forks(
    session: AsyncSession,
    principal: Principal,
    storage: ObjectStorage,
    task_ids: Iterable[UUID],
) -> None:
    """Return each fork an admin's committed member edit dropped and no benchmark still
    lists, as the return route would; a refusal or failure is logged; the rest go on."""
    if not principal.is_admin:
        return
    forks = list(
        await session.scalars(
            sa.select(Task.task_id)
            .where(
                Task.task_id == sa.any_(uuid_array(task_ids)),
                Task.forked_from_digest.is_not(None),
                # One still listed has not left, and a board listing it beside its
                # parent would count its runs twice once returned.
                # Review finding shown invalid (an append racing this read): one
                # committing just after the return leaves the same listed returned
                # fork, since no append undoes a return, so a lock changes nothing.
                ~sa.exists().where(CustomBenchmarkTask.task_id == Task.task_id),
            )
            .order_by(Task.task_id)
        )
    )
    # Review finding shown invalid (serial returns): only an admin's PUT /tasks
    # returns its dropped forks; the 12,000-task repository replace never reaches
    # here, and no measured delay backs a batched rewrite (Evidence rule 4).
    for fork_task_id in forks:
        try:
            await return_runs(session, principal, storage, fork_task_id)
        except ForkRunReturnRefused as refused:
            await session.rollback()
            await _drop_stale_return(session, fork_task_id)
            logger.info("dropped fork %s kept its runs: %s", fork_task_id, refused)
        except Exception as exc:
            # The edit has committed, so one fork's failure must not answer 500 for it.
            await session.rollback()
            await _log_failed_return(session, fork_task_id, exc)


async def _drop_stale_return(session: AsyncSession, fork_task_id: UUID) -> None:
    """Drop a row an interrupted image change left stale, as that import's pass would;
    the edit has committed, so a failure here is logged, never answered."""
    try:
        await revalidate_returns(session, [fork_task_id])
        await session.commit()
    except Exception as exc:
        await session.rollback()
        logger.error(
            "dropped fork %s kept its runs; its stale return was not rechecked: %s",
            fork_task_id,
            exc,
            exc_info=exc,
        )


async def _log_failed_return(
    session: AsyncSession, fork_task_id: UUID, error: Exception
) -> None:
    """Log a dropped fork whose return failed and whether its row stayed; the edit has
    committed, so a status read that fails too is logged, never answered."""
    try:
        # `return_runs` commits its row before the image recheck, so it may stay.
        stays = await session.get(TaskRunReturn, fork_task_id, populate_existing=True)
    except Exception as lookup:
        await session.rollback()
        logger.error(
            "dropped fork %s kept or regained its runs after an error; its status "
            "read failed too: %s",
            fork_task_id,
            lookup,
            exc_info=error,
        )
        return
    if stays:
        logger.error(
            "dropped fork %s stays returned after an error; its next return or "
            "re-import rechecks its images",
            fork_task_id,
            exc_info=error,
        )
    else:
        logger.error(
            "dropped fork %s kept its runs after an error",
            fork_task_id,
            exc_info=error,
        )


async def undo_return(session: AsyncSession, fork_task_id: UUID) -> None:
    """Stop counting the fork's runs on its parent's benchmarks, if returned."""
    found = await session.get(TaskRunReturn, fork_task_id)
    if found is None:
        return
    await session.delete(found)
    _refresh_family(session, found.parent_org, found.parent_name)


def _bound_beyond(
    task: InstrumentedAttribute[UUID], other: InstrumentedAttribute[UUID]
) -> sa.ColumnElement[bool]:
    """Whether *task* is bound to an image row that *other* is not."""
    mine, theirs = aliased(TaskEnvironmentImage), aliased(TaskEnvironmentImage)
    return sa.exists().where(
        mine.task_id == task,
        ~sa.exists().where(theirs.task_id == other, theirs.image_id == mine.image_id),
    )


async def revalidate_returns(
    session: AsyncSession, task_ids: Iterable[UUID]
) -> set[UUID]:
    """Stop counting each return naming one of *task_ids* whose fork and parent bind
    different images now, and give the forks removed; a repeat removes nothing."""
    ids = uuid_array(task_ids)
    fork, parent = TaskRunReturn.fork_task_id, TaskRunReturn.parent_task_id
    gone = await session.execute(
        sa.delete(TaskRunReturn)
        .where(
            sa.or_(fork == sa.any_(ids), parent == sa.any_(ids)),
            sa.or_(_bound_beyond(fork, parent), _bound_beyond(parent, fork)),
        )
        .returning(fork, TaskRunReturn.parent_org, TaskRunReturn.parent_name)
    )
    rows = gone.all()
    for org, name in {(row.parent_org, row.parent_name) for row in rows}:
        _refresh_family(session, org, name)
    return {row.fork_task_id for row in rows}

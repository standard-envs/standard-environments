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
    CustomBenchmark,
    ScoreRefreshQueue,
    Task,
    TaskEnvironmentImage,
    TaskRunReturn,
)
from ge_api.services.fork_lineage import unedited_forks
from ge_api.services.lock_order import lock_families
from ge_api.services.task_access import public_benchmark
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
    from ge_api.services.canonical_task_counts import lock_task_writes

    # The insert's trigger writes the fork's keys, so member rows and keys lock first,
    # after the rows its two foreign keys check.
    families = [(parent.org, parent.name), (fork.org, fork.name)]
    await lock_task_writes(
        session,
        referenced=[fork.task_id, parent.task_id],
        keys=[fork.task_id],
        families=families,
    )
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
        # The parent drain can carry this fork's vote before the return is visible.
        await lock_families(session, families)
        _refresh_family(session, parent.org, parent.name)
    # Commit, then revalidate: whichever of this and an image re-import commits second
    # removes the other's stale return, so a row gone by the read below is refused.
    await session.commit()
    # Review finding (a row kept after a failed recheck) shown invalid: the row stays
    # only if an image re-import commits between this return's image check and its
    # commit, and then this recheck fails. The failure is logged with the row's state,
    # and the fork's next image repair rechecks it; a refused return never gets here.
    await revalidate_returns(session, [fork_task_id])
    await session.commit()
    row = await session.get(TaskRunReturn, fork_task_id, populate_existing=True)
    if row is None:
        raise ForkRunReturnRefused(_IMAGES_DIFFER)
    return row


async def _returned_after_failure(
    session: AsyncSession, fork_task_id: UUID
) -> bool | None:
    """Roll back a return that refused or failed, then say whether the fork is still
    returned; None when the database cannot say, and that read failure is logged."""
    try:
        await session.rollback()
        row = await session.get(TaskRunReturn, fork_task_id, populate_existing=True)
    except Exception:
        logger.exception(
            "dropped fork %s: its return state could not be read", fork_task_id
        )
        # A failed read aborts the transaction, so the next fork needs a rollback here.
        try:
            await session.rollback()
        except Exception:
            logger.exception(
                "dropped fork %s: the rollback after its failed read also failed",
                fork_task_id,
            )
        return None
    return row is not None


async def return_removed_forks(
    session: AsyncSession,
    principal: Principal,
    storage: ObjectStorage,
    benchmark_id: UUID,
    task_ids: Iterable[UUID],
) -> None:
    """Return each fork an admin's saved member edit dropped from a live published
    benchmark; a refusal or failure is logged and the other forks still return."""
    # A publish can commit between a contributor's save and the gate below, so only
    # an admin's save may return runs.
    if not principal.is_admin:
        return
    removed = sorted(task_ids)
    # A return publishes the fork's runs, so an edit to an unpublished, archived or
    # deleting benchmark leaves them for POST /forks/{id}/return-runs.
    try:
        published = await session.scalar(
            sa.select(CustomBenchmark.benchmark_id).where(
                CustomBenchmark.benchmark_id == benchmark_id, public_benchmark()
            )
        )
        if published is None:
            return
        forks = list(
            await session.scalars(
                sa.select(Task.task_id)
                .where(
                    Task.task_id == sa.any_(uuid_array(removed)),
                    Task.forked_from_digest.is_not(None),
                )
                .order_by(Task.task_id)
            )
        )
    except Exception:
        # The member edit has already committed, so a failed check must not fail it.
        try:
            await session.rollback()
        except Exception:
            logger.exception(
                "dropped forks of benchmark %s: the rollback after its failed check "
                "also failed",
                benchmark_id,
            )
        # Review finding (drop log exceeds the entry size) shown invalid: a drop names
        # at most one benchmark's members, which production keeps far below the logging
        # entry limit. No cap (Code rule 12).
        logger.exception(
            "dropped tasks of benchmark %s kept their runs (the publication check or "
            "fork lookup failed, so forks among them are unknown): %s",
            benchmark_id,
            ", ".join(str(task_id) for task_id in removed),
        )
        return
    for fork_task_id in forks:
        try:
            # Review finding (one return per dropped fork) shown invalid: each return
            # runs after the member edit commits, one fork at a time. No measurement
            # shows a cost, and the Evidence rules need a baseline before any change.
            await return_runs(session, principal, storage, fork_task_id)
        except ForkRunReturnRefused as refused:
            returned = await _returned_after_failure(session, fork_task_id)
            if returned is False:
                logger.info("dropped fork %s kept its runs: %s", fork_task_id, refused)
            else:
                _log_failed_return(fork_task_id, returned)
        except Exception:
            # The member edit has already committed, so one fork must not fail it.
            _log_failed_return(
                fork_task_id, await _returned_after_failure(session, fork_task_id)
            )


def _log_failed_return(fork_task_id: UUID, returned: bool | None) -> None:
    """Log what a failed or refused return left: returned, kept, or unknown."""
    if returned is None:
        logger.exception(
            "dropped fork %s kept or lost its runs after an error; its return "
            "state is unknown",
            fork_task_id,
        )
    elif returned:
        logger.exception(
            "dropped fork %s stays returned after an error; the fork's next "
            "image repair rechecks it",
            fork_task_id,
        )
    else:
        logger.exception("dropped fork %s kept its runs after an error", fork_task_id)


async def undo_return(session: AsyncSession, fork_task_id: UUID) -> None:
    """Stop counting the fork's runs on its parent's benchmarks, if returned."""
    found = await session.get(TaskRunReturn, fork_task_id)
    if found is None:
        return
    from ge_api.services.canonical_task_counts import lock_task_writes

    # The delete's trigger rewrites the fork's keys and member rows (`lock_order.py`).
    await lock_task_writes(
        session,
        keys=[fork_task_id],
        families=[(found.parent_org, found.parent_name)],
        task_ids=[fork_task_id],
    )
    fork_task = await session.get(Task, fork_task_id)
    await session.delete(found)
    families = {(found.parent_org, found.parent_name)}
    if fork_task is not None:
        families.add((fork_task.org, fork_task.name))
    for org, name in sorted(families):
        _refresh_family(session, org, name)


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
    from ge_api.services.canonical_task_counts import lock_task_writes

    task_ids = list(task_ids)
    ids = uuid_array(task_ids)
    fork, parent = TaskRunReturn.fork_task_id, TaskRunReturn.parent_task_id
    named = list(
        await session.scalars(
            sa.select(fork).where(sa.or_(fork == sa.any_(ids), parent == sa.any_(ids)))
        )
    )
    if not named:
        return set()
    # The delete's trigger rewrites these forks' keys and member rows (`lock_order.py`);
    # a return committed after this read is rechecked by its own `return_runs`.
    await lock_task_writes(session, keys=named, task_ids=task_ids)
    gone = await session.execute(
        sa.delete(TaskRunReturn)
        .where(
            fork == sa.any_(uuid_array(named)),
            sa.or_(_bound_beyond(fork, parent), _bound_beyond(parent, fork)),
        )
        .returning(fork, TaskRunReturn.parent_org, TaskRunReturn.parent_name)
    )
    rows = gone.all()
    families = {(row.parent_org, row.parent_name) for row in rows}
    removed_ids = {row.fork_task_id for row in rows}
    if removed_ids:
        fork_families = await session.execute(
            sa.select(Task.org, Task.name)
            .where(Task.task_id == sa.any_(uuid_array(sorted(removed_ids))))
            .distinct()
        )
        families.update((org, name) for org, name in fork_families.all())
    for org, name in sorted(families):
        _refresh_family(session, org, name)
    return removed_ids

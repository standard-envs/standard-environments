"""Run ends: when a run has nothing left going, mark the boards that count it and ask
their rebuilds; okf/architectures/analyze-board.md, "Run ends"."""

from __future__ import annotations

from collections.abc import Collection
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_session
from sqlalchemy.orm import Session
from sqlalchemy.util import await_only

from ge_api.db.base import uuid_array
from ge_api.db.session import SETTLED_KEY
from ge_api.db.tables import (
    CustomBenchmark,
    JobSubmission,
    RunGroup,
    RunGroupAttemptExecution,
    Task,
)
from ge_api.services.analyze_rebuild import request_rebuilds
from ge_api.services.analyze_stats import (
    Family,
    family_owners,
    lock_family_owners,
    mark_family_boards,
)
from ge_api.services.comparison_verdicts import ask_after_settlement
from ge_api.services.custom_benchmarks import refresh_listings
from ge_api.services.lock_order import lock_runs
from ge_api.services.run_group_settlement import parked_batch_trial, unsettled
from ge_core.ports.runner import RunStatus

#: A job that will write nothing more.
_FINISHED = (RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED)


def _job_finished() -> sa.ColumnElement[bool]:
    """A job with nothing more to write: `terminal_status` lands first, while results
    still ingest, and the score queue fires when `status` flips after them."""
    return JobSubmission.status.in_(_FINISHED)


async def _finished(
    session: AsyncSession, jobs: Collection[UUID]
) -> list[tuple[UUID, UUID | None]]:
    """Each of these *jobs* that finished or waits in a paused run, with its run."""
    rows = (
        await session.execute(
            sa.select(JobSubmission.job_id, RunGroupAttemptExecution.group_id)
            .outerjoin(
                RunGroupAttemptExecution,
                RunGroupAttemptExecution.job_id == JobSubmission.job_id,
            )
            .outerjoin(RunGroup, RunGroup.group_id == RunGroupAttemptExecution.group_id)
            .where(
                JobSubmission.job_id == sa.any_(uuid_array(jobs)),
                sa.or_(
                    _job_finished(),
                    # Review (a never-launched job reads as stopped too) stands: any
                    # job queued in a paused run waits on the pause, however it was
                    # queued, so it stops there as a finished one does; a retry queued
                    # into a run with nothing launched asks one more pass, by design.
                    sa.and_(
                        RunGroup.paused_at.is_not(None),
                        sa.or_(
                            JobSubmission.status == RunStatus.PENDING,
                            parked_batch_trial(),
                        ),
                    ),
                ),
            )
        )
    ).all()
    return [(row[0], row[1]) for row in rows]


async def _closed_runs(
    session: AsyncSession,
    jobs: Collection[UUID],
    *,
    take_turns: bool,
    planned: Collection[UUID] | None = None,
) -> set[UUID | None]:
    """The runs of these *jobs* that stopped running with nothing left going, and None
    for a finished job in no run; *planned* leaves a run found after it going."""
    finished = await _finished(session, jobs)
    found = {run for _, run in finished if run is not None}
    runs = sorted(found if planned is None else found & set(planned))
    # Two last jobs committing together must not each read the other as still running.
    if take_turns:
        await lock_runs(session, runs)
    # A paused run stays open only while a job it launched is unsettled (`_unsettled`).
    open_runs = {run for run in runs if await unsettled(session, [run], paused=False)}
    closed = {run for _, run in finished} - open_runs
    if planned is not None:
        allowed = set(planned)
        closed = {run for run in closed if run is None or run in allowed}
    return closed


async def runs_ended(
    session: AsyncSession,
    jobs: Collection[UUID],
    planned: Collection[UUID] | None = None,
) -> tuple[set[UUID], bool]:
    """The runs of these *jobs* with nothing going, and whether every job is in a run
    still going; *planned* is already locked, and a run outside it stays going."""
    # Review (this lock queues a run's job ends) does not hold: a job's own commit
    # projects it (`project_pending`), so two last jobs read each other as running and
    # both would mark `score`, leaving the run uncompared. The lock lasts the commit's
    # tail, where the same commits already queue on the board's mark row.
    closed = await _closed_runs(session, jobs, take_turns=True, planned=planned)
    return {run for run in closed if run is not None}, bool(jobs) and not closed


async def run_families(session: AsyncSession, runs: Collection[UUID]) -> set[Family]:
    """The task families of these *runs*: every board holding one compares its run
    groups again when the run ends."""
    if not runs:
        return set()
    families = await session.execute(
        sa.select(Task.org, Task.name)
        .join(
            RunGroupAttemptExecution,
            RunGroupAttemptExecution.task_id == Task.task_id,
        )
        .where(RunGroupAttemptExecution.group_id.in_(sorted(runs)))
        .distinct()
    )
    return set(families.tuples())


async def run_jobs(session: AsyncSession, runs: Collection[UUID]) -> set[UUID]:
    """Every job these *runs* executed, whose trials decide which boards their end may
    mark; the last job of a run often holds no trial."""
    if not runs:
        return set()
    return set(
        await session.scalars(
            sa.select(RunGroupAttemptExecution.job_id)
            .where(RunGroupAttemptExecution.group_id.in_(sorted(runs)))
            .distinct()
        )
    )


async def settled_runs(session: AsyncSession, jobs: Collection[UUID]) -> set[UUID]:
    """The runs of these *jobs* that finished or wait in a paused run."""
    finished = await _finished(session, jobs) if jobs else []
    return {run for _, run in finished if run is not None}


async def plan_settled(
    session: AsyncSession, jobs: Collection[UUID], paused: Collection[UUID] = ()
) -> set[UUID]:
    """Take the turns and owner locks that asking for these *jobs* and releasing these
    *paused* runs will need, in stage order, returning the runs those turns locked."""
    runs = await settled_runs(session, jobs)
    await lock_runs(session, runs)
    await lock_family_owners(session, await run_families(session, runs | set(paused)))
    return runs


async def ask_after_retry_decisions(
    session: AsyncSession, jobs: Collection[UUID]
) -> None:
    """Ask as a job's end does once these *jobs* have their retry decisions: one that
    leaves no replacement changes no status, so no later event would ask."""
    planned = await plan_settled(session, jobs)
    # A run that ends on a retry decision has no last job to mark its boards.
    closed, _ = await runs_ended(session, jobs, planned)
    if ended := await run_families(session, closed):
        marked = await mark_family_boards(
            session, ended, jobs=await run_jobs(session, closed)
        )
        request_rebuilds(session, marked, run_finished=True, cause="run_settlement")
    # A comparison waiting on this decision has no score event, so it asks as well.
    # Review finding shown invalid (guard the lookup): the reads above are unguarded in
    # this commit and fail it the same way, and the ask insert must fail it.
    await ask_after_settlement(session, jobs)


async def release_paused(session: AsyncSession, runs: Collection[UUID]) -> None:
    """Ask at once for the boards and setups these paused *runs* may count that a score
    mark holds, and ask each listing of their benchmarks to refresh after its gap."""
    await plan_settled(session, (), runs)
    families = await run_families(session, runs)
    jobs = await run_jobs(session, runs)
    if held := await mark_family_boards(session, families, jobs=jobs, held_only=True):
        request_rebuilds(session, held, run_finished=True, cause="pause_release")
    # A listing holds its parts in its refresh, with no mark to read, so a pause asks
    # it alone, as a rename does; `_ask_listings` asks it with a held board's pass.
    owners = await family_owners(session, families)
    benchmarks = [owner for kind, owner in owners if kind == "benchmark"]
    await refresh_listings(
        session, CustomBenchmark.benchmark_id.in_(benchmarks), cause="pause_release"
    )


async def ask_settled_now(session: AsyncSession) -> None:
    """Ask for the jobs `ask_at_commit` recorded, now: a path that locks a campaign
    calls it first."""
    jobs = session.info.pop(SETTLED_KEY, None)
    if jobs:
        # The commit's own flush comes after the listener: the cancel's stamps first.
        await session.flush()
        await ask_after_retry_decisions(session, jobs)


def ask_settled_on_commit(sync_session: Session) -> None:
    """`before_commit` listener: ask for what `ask_settled_now` finds recorded; a
    savepoint release is skipped."""
    session = async_session(sync_session)
    if session is not None and not sync_session.in_nested_transaction():
        await_only(ask_settled_now(session))

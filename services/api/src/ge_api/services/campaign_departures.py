"""Stop the runs of campaign tiles a member edit took off the benchmark."""

from __future__ import annotations

from collections.abc import Collection
from datetime import UTC, datetime
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.base import uuid_array
from ge_api.db.session import ask_at_commit
from ge_api.db.tables import (
    Campaign,
    JobSubmission,
    RunGroup,
    RunGroupAttemptExecution,
    RunGroupAttemptSlot,
)
from ge_api.services.run_group_settlement import awaiting_automatic_retry, started_jobs
from ge_core.ports.runner import RunStatus


async def cancel_unpaired_jobs(
    session: AsyncSession, benchmark_ids: Collection[UUID]
) -> None:
    """Stop each queued attempt of a tile no member pairs with any more, including one
    admitted but not started, and each failed one awaiting its automatic retry."""
    # Local: the live-cell module owns the pairing these tiles read, and it imports
    # this module's step only when a member write runs.
    from ge_api.services.campaign_cells import (
        PINNED_STATUSES,
        _current_jobs,
        _lists_a_task,
        _pairing,
    )

    listing = list(
        await session.scalars(
            sa.select(Campaign.campaign_id).where(
                Campaign.custom_benchmark_id == sa.any_(uuid_array(benchmark_ids)),
                Campaign.status.in_(PINNED_STATUSES),
                _lists_a_task(),
            )
        )
    )
    if not listing:
        return
    _, tiles, _, paired = _pairing(uuid_array(listing))
    unpaired = ~sa.exists().where(paired)
    # A task's earlier group may still hold a retry while another join holds the tile,
    # and a tile the campaign gave back names none, so every group that ran it is read.
    departing = sa.union(
        sa.select(tiles.c.group_id, tiles.c.task_id).where(
            unpaired, tiles.c.group_id.is_not(None)
        ),
        sa.select(RunGroupAttemptExecution.group_id, tiles.c.task_id)
        .join(RunGroup, RunGroup.group_id == RunGroupAttemptExecution.group_id)
        .where(
            unpaired,
            RunGroupAttemptExecution.task_id == tiles.c.task_id,
            RunGroup.campaign_id == tiles.c.campaign_id,
        ),
    ).subquery()
    pairs = sa.select(departing.c.group_id, departing.c.task_id)
    # The retry scheduler locks a group before moving its slots to a replacement, so
    # this waits out a retry being queued, and the fresh read below then sees it.
    await session.execute(
        sa.select(RunGroup.group_id)
        .where(RunGroup.group_id.in_(sa.select(departing.c.group_id)))
        .order_by(RunGroup.group_id)
        .with_for_update(read=True, key_share=True)
    )
    # A join binds its jobs under a key share on the benchmark row, which a member edit
    # holds FOR UPDATE, so no job binds to a dropped tile after this.
    # Review finding shown invalid (a Batch agent starting between this read and the
    # stamp): `request_group_cancel` has the same window between its check and its
    # stamp, and the provider has no compare-and-cancel; an unstarted job at the
    # decision is stopped, and a later start is the end's race on both paths.
    jobs = list(
        await session.scalars(
            _current_jobs(JobSubmission)
            .where(
                sa.tuple_(
                    RunGroupAttemptSlot.group_id, RunGroupAttemptSlot.task_id
                ).in_(pairs),
                sa.or_(
                    sa.and_(
                        JobSubmission.terminal_status.is_(None),
                        JobSubmission.status.in_(
                            (RunStatus.PENDING, RunStatus.RUNNING)
                        ),
                    ),
                    awaiting_automatic_retry(),
                ),
                JobSubmission.cancel_requested_at.is_(None),
            )
            .order_by(JobSubmission.job_id)
            .with_for_update(key_share=True, of=JobSubmission)
        )
    )
    # A worker marks a job RUNNING when it admits it, before Batch starts its agent.
    started = await started_jobs(session, jobs)
    now = datetime.now(UTC)
    settled = []
    for job in jobs:
        if job.job_id in started:
            continue
        job.cancel_requested_at = now
        if job.status is RunStatus.FAILED:
            settled.append(job.job_id)
    # A run whose last open job awaited its retry ends with no status change, so the
    # projection before the marks asks for it, as `request_group_cancel` does.
    ask_at_commit(session, settled)

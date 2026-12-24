"""Books a refinement job's machine time and ends its access, from what Google Batch
says of the job; its messages and the worker's one reconcile both call it (ADR-0092)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.tables import (
    ComputeUsageAttempt,
    ComputeUsageStart,
    RefinementJob,
)
from ge_api.services.refinement_jobs import finish_job, job_for, record_machine
from ge_cli_core.scrubber import scrub
from ge_core.gcp_batch.client import (
    CANCELLED,
    FAILED,
    SUCCEEDED,
    TERMINAL_STATES,
    BatchJobMissing,
    BatchJobView,
    billed_start,
    event_times,
)
from ge_core.metering.payer import AttemptOutcome
from ge_worker.metering import record_close, record_start
from ge_worker.settings import WorkerSettings

logger = logging.getLogger(__name__)

#: How Batch ends the last event of a job whose VM was preempted, went silent, rebooted
#: or was recreated (docs.cloud.google.com/batch/docs/troubleshooting, 2026-12-22).
VM_LOST = tuple(f"exit code {code}" for code in (50001, 50002, 50003, 50006))

#: How a job whose machine ran is booked; `payer_for` says who pays for each.
_OUTCOMES = {
    SUCCEEDED: AttemptOutcome.COMPLETED,
    FAILED: AttemptOutcome.FAILED,
    CANCELLED: AttemptOutcome.CANCELLED,
}

GetJob = Callable[[str], Awaitable[BatchJobView]]
MachineStarted = Callable[[str], Awaitable[datetime | None]]


class RefinementEnds:
    """Reads refinement jobs from Batch and books what it says, one commit a job."""

    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        get_job: GetJob,
        machine_started: MachineStarted,
        project: str,
        pass_seconds: int,
    ) -> None:
        """*pass_seconds* is the time between two reconciles: a job admitted since the
        last one may not be created yet, so Batch not knowing it says nothing."""
        self._sessions, self._get_job = sessions, get_job
        self._machine_started = machine_started
        self._project, self._pass = project, timedelta(seconds=pass_seconds)

    async def settle_named(self, batch_jobs: set[str]) -> None:
        """Book the jobs that messages named; one the app never admitted is logged."""
        known = await self._settle(RefinementJob.batch_job.in_(batch_jobs))
        for name in sorted(batch_jobs - known):
            logger.info("batch job %s is no refinement job the app admitted", name)

    async def settle_open(self) -> None:
        """Book every job whose usage line is open or was never written; one that ended
        may still be among them. The index holds these alone, however many jobs ran."""
        await self._settle(RefinementJob.booked_at.is_(None))

    async def _settle(self, which: sa.ColumnElement[bool]) -> set[str]:
        """Read the jobs *which* selects with no connection held, then book each alone;
        one that fails leaves the others booked, and is raised after them."""
        async with self._sessions() as session:
            jobs = (
                await session.execute(
                    sa.select(
                        RefinementJob.job_id,
                        RefinementJob.batch_job,
                        RefinementJob.region,
                    ).where(which)
                )
            ).all()
        # Review note (PR 4500): read at once, with no cap. There is one read for each
        # admitted job whose line is open, and an outage of Batch starts no new ones.
        # One after another, a pass in an outage would wait for each timeout in turn.
        views = await asyncio.gather(
            *(self._read(region, batch_job) for _, batch_job, region in jobs),
            return_exceptions=True,
        )
        failed: BaseException | None = None
        for (job_id, batch_job, _), view in zip(jobs, views, strict=True):
            try:
                if isinstance(view, BaseException):
                    raise view
                async with self._sessions() as session:
                    await self._book(session, job_id, *view)
                    await session.commit()
            except Exception as exc:  # noqa: BLE001 -- raised once the others are booked
                logger.warning(
                    "refinement job %s not booked: %s", batch_job, scrub(str(exc))
                )
                failed = exc
        if failed is not None:
            raise failed
        return {batch_job for _, batch_job, _ in jobs}

    async def _read(
        self, region: str, batch_job: str
    ) -> tuple[BatchJobView | None, datetime | None]:
        """The job as Batch has it now, or None when Batch does not know it, and when it
        ran: from its machine's start once it ended, as the check repeats until then."""
        try:
            view = await self._get_job(
                f"projects/{self._project}/locations/{region}/jobs/{batch_job}"
            )
        except BatchJobMissing:
            return None, None
        ran_at, _ = event_times(view)
        if ran_at is None or view.state not in TERMINAL_STATES:
            return view, ran_at
        # Review finding shown invalid: raising when the start is unreadable would keep
        # the job's access and its line open, to gain about a minute of machine time.
        return view, await billed_start(view, self._machine_started) or ran_at

    async def _book(
        self,
        session: AsyncSession,
        job_id: UUID,
        view: BatchJobView | None,
        running_at: datetime | None,
    ) -> None:
        """Write the job's usage line and start, or its close, its charge and the end of
        its access. A job that has not run yet has no line: its machine may change."""
        known = await job_for(session, job_id, None)
        key = known.job.batch_job
        now = datetime.now(UTC)
        if view is None:
            if known.job.admitted_at > now - self._pass:
                return
            running_at, ended_at = await _recorded_start(session, key), now
            outcome = AttemptOutcome.PREEMPTED
        else:
            # Batch may leave out a state's message, so its own history is what counts.
            _, ended = event_times(view)
            if view.state not in TERMINAL_STATES:
                if running_at is not None and view.machine is not None:
                    await record_machine(session, known, view.machine)
                    await record_start(session, key, running_at)
                return
            # The start may be gone from a history that had it while the job ran.
            running_at = running_at or await _recorded_start(session, key)
            ended_at = ended or view.update_time or now
            outcome = (
                AttemptOutcome.PREEMPTED
                if any(lost in (view.last_description() or "") for lost in VM_LOST)
                else _OUTCOMES[view.state]
            )
        await record_machine(session, known, view.machine if view else None)
        closed = await record_close(
            session,
            key,
            running_at=running_at,
            ended_at=ended_at,
            outcome=AttemptOutcome.NEVER_STARTED if running_at is None else outcome,
        )
        if closed:  # also when an older worker closed the line and set no time
            await session.execute(
                sa.update(RefinementJob)
                .where(
                    RefinementJob.job_id == job_id, RefinementJob.booked_at.is_(None)
                )
                .values(booked_at=sa.func.now())
                .execution_options(synchronize_session=False)
            )
        await finish_job(session, job_id, None)


async def _recorded_start(session: AsyncSession, attempt_key: str) -> datetime | None:
    """When the attempt's machine started, by the start written while it ran."""
    return await session.scalar(
        sa.select(ComputeUsageStart.running_at)
        .join(
            ComputeUsageAttempt,
            ComputeUsageAttempt.attempt_id == ComputeUsageStart.attempt_id,
        )
        .where(ComputeUsageAttempt.attempt_key == attempt_key)
    )


async def build_refinement_ends(
    worker: WorkerSettings,
    core_settings: Any,
    sessions: async_sessionmaker[AsyncSession],
) -> RefinementEnds | None:
    """The one that reads Batch as its worker account; None for a worker that neither
    closes usage nor reads the jobs' messages."""
    batch = core_settings.gcpbatch
    wanted = worker.usage_close_enabled or worker.refinement_events_subscription
    if not (wanted and batch.project and batch.region):
        return None
    from ge_core.adapters.factory import gcp_worker_credentials
    from ge_core.gcp_batch.client import GoogleBatchClient

    client = GoogleBatchClient(
        project=batch.project,
        region=batch.region,
        credentials=await gcp_worker_credentials(core_settings),
    )
    return RefinementEnds(
        sessions,
        client.get_job,
        client.machine_started,
        batch.project,
        worker.reconcile_interval_seconds,
    )


__all__ = ["RefinementEnds", "build_refinement_ends"]

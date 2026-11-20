"""Local supervisor exit callbacks, startup adoption, and failure-only retry."""

from __future__ import annotations

import asyncio
import functools
import logging
from collections.abc import Awaitable, Callable, Collection
from typing import TYPE_CHECKING, Protocol
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.background import retry_beside, run_beside
from ge_api.db.tables import JobSubmission
from ge_core.ports.runner import RunStatus

if TYPE_CHECKING:
    from ge_core.adapters.local_runner import LocalHarborRunner

logger = logging.getLogger("ge_worker")

#: Start-pass log label and single-retry key for exited local supervisors.
EXITED_SUPERVISORS_PASS = "exited supervisors start pass"


class LocalSupervisorService(Protocol):
    """Row and runner boundary used by the local supervisor recovery coordinator."""

    _sessionmaker: async_sessionmaker[AsyncSession]

    @property
    def deployment(self) -> str:
        """Deployment name owning this worker's `JobSubmission` rows."""
        ...

    def _local_runners(self) -> dict[str, LocalHarborRunner]:
        """Return the `LocalHarborRunner` instances served by this worker."""
        ...

    async def mark_looks(self, job_ids: list[UUID]) -> bool:
        """Set `look_at` on active *job_ids*; True when the commit succeeded."""
        ...

    def watch_supervisors(
        self,
        loop: asyncio.AbstractEventLoop,
        wake: Callable[[list[UUID]], Awaitable[int]],
    ) -> None:
        """Wire each local runner's supervisor exit callback to *wake*."""
        ...

    async def adopt_supervisors_at_start(self) -> list[UUID]:
        """Adopt running local rows and mark unscheduled exited rows due."""
        ...


class PartialSupervisorAdoptionError(RuntimeError):
    """Raised after committing exited `due` rows when another row's adoption failed."""

    def __init__(self, due: list[UUID], failed: int, cause: Exception) -> None:
        """Record committed `due` job ids alongside the first row adoption failure."""
        super().__init__(f"{failed} local supervisor adoption(s) failed: {cause}")
        self.due = due


def watch_local_supervisors(
    service: LocalSupervisorService,
    loop: asyncio.AbstractEventLoop,
    wake: Callable[[list[UUID]], Awaitable[int]],
) -> None:
    """Wire each local runner's supervisor exit callback to *wake*."""
    for runner in service._local_runners().values():
        runner.on_supervisor_exit = functools.partial(
            _supervisor_exited, service, loop, wake
        )


def _supervisor_exited(
    service: LocalSupervisorService,
    loop: asyncio.AbstractEventLoop,
    wake: Callable[[list[UUID]], Awaitable[int]],
    job_id: UUID,
) -> None:
    """From a waiter thread: hand *job_id*'s exit to the worker's event loop."""
    asyncio.run_coroutine_threadsafe(_wake_exited(service, wake, job_id), loop)


async def _wake_exited(
    service: LocalSupervisorService,
    wake: Callable[[list[UUID]], Awaitable[int]],
    job_id: UUID,
) -> None:
    """Set `look_at` and signal now, retrying on failure backoff if marking fails."""
    if not await service.mark_looks([job_id]):
        retry_beside(
            functools.partial(_retry_wake_exited, service, wake, job_id),
            f"supervisor exit {job_id}",
            ("supervisor_exit", job_id),
        )
        return
    await _signal_exited(wake, job_id)


async def _retry_wake_exited(
    service: LocalSupervisorService,
    wake: Callable[[list[UUID]], Awaitable[int]],
    job_id: UUID,
) -> None:
    """Retry setting a supervisor exit's look, raising until the mark commits."""
    if not await service.mark_looks([job_id]):
        raise RuntimeError(f"marking {job_id} due failed")
    await _signal_exited(wake, job_id)


async def _signal_exited(
    wake: Callable[[list[UUID]], Awaitable[int]], job_id: UUID
) -> None:
    """Signal an exited job's workflow once its look is committed."""
    try:
        await wake([job_id])
    except Exception:  # noqa: BLE001 -- the look stands and the next pass delivers it
        logger.exception("waking %s after its supervisor exited failed", job_id)


async def adopt_and_mark_exited_supervisors(
    service: LocalSupervisorService,
) -> list[UUID]:
    """Adopt every running local row's live supervisor or runtime off-session, and set
    `look_at` on exited rows that have neither `look_at` nor `due_at`."""
    local = service._local_runners()
    if not local:
        return []
    due: list[UUID] = []
    failed = 0
    first_error: Exception | None = None
    async with service._sessionmaker() as session:
        rows = (
            await session.execute(
                sa.select(
                    JobSubmission.job_id,
                    JobSubmission.environment,
                    JobSubmission.look_at,
                    JobSubmission.due_at,
                ).where(
                    JobSubmission.deployment == service.deployment,
                    JobSubmission.environment.in_(list(local)),
                    JobSubmission.status == RunStatus.RUNNING,
                    JobSubmission.workflow_run_id.is_not(None),
                )
            )
        ).all()
    for job_id, env, look_at, due_at in rows:
        try:
            exited = await asyncio.to_thread(local[env].adopt_or_exited, job_id)
        except Exception as exc:  # noqa: BLE001 -- mark healthy siblings first
            logger.exception("adopting local supervisor for %s failed", job_id)
            failed += 1
            first_error = first_error or exc
            continue
        if exited and look_at is None and due_at is None:
            due.append(job_id)
    if due:
        async with service._sessionmaker() as session:
            due = list(
                await session.scalars(
                    sa.update(JobSubmission)
                    .where(
                        JobSubmission.job_id.in_(due),
                        JobSubmission.status == RunStatus.RUNNING,
                        JobSubmission.look_at.is_(None),
                        JobSubmission.due_at.is_(None),
                    )
                    .values(look_at=sa.func.now())
                    .returning(JobSubmission.job_id)
                )
            )
            await session.commit()
    if first_error is not None:
        raise PartialSupervisorAdoptionError(due, failed, first_error) from first_error
    return due


async def _wake_exited_once(
    service: LocalSupervisorService, wake: Callable[[list[UUID]], Awaitable[int]]
) -> None:
    """Adopt live local supervisors and mark and signal those already ended."""
    if any(
        runner.on_supervisor_exit is None
        for runner in service._local_runners().values()
    ):
        service.watch_supervisors(asyncio.get_running_loop(), wake)
    partial_error: PartialSupervisorAdoptionError | None = None
    try:
        exited = await service.adopt_supervisors_at_start()
    except PartialSupervisorAdoptionError as exc:
        exited = exc.due
        partial_error = exc
    if exited:
        try:
            await wake(exited)
        except Exception:  # noqa: BLE001 -- the looks stand for the dispatcher's pass
            logger.exception("waking %s at worker start failed", exited)
    if partial_error is not None:
        raise partial_error


def wake_exited_beside(
    service: LocalSupervisorService, wake: Callable[[list[UUID]], Awaitable[int]]
) -> None:
    """Run one start pass for exited local supervisors, retrying on a failed read."""
    once = functools.partial(_wake_exited_once, service, wake)

    async def start() -> None:
        """Run the start pass once, arming failure-only backoff if it raises."""
        try:
            await once()
        except Exception:
            retry_beside(once, EXITED_SUPERVISORS_PASS, EXITED_SUPERVISORS_PASS)
            raise

    run_beside(start, EXITED_SUPERVISORS_PASS)


def start_local_supervisors(
    service: LocalSupervisorService,
    queues: Collection[str],
    wake: Callable[[list[UUID]], Awaitable[int]],
) -> None:
    """Wire local supervisor exit wakes and, on a host worker, run the start pass."""
    service.watch_supervisors(asyncio.get_running_loop(), wake)
    if "host" in queues:
        wake_exited_beside(service, wake)

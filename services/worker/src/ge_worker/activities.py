"""Temporal activities over `JobService` steps: open, lock, check, call, commit."""

from __future__ import annotations

import asyncio
import functools
import logging
from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime
from typing import Any, cast
from uuid import UUID

import sqlalchemy as sa
from temporalio import activity
from temporalio.client import Client, WorkflowExecutionStatus
from temporalio.common import WorkflowIDConflictPolicy
from temporalio.exceptions import ApplicationError
from temporalio.service import RPCError, RPCStatusCode

from ge_api.db.tables import JobSubmission, PreparationBuild
from ge_core.config import TemporalSettings
from ge_core.lanes import task_queue_for
from ge_core.ports.runner import RunStatus
from ge_core.scrubber import scrub
from ge_worker.activity_heartbeat import heartbeating
from ge_worker.schema_gate import WorkerFailFast
from ge_worker.service import JobService
from ge_worker.store import StaleRun
from ge_worker.workflows.payloads import (
    AwaiterInput,
    AwaiterOutcome,
    JobInput,
    JobLook,
    JobState,
    JobStep,
)
from ge_worker.workflows.preparation_awaiter import awaiter_workflow_id

logger = logging.getLogger(__name__)

#: Rows started, signalled or checked per dispatcher or reconcile pass.
_PASS_LIMIT = 500
#: Temporal RPCs one pass keeps in flight at once.
FAN_OUT = 20
_ACTIVE = (RunStatus.PENDING, RunStatus.RUNNING)


async def _fan_out[T](items: Sequence[T], act: Callable[[T], Awaitable[bool]]) -> int:
    """Run `act` over `items`, at most `FAN_OUT` at once; how many returned True."""
    gate = asyncio.Semaphore(FAN_OUT)

    async def bounded(item: T) -> bool:
        async with gate:
            return await act(item)

    return sum(await asyncio.gather(*(bounded(item) for item in items)))


#: Set when an activity hits a fault only a restart clears (stale schema
#: state); `main` then stops serving and exits with the first cause.
fail_fast = asyncio.Event()
fail_fast_causes: list[WorkerFailFast] = []


def job_workflow_id(job_id: UUID | str) -> str:
    return f"job-{job_id}"


def boundary[**P, T](fn: Callable[P, Awaitable[T]]) -> Callable[P, Awaitable[T]]:
    """Only a scrubbed message and type reach history: no cause, no raw text."""

    @functools.wraps(fn)
    async def wrapper(*args: P.args, **kwargs: P.kwargs) -> T:
        try:
            async with heartbeating():
                return await fn(*args, **kwargs)
        except (ApplicationError, asyncio.CancelledError):
            raise
        except Exception as exc:
            kind = type(exc).__name__
            if isinstance(exc, WorkerFailFast):
                fail_fast_causes.append(exc)
                fail_fast.set()
            # Shape-scrubbed on purpose: the same failure's `last_error` (store.nack)
            # keeps the raw text, so operator-only history is the stricter record; a
            # registered-secret scrub needs the job's material, which this lacks.
            message = scrub(f"{kind}: {exc}")
            logger.warning("activity %s failed: %s", fn.__name__, message)
            raise ApplicationError(
                message,
                type="stale_run" if isinstance(exc, StaleRun) else kind,
                non_retryable=isinstance(exc, StaleRun),
            ) from None

    return wrapper


#: Housekeeping sweeps that signal workflows, so they run on the activities.
_ACTIVITY_SWEEPS = frozenset({"reconcile_orphans", "sweep_batch_status"})


def _cleared(
    column: sa.orm.InstrumentedAttribute[datetime | None],
    seen: datetime | None,
    seen_at: datetime,
) -> sa.ColumnElement[Any] | sa.orm.InstrumentedAttribute[datetime | None]:
    """NULL when the wake delivered *seen* (it was due and is unchanged), else as is."""
    if seen is None or seen > seen_at:
        return column
    return sa.case((column.is_not_distinct_from(seen), sa.null()), else_=column)


class JobActivities:
    def __init__(
        self,
        service: JobService,
        client: Client,
        temporal: TemporalSettings,
        *,
        host_queue: str | None,
    ) -> None:
        self._service = service
        self._client = client
        self._temporal = temporal
        #: This host's `ge_core.lanes.host_task_queue`; None with no host scope.
        self._host_queue = host_queue

    # -- one job's steps --------------------------------------------------------

    @activity.defn(name="job_bind")
    @boundary
    async def bind(self, step: JobStep) -> bool:
        return await self._service.bind(UUID(step.job_id), step.run_id)

    @activity.defn(name="job_state")
    @boundary
    async def state(self, step: JobStep) -> JobState:
        return await self._service.job_state(UUID(step.job_id), step.run_id)

    @activity.defn(name="job_mark_waiting")
    @boundary
    async def mark_waiting(self, step: JobStep) -> None:
        await self._service.mark_waiting(UUID(step.job_id), step.run_id)

    @activity.defn(name="job_prepare")
    @boundary
    async def prepare(self, step: JobStep) -> None:
        job_id = UUID(step.job_id)
        while (delay := await self._service.prepare(job_id, step.run_id)) is not None:
            await asyncio.sleep(delay)

    @activity.defn(name="job_prepare_once")
    @boundary
    async def prepare_once(self, step: JobStep) -> float | None:
        """Release the activity slot after one durable preparation look."""
        return await self._service.prepare(UUID(step.job_id), step.run_id)

    @activity.defn(name="job_prepare_wait")
    @boundary
    async def prepare_wait(self, step: JobStep) -> bool:
        """One preparation look that arms the row's next due time; True while it
        still waits."""
        return await self._service.prepare_wait(UUID(step.job_id), step.run_id)

    @activity.defn(name="job_launch")
    @boundary
    async def launch(self, step: JobStep) -> None:
        await self._service.launch(UUID(step.job_id), step.run_id)

    @activity.defn(name="job_recover_launch")
    @boundary
    async def recover_launch(self, step: JobStep) -> None:
        await self._service.recover_launch(UUID(step.job_id), step.run_id)

    @activity.defn(name="job_poll")
    @boundary
    async def poll(self, step: JobStep) -> None:
        interval = self._service.poll_interval_seconds
        while await self._service.poll_once(UUID(step.job_id), step.run_id):
            await asyncio.sleep(interval)

    @activity.defn(name="job_poll_once")
    @boundary
    async def poll_once(self, step: JobStep) -> bool:
        """One status look at a launched runtime; True while it is still running,
        with the row's next due time armed and any row it released woken."""
        woken: list[UUID] = []
        running = await self._service.poll_once(
            UUID(step.job_id), step.run_id, arm=True, woken=woken
        )
        await self._wake(woken)
        return running

    @activity.defn(name="job_look_later")
    @boundary
    async def look_later(self, look: JobLook) -> None:
        """Arm the row's next look before a timerless wait."""
        await self._service.look_later(look)

    @activity.defn(name="job_terminalize")
    @boundary
    async def terminalize(self, step: JobStep) -> None:
        await self._service.terminalize(UUID(step.job_id), step.run_id)

    @activity.defn(name="job_cancel")
    @boundary
    async def cancel(self, step: JobStep) -> None:
        await self._service.cancel(UUID(step.job_id), step.run_id)

    @activity.defn(name="job_finish")
    @boundary
    async def finish(self, step: JobStep) -> None:
        await self._service.finish(UUID(step.job_id), step.run_id)

    # -- the dispatcher's pass --------------------------------------------------

    @activity.defn(name="dispatch_start_workflows")
    @boundary
    async def start_workflows(self) -> int:
        """Start a workflow for each of this deployment's rows that has none (a repeat
        is a no-op); a lane the allowlist leaves out stays unowned."""
        query = sa.select(JobSubmission.job_id, JobSubmission.environment).where(
            JobSubmission.deployment == self._service.deployment,
            JobSubmission.orchestration == "temporal",
            JobSubmission.workflow_run_id.is_(None),
            JobSubmission.status.in_(_ACTIVE),
        )
        if (allowed := self._service.allowed_lanes) is not None:
            query = query.where(JobSubmission.environment.in_(allowed))
        async with self._service.sessionmaker() as session:
            rows = (
                await session.execute(
                    query.order_by(JobSubmission.submitted_at).limit(_PASS_LIMIT)
                )
            ).all()

        async def start(row: sa.Row[tuple[UUID, str]]) -> bool:
            job_id, environment = row
            try:
                await self._client.start_workflow(
                    "JobWorkflow",
                    JobInput(
                        job_id=str(job_id),
                        heartbeat_seconds=self._service.heartbeat_seconds,
                    ),
                    id=job_workflow_id(job_id),
                    task_queue=task_queue_for(
                        environment, self._temporal, self._host_queue
                    ),
                    id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
                )
            except (RPCError, KeyError) as exc:
                # The row stays unowned, so the next pass tries again.
                logger.warning("start job-%s failed: %s", job_id, scrub(str(exc)))
                return False
            return True

        return await _fan_out(rows, start)

    @activity.defn(name="dispatch_start_awaiters")
    @boundary
    async def start_awaiters(self) -> int:
        """Start the awaiter of each build this deployment's rows wait on that has
        none, so a worker restart never strands a build's waiters, and wake the one
        held row of each image identity to try its registry or Temporal again."""
        async with self._service.sessionmaker() as session:
            builds = (
                await session.execute(
                    sa.select(
                        PreparationBuild.workflow_id,
                        PreparationBuild.kind,
                        PreparationBuild.run_id,
                    ).where(
                        PreparationBuild.deployment == self._service.deployment,
                        PreparationBuild.state == "building",
                    )
                )
            ).all()

        async def start(row: sa.Row[tuple[str, str, str | None]]) -> bool:
            workflow_id, kind, run_id = row
            try:
                await self._client.start_workflow(
                    "PreparationAwaiterWorkflow",
                    AwaiterInput(
                        workflow_id=workflow_id,
                        kind=kind,
                        run_id=run_id,
                        heartbeat_seconds=self._service.heartbeat_seconds,
                    ),
                    id=awaiter_workflow_id(workflow_id),
                    task_queue=self._temporal.control_task_queue,
                    id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
                )
            except RPCError as exc:
                logger.warning(
                    "start awaiter %s failed: %s", workflow_id, scrub(str(exc))
                )
                return False
            return True

        started = await _fan_out(builds, start)
        await self._wake(await self._service.held_preparation_heads())
        return started

    @activity.defn(name="preparation_await")
    @boundary
    async def preparation_await(self, request: AwaiterInput) -> AwaiterOutcome:
        """Block until the build run ends; Temporal unreachable raises, and retries."""
        verdict, detail = await self._service.await_preparation(
            request.workflow_id, request.kind, request.run_id
        )
        return AwaiterOutcome(verdict=verdict, detail=detail)

    @activity.defn(name="preparation_settle")
    @boundary
    async def preparation_settle(self, request: AwaiterInput) -> int:
        """Write the build's verdict, release or fail its waiters, and wake them."""
        assert request.outcome is not None
        woken = await self._service.settle_preparation(
            request.workflow_id, request.outcome.verdict, request.outcome.detail
        )
        return await self._wake(woken)

    @activity.defn(name="preparation_restart")
    @boundary
    async def preparation_restart(self, request: AwaiterInput) -> str | None:
        """Start the next attempt of a build that failed because of us."""
        assert request.outcome is not None
        return await self._service.restart_preparation(
            request.workflow_id, request.outcome.detail or "attempt failed"
        )

    @activity.defn(name="dispatch_deliver_cancellations")
    @boundary
    async def deliver_cancellations(self) -> int:
        """Wake each owned row whose cancellation has not started yet."""
        async with self._service.sessionmaker() as session:
            job_ids = list(
                await session.scalars(
                    sa.select(JobSubmission.job_id)
                    .where(
                        JobSubmission.deployment == self._service.deployment,
                        JobSubmission.workflow_run_id.is_not(None),
                        JobSubmission.cancel_requested_at.is_not(None),
                        JobSubmission.cancellation_started_at.is_(None),
                        JobSubmission.status.in_(_ACTIVE),
                    )
                    .limit(_PASS_LIMIT)
                )
            )
        return await self._wake(job_ids)

    @activity.defn(name="dispatch_admit")
    @boundary
    async def admit(self) -> int:
        return await self._wake(await self._service.admit())

    @activity.defn(name="dispatch_wake_due")
    @boundary
    async def wake_due(self) -> float | None:
        """Wake every owned row whose look or due time has come; seconds until the next
        future one, so a row whose wake keeps failing never shortens the sleep."""
        due = sa.or_(
            JobSubmission.look_at <= sa.func.now(),
            JobSubmission.due_at <= sa.func.now(),
        )
        async with self._service.sessionmaker() as session:
            rows = (
                await session.execute(
                    self._looks()
                    .where(due)
                    .order_by(JobSubmission.job_id)
                    .limit(_PASS_LIMIT)
                )
            ).all()
        await self._wake_rows(rows)
        async with self._service.sessionmaker() as session:
            future = sa.union_all(
                sa.select(JobSubmission.look_at.label("at")).where(
                    *self._owned(), JobSubmission.look_at > sa.func.now()
                ),
                sa.select(JobSubmission.due_at.label("at")).where(
                    *self._owned(), JobSubmission.due_at > sa.func.now()
                ),
            ).subquery()
            wait = await session.scalar(
                sa.select(
                    sa.func.extract("epoch", sa.func.min(future.c.at) - sa.func.now())
                )
            )
        return None if wait is None else float(wait)

    def _owned(self) -> tuple[sa.ColumnElement[bool], ...]:
        """This deployment's active rows that a workflow owns."""
        return (
            JobSubmission.deployment == self._service.deployment,
            JobSubmission.workflow_run_id.is_not(None),
            JobSubmission.status.in_(_ACTIVE),
        )

    def _looks(self) -> sa.Select[tuple[UUID, Any, Any, Any]]:
        """Each owned row's look and due time, beside the database clock."""
        return sa.select(
            JobSubmission.job_id,
            JobSubmission.look_at,
            JobSubmission.due_at,
            sa.func.now(),
        ).where(*self._owned())

    async def _wake(self, job_ids: list[UUID]) -> int:
        """Wake rows this pass just changed, clearing the look their change set."""
        if not job_ids:
            return 0
        async with self._service.sessionmaker() as session:
            rows = (
                await session.execute(
                    self._looks().where(JobSubmission.job_id.in_(job_ids))
                )
            ).all()
        return await self._wake_rows(rows)

    async def _wake_rows(
        self, rows: Sequence[sa.Row[tuple[UUID, Any, Any, Any]]]
    ) -> int:
        """Signal each row's workflow, then clear each delivered look or due time unless
        a newer one landed meanwhile; how many workflows were woken."""
        delivered, woken = await self._signal([(row[0], row) for row in rows])
        if delivered:
            async with self._service.sessionmaker() as session:
                for _, (job_id, look, due, seen_at) in delivered:
                    await session.execute(
                        sa.update(JobSubmission)
                        .where(JobSubmission.job_id == job_id)
                        .values(
                            look_at=_cleared(JobSubmission.look_at, look, seen_at),
                            due_at=_cleared(JobSubmission.due_at, due, seen_at),
                        )
                    )
                await session.commit()
        return woken

    async def _signal(
        self, rows: Sequence[tuple[UUID, Any]]
    ) -> tuple[list[tuple[UUID, Any]], int]:
        """`wake` each row's workflow: the rows delivered (woken, or no workflow to
        tell), and how many were woken."""
        delivered: list[tuple[UUID, Any]] = []

        async def wake(row: tuple[UUID, Any]) -> bool:
            job_id = row[0]
            try:
                await self._client.get_workflow_handle(job_workflow_id(job_id)).signal(
                    "wake"
                )
            except RPCError as exc:
                if exc.status is not RPCStatusCode.NOT_FOUND:
                    # The look stays set, so the next pass wakes the row again.
                    logger.warning("wake job-%s failed: %s", job_id, scrub(exc.message))
                    return False
                # No workflow to tell: the orphan reconciler starts one to read the row.
                delivered.append(row)
                return False
            delivered.append(row)
            return True

        return delivered, await _fan_out(rows, wake)

    # -- scheduled housekeeping -------------------------------------------------

    async def reconcile_orphans(self) -> int:
        """Release this deployment's rows whose workflow is gone, a page at a time;
        another deployment's workflows live on a server this one cannot see."""
        released = 0
        after: UUID | None = None
        while True:
            async with self._service.sessionmaker() as session:
                owned = (
                    await session.execute(
                        sa.select(JobSubmission.job_id, JobSubmission.workflow_run_id)
                        .where(
                            JobSubmission.deployment == self._service.deployment,
                            JobSubmission.orchestration == "temporal",
                            JobSubmission.workflow_run_id.is_not(None),
                            JobSubmission.status.in_(_ACTIVE),
                            *(() if after is None else (JobSubmission.job_id > after,)),
                        )
                        .order_by(JobSubmission.job_id)
                        .limit(_PASS_LIMIT)
                    )
                ).all()
            if not owned:
                return released
            released += await _fan_out(owned, self._release_orphan)
            after = owned[-1][0]

    async def _release_orphan(self, row: sa.Row[tuple[UUID, str | None]]) -> bool:
        job_id, run_id = row
        if await self._workflow_running(job_id):
            return False
        async with self._service.sessionmaker() as session:
            result = cast(
                sa.CursorResult[Any],
                await session.execute(
                    sa.update(JobSubmission)
                    .where(
                        JobSubmission.job_id == job_id,
                        JobSubmission.workflow_run_id == run_id,
                    )
                    .values(workflow_run_id=None)
                ),
            )
            await session.commit()
        if not result.rowcount:
            return False
        logger.warning("job %s had no running workflow; released", job_id)
        return True

    async def sweep_batch_status(self) -> int:
        """Wake running Batch rows whose job gained a status event no message brings
        (stall, quota, start), and the oldest capacity-held row of each run group."""
        due = await self._service.mark_batch_looks(settled=False)
        heads = await self._service.held_heads()
        return await self._wake(list(dict.fromkeys(due + heads)))

    @activity.defn(name="housekeeping")
    @boundary
    async def housekeeping(self, name: str) -> None:
        """One named sweep from `schedules.housekeeping`, run by its Schedule."""
        owner = self if name in _ACTIVITY_SWEEPS else self._service
        await getattr(owner, name)()

    async def _workflow_running(self, job_id: UUID) -> bool:
        try:
            description = await self._client.get_workflow_handle(
                job_workflow_id(job_id)
            ).describe()
        except RPCError as exc:
            if exc.status is RPCStatusCode.NOT_FOUND:
                return False
            raise
        return description.status is WorkflowExecutionStatus.RUNNING

    def all(self) -> list[Callable[..., Any]]:
        return [
            self.bind,
            self.state,
            self.mark_waiting,
            self.prepare,
            self.prepare_once,
            self.launch,
            self.recover_launch,
            self.poll,
            self.poll_once,
            self.look_later,
            self.prepare_wait,
            self.terminalize,
            self.cancel,
            self.finish,
            self.start_workflows,
            self.deliver_cancellations,
            self.admit,
            self.wake_due,
            self.start_awaiters,
            self.preparation_await,
            self.preparation_settle,
            self.preparation_restart,
            self.housekeeping,
        ]


#: Activities every job's queue serves are named `job_*`; the rest run on control.
JOB_ACTIVITY_PREFIX = "job_"

__all__ = [
    "JOB_ACTIVITY_PREFIX",
    "JobActivities",
    "boundary",
    "fail_fast",
    "fail_fast_causes",
    "heartbeating",
    "job_workflow_id",
]

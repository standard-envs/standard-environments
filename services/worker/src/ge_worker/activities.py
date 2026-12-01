"""Temporal activities over `JobService` steps: open, lock, check, call, commit."""

from __future__ import annotations

import asyncio
import functools
import logging
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, cast
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from temporalio import activity
from temporalio.client import Client, WorkflowExecutionStatus
from temporalio.common import WorkflowIDConflictPolicy
from temporalio.exceptions import ApplicationError
from temporalio.service import RPCError, RPCStatusCode

from ge_api.db.batch_handle_sql import batch_handle_parked, current_batch_handle
from ge_api.db.session import wake_dispatcher_on_commit
from ge_api.db.tables import Analysis, JobSubmission, PreparationBuild
from ge_api.db.tables.task_qa import TaskQaSession
from ge_api.services.gateway_cleanup import start_gateway_cleanup
from ge_api.services.pass_timing import pass_count, pass_lap, timed_row
from ge_api.services.run_group_retries import automatic_retry_due
from ge_core.config import RunnerEnvironment, TemporalSettings
from ge_core.gcp_batch.client import CANCELLATION_IN_PROGRESS, LIVE_STATES, RUNNING
from ge_core.gcp_batch.manifest import BatchPhase
from ge_core.lanes import task_queue_for
from ge_core.ports.runner import RunStatus
from ge_core.scrubber import scrub
from ge_core.task_qa import task_qa_workflow_id
from ge_worker.activity_heartbeat import heartbeating
from ge_worker.plugin_runs import plugin_run_workflow_id
from ge_worker.schedules import HELD_PREPARATION_RETRY
from ge_worker.schema_gate import WorkerFailFast
from ge_worker.service import JobService
from ge_worker.store import StaleRun, current_group_cancel_at, current_group_pause_at
from ge_worker.workflows.payloads import (
    AwaiterInput,
    AwaiterOutcome,
    DispatcherInput,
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
_ACTIVITY_SWEEPS = frozenset(
    {
        "reconcile_orphans",
        "reconcile_remote_lanes",
        "recover_local",
        "sweep_batch_status",
        "wake_dispatcher",
    }
)


async def start_dispatcher(
    client: Client,
    temporal: TemporalSettings,
    heartbeat_seconds: float,
    *,
    wake: bool = False,
) -> None:
    """Start the deployment's one dispatcher or join the running one; *wake* also
    signals it, so a missing dispatcher and a lost signal both end in a pass."""
    await client.start_workflow(
        "JobDispatcherWorkflow",
        DispatcherInput(heartbeat_seconds=heartbeat_seconds),
        id=temporal.dispatcher_workflow_id,
        task_queue=temporal.control_task_queue,
        id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
        start_signal="wake" if wake else None,
    )


def _cleared(
    column: sa.orm.InstrumentedAttribute[datetime | None],
    seen: datetime | None,
    seen_at: datetime,
) -> sa.ColumnElement[Any] | sa.orm.InstrumentedAttribute[datetime | None]:
    """NULL when the wake delivered *seen* (it was due and is unchanged), else as is."""
    if seen is None or seen > seen_at:
        return column
    return sa.case((column.is_not_distinct_from(seen), sa.null()), else_=column)


@dataclass(frozen=True)
class WakeTable:
    """A table whose rows each own a workflow that `look_at` wakes: what names the
    workflow, which rows are live, and whether the owner also writes a `due_at`."""

    model: Any
    keys: tuple[Any, ...]
    workflow_id: Callable[[Any], str]
    owned: Callable[[str], tuple[sa.ColumnElement[bool], ...]]
    due: bool = False

    def key(self, row: Sequence[Any]) -> Any:
        """The row's workflow key: its id, or a tuple when several columns name it."""
        return row[0] if len(self.keys) == 1 else tuple(row[: len(self.keys)])


#: Every table the dispatcher's wake pass serves; a new workflow kind is a row here.
JOBS = WakeTable(
    JobSubmission,
    (JobSubmission.job_id,),
    job_workflow_id,
    lambda deployment: (
        JobSubmission.deployment == deployment,
        JobSubmission.workflow_run_id.is_not(None),
        JobSubmission.status.in_(_ACTIVE),
    ),
    due=True,
)
PLUGIN_RUNS = WakeTable(
    Analysis,
    (Analysis.analysis_id,),
    plugin_run_workflow_id,
    lambda deployment: (
        # Any status: a cancel or revocation is a status change the workflow must see.
        Analysis.deployment == deployment,
        Analysis.agent.is_not(None),
    ),
)
TASK_QA = WakeTable(
    TaskQaSession,
    (TaskQaSession.session_id, TaskQaSession.generation),
    lambda key: task_qa_workflow_id(*key),
    lambda deployment: (TaskQaSession.deployment == deployment,),
)
WAKE_TABLES = (JOBS, PLUGIN_RUNS, TASK_QA)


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

    @activity.defn(name="job_poll_once")
    @boundary
    async def poll_once(self, step: JobStep) -> bool:
        """One status look; True while running, next due time armed, released rows
        woken. False hands a finished run to `job_terminalize`, on its own queue."""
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

    @activity.defn(name="job_release_gateway")
    @boundary
    async def release_gateway(self, step: JobStep) -> None:
        """Revoke the job's and its judge's keys; a refusal retries only this step."""
        await self._service.release_gateway(UUID(step.job_id), step.run_id)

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
            sa.or_(JobSubmission.status.in_(_ACTIVE), automatic_retry_due()),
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
        none, so a worker restart never strands a build's waiters."""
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
            """Start one build's awaiter; a repeat joins the one running."""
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
                    id=awaiter_workflow_id(self._service.deployment, workflow_id),
                    task_queue=self._temporal.control_task_queue,
                    id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
                )
            except RPCError as exc:
                logger.warning(
                    "start awaiter %s failed: %s", workflow_id, scrub(str(exc))
                )
                return False
            return True

        return await _fan_out(builds, start)

    @activity.defn(name="preparation_await")
    @boundary
    async def preparation_await(self, request: AwaiterInput) -> AwaiterOutcome:
        """Block until the build run ends; Temporal unreachable raises, and retries."""
        # Review note: `@boundary` runs every activity inside `heartbeating()`, so this
        # wait heartbeats for as long as the build lasts.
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
                        JobSubmission.terminal_status.is_(None),
                        JobSubmission.status.in_(_ACTIVE),
                    )
                    .limit(_PASS_LIMIT)
                )
            )
        return await self._wake(job_ids)

    @activity.defn(name="dispatch_admit")
    @boundary
    async def admit(self) -> int:
        """Admit jobs and deliver stored group controls on a full dispatch pass."""
        admitted = await self._wake(await self._service.admit())
        return admitted + await self._wake_group_controls()

    async def _wake_group_controls(self) -> int:
        """Signal stored group controls on a full dispatcher pass."""
        batch = JobSubmission.environment == RunnerEnvironment.GCPBATCH.value
        handle = sa.cast(sa.case((batch, JobSubmission.external_ref)), JSONB)
        agent = handle["agent"]
        paused_at = current_group_pause_at()
        parked = batch_handle_parked(handle)
        observed = sa.cast(
            handle["observed_group_pause_at"].astext, sa.DateTime(timezone=True)
        )
        pause_due = sa.and_(
            paused_at.is_not(None),
            observed.is_distinct_from(paused_at),
            ~parked,
            handle["phase"].astext == BatchPhase.AGENT.value,
            handle["pause_cancel_requested_at"].astext.is_(None),
            handle["budget_expired"].astext.is_distinct_from("true"),
            agent["running_at"].astext.is_(None),
            agent["reservation_state"].astext.is_distinct_from("consumed"),
            sa.or_(
                agent["job_name"].astext.is_(None),
                sa.and_(
                    agent["state"].astext.in_(
                        LIVE_STATES - {RUNNING, CANCELLATION_IN_PROGRESS}
                    ),
                    handle["advance_pending"]["region"].astext.is_(None),
                ),
            ),
        )
        cancel_handle = current_batch_handle()
        grader = cancel_handle["grader"]
        cancel_due = sa.and_(
            current_group_cancel_at().is_not(None),
            cancel_handle["phase"].astext == BatchPhase.GRADER.value,
            cancel_handle["grader_cancel_sent"].astext.is_distinct_from("true"),
            grader["state"].astext.is_distinct_from(RUNNING),
            grader["running_at"].astext.is_(None),
            grader["reservation_state"].astext.is_distinct_from("consumed"),
        )
        query = sa.select(JobSubmission.job_id).where(
            *JOBS.owned(self._service.deployment),
            batch,
            JobSubmission.status == RunStatus.RUNNING,
            JobSubmission.terminal_status.is_(None),
            JobSubmission.cancel_requested_at.is_(None),
            sa.or_(pause_due, sa.and_(paused_at.is_(None), parked), cancel_due),
        )
        after = None
        woken = 0
        while True:
            page = query if after is None else query.where(JobSubmission.job_id > after)
            async with self._service.sessionmaker() as session:
                job_ids = (
                    await session.scalars(
                        page.order_by(JobSubmission.job_id).limit(_PASS_LIMIT)
                    )
                ).all()
            _, delivered = await self._signal([(job_id, None) for job_id in job_ids])
            woken += delivered
            if len(job_ids) < _PASS_LIMIT:
                return woken
            after = job_ids[-1]

    @activity.defn(name="dispatch_held_image_handoffs")
    @boundary
    async def drain_held_image_handoffs(self) -> int:
        """Answer committed held-image handoffs before waking due jobs."""
        return await self._service.drain_held_image_handoffs()

    @activity.defn(name="dispatch_wake_due")
    @boundary
    async def wake_due(self) -> float | None:
        """Wake every owned row whose look or due time has come; seconds until the next
        future one, so a row whose wake keeps failing never shortens the sleep."""
        async with self._service.sessionmaker() as session:
            now = await session.scalar(sa.select(sa.func.clock_timestamp()))
        for table in WAKE_TABLES:
            due = sa.or_(
                table.model.look_at <= now,
                *((table.model.due_at <= now,) if table.due else ()),
            )
            after: Any = None
            while True:
                page = self._looks(table).where(due)
                if after is not None:
                    page = page.where(table.keys[0] > after)
                async with self._service.sessionmaker() as session:
                    rows = (
                        await session.execute(
                            page.order_by(table.keys[0]).limit(_PASS_LIMIT)
                        )
                    ).all()
                await self._wake_rows(rows, table, source="due_pass")
                if len(rows) < _PASS_LIMIT:
                    break
                after = rows[-1][0]
        futures = [
            sa.select(column.label("at")).where(
                *table.owned(self._service.deployment), column > now
            )
            for table in WAKE_TABLES
            for column in (
                table.model.look_at,
                *((table.model.due_at,) if table.due else ()),
            )
        ]
        async with self._service.sessionmaker() as session:
            future = sa.union_all(*futures).subquery()
            wait = await session.scalar(
                sa.select(
                    sa.func.extract(
                        "epoch", sa.func.min(future.c.at) - sa.func.clock_timestamp()
                    )
                )
            )
        return None if wait is None else max(float(wait), 0.0)

    def _looks(self, table: WakeTable = JOBS) -> sa.Select[Any]:
        """Each owned row's keys, look and due time, beside the database clock."""
        held = (
            (
                JobSubmission.workflow_run_id,
                JobSubmission.runner_image_workflow_id,
                JobSubmission.runner_image_held_at,
                JobSubmission.runner_image_retry_at,
                JobSubmission.wait_reason,
            )
            if table is JOBS
            else ()
        )
        return sa.select(
            *table.keys,
            *held,
            table.model.look_at,
            table.model.due_at if table.due else sa.null(),
            sa.func.now(),
        ).where(*table.owned(self._service.deployment))

    async def wake(
        self, ids: list[Any], table: WakeTable = JOBS, *, source: str = "event"
    ) -> int:
        """Wake rows another writer or this pass just changed, clearing the look
        their change set."""
        if not ids:
            return 0
        async with self._service.sessionmaker() as session:
            rows = (
                await session.execute(self._looks(table).where(table.keys[0].in_(ids)))
            ).all()
        return await self._wake_rows(rows, table, source=source)

    async def _wake(self, job_ids: list[UUID], *, source: str = "event") -> int:
        """Wake job rows this pass just changed."""
        return await self.wake(job_ids, source=source)

    async def wake_task_qa(self, session_ids: list[UUID]) -> int:
        """Wake Task QA sessions a start pass just marked."""
        return await self.wake(session_ids, TASK_QA)

    async def _wake_rows(
        self,
        rows: Sequence[sa.Row[Any]],
        table: WakeTable = JOBS,
        *,
        source: str = "event",
    ) -> int:
        """Signal each row's workflow, then clear each delivered look or due time unless
        a newer one landed meanwhile; how many workflows were woken."""
        held_woken = 0
        if table is JOBS:
            held = [
                row
                for row in rows
                if row.runner_image_held_at is not None
                or row.runner_image_retry_at is not None
            ]
            rows = [
                row
                for row in rows
                if row.runner_image_held_at is None
                and row.runner_image_retry_at is None
            ]
            held_woken = await _fan_out(
                held, functools.partial(self._wake_held_preparation, source=source)
            )
        delivered, woken = await self._signal(
            [(table.key(row), row) for row in rows], table.workflow_id
        )
        # Review note: one UPDATE per delivered row. No pass has been measured slow, and
        # a measurement comes before a performance change (CLAUDE.md Evidence rule 4);
        # a 10,000-row burst is that many round trips inside a 10 minute limit.
        if delivered:
            async with self._service.sessionmaker() as session:
                # A held row keeps its look: waiting on a job's transaction would stall
                # every dispatcher pass. `key_share` is the UPDATE's own lock strength.
                free = set(
                    await session.scalars(
                        sa.select(table.keys[0])
                        .where(table.keys[0].in_([row[0] for _, row in delivered]))
                        .with_for_update(key_share=True, skip_locked=True)
                    )
                )
                for _, row in delivered:
                    if row[0] not in free:
                        continue
                    look, due, seen_at = row[-3:]
                    cleared = {"look_at": _cleared(table.model.look_at, look, seen_at)}
                    if table.due:
                        cleared["due_at"] = _cleared(table.model.due_at, due, seen_at)
                    await session.execute(
                        sa.update(table.model)
                        .where(table.keys[0] == row[0])
                        .values(**cleared)
                    )
                await session.commit()
        pass_count("woken", held_woken)
        return woken + held_woken

    async def _wake_held_preparation(
        self, row: sa.Row[Any], *, source: str = "event"
    ) -> bool:
        """Deliver one held wake and fence its acknowledgment or failure retry."""
        job_id = row.job_id
        run_id = row.workflow_run_id
        held_at = row.runner_image_held_at
        retry_at = row.runner_image_retry_at
        look, due, seen_at = row[-3:]
        try:
            await self._client.get_workflow_handle(job_workflow_id(job_id)).signal(
                "wake"
            )
        except RPCError as exc:
            missing = exc.status is RPCStatusCode.NOT_FOUND
            failed = not missing
            if failed:
                logger.warning(
                    "wake %s failed: %s", job_workflow_id(job_id), scrub(exc.message)
                )
        else:
            failed = missing = False
            if source == "due_pass":
                source = "deadline" if due is not None and due <= seen_at else "look"
            logger.info(
                "held runner image wake delivered %s source=%s due=%s",
                job_workflow_id(job_id),
                source,
                due,
            )
        async with self._service.sessionmaker() as session:
            free = await session.scalar(
                sa.select(JobSubmission.job_id)
                .where(JobSubmission.job_id == job_id)
                .with_for_update(key_share=True, skip_locked=True)
            )
            if free is None:
                return not failed and not missing
            values: dict[str, Any] = {
                "look_at": _cleared(JobSubmission.look_at, look, seen_at),
                "due_at": (
                    sa.func.clock_timestamp() + HELD_PREPARATION_RETRY
                    if failed
                    else _cleared(JobSubmission.due_at, due, seen_at)
                ),
            }
            result = cast(
                sa.CursorResult[Any],
                await session.execute(
                    sa.update(JobSubmission)
                    .where(
                        JobSubmission.job_id == job_id,
                        JobSubmission.deployment == self._service.deployment,
                        JobSubmission.workflow_run_id == run_id,
                        JobSubmission.runner_image_workflow_id.is_not_distinct_from(
                            row.runner_image_workflow_id
                        ),
                        JobSubmission.runner_image_held_at.is_not_distinct_from(
                            held_at
                        ),
                        JobSubmission.runner_image_retry_at.is_not_distinct_from(
                            retry_at
                        ),
                        JobSubmission.due_at.is_not_distinct_from(due),
                    )
                    .values(**values)
                ),
            )
            if failed and result.rowcount:
                wake_dispatcher_on_commit(session.sync_session)
            await session.commit()
        return not failed and not missing

    async def _signal(
        self,
        rows: Sequence[tuple[Any, Any]],
        workflow_id: Callable[[Any], str] = job_workflow_id,
    ) -> tuple[list[tuple[Any, Any]], int]:
        """`wake` each row's workflow: the rows delivered (woken, or no workflow to
        tell), and how many were woken."""
        delivered: list[tuple[Any, Any]] = []

        async def wake(row: tuple[Any, Any]) -> bool:
            """Signal one row's workflow; False leaves its look for the next pass."""
            target = workflow_id(row[0])
            try:
                await self._client.get_workflow_handle(target).signal("wake")
            except RPCError as exc:
                if exc.status is not RPCStatusCode.NOT_FOUND:
                    # The look stays set, so the next pass wakes the row again.
                    logger.warning("wake %s failed: %s", target, scrub(exc.message))
                    return False
                # No workflow to tell: the orphan reconciler starts one to read the row.
                delivered.append(row)
                return False
            delivered.append(row)
            if getattr(row[1], "wait_reason", None) == "runner_image":
                logger.info("runner image wake delivered %s", target)
            return True

        woken = await _fan_out(rows, wake)
        pass_count("woken", woken)
        return delivered, woken

    # -- scheduled housekeeping -------------------------------------------------

    async def wake_dispatcher(self) -> None:
        """Nudge the dispatcher, starting it if gone: the recovery for a lost wake."""
        await start_dispatcher(
            self._client, self._temporal, self._service.heartbeat_seconds, wake=True
        )

    async def reconcile_orphans(self) -> int:
        """Release this deployment's rows whose workflow is gone, a page at a time;
        another deployment's workflows live on a server this one cannot see."""
        released = terminal_seen = terminal_released = 0
        after: UUID | None = None
        # A dead process may have lost its cleanup ask; each reconcile asks once more.
        start_gateway_cleanup()

        async def release(row: sa.Row[tuple[UUID, str | None, RunStatus]]) -> bool:
            """Count terminal retry rows separately from other orphan releases."""
            nonlocal terminal_released
            job_id, run_id, status = row
            found = await self._release_orphan((job_id, run_id))
            if found and status is RunStatus.FAILED:
                terminal_released += 1
            return found

        while True:
            async with self._service.sessionmaker() as session:
                owned = (
                    await session.execute(
                        sa.select(
                            JobSubmission.job_id,
                            JobSubmission.workflow_run_id,
                            JobSubmission.status,
                        )
                        .where(
                            JobSubmission.deployment == self._service.deployment,
                            JobSubmission.orchestration == "temporal",
                            JobSubmission.workflow_run_id.is_not(None),
                            sa.or_(
                                JobSubmission.status.in_(_ACTIVE), automatic_retry_due()
                            ),
                            *(() if after is None else (JobSubmission.job_id > after,)),
                        )
                        .order_by(JobSubmission.job_id)
                        .limit(_PASS_LIMIT)
                    )
                ).all()
            if not owned:
                logger.info(
                    "orphan reconcile complete deployment=%s released=%s "
                    "terminal_retry_seen=%s terminal_retry_released=%s",
                    self._service.deployment,
                    released,
                    terminal_seen,
                    terminal_released,
                )
                return released
            terminal_seen += sum(row.status is RunStatus.FAILED for row in owned)
            released += await _fan_out(owned, release)
            after = owned[-1][0]

    async def _release_orphan(self, row: tuple[UUID, str | None]) -> bool:
        """Release a row only if its observed workflow is no longer running."""
        job_id, run_id = row
        if await self._workflow_running(job_id):
            return False
        if not await self._service.release_orphaned_job(job_id, run_id):
            return False
        logger.warning("job %s had no running workflow; released", job_id)
        return True

    async def sweep_batch_status(self) -> int:
        """Keep this removed child callable while a pre-deploy history is open."""
        return await self.recover_local()

    def _reconcile_steps(
        self,
    ) -> tuple[tuple[str, Callable[[], Awaitable[int | None]]], ...]:
        """Isolated recovery steps folded into the deployment's single reconcile."""
        return (
            ("gateway_sync_asks", self._service.wake_gateway_sync_asks),
            ("local_recovery", self.recover_local),
            ("image_build_progress", self._service.recover_image_build_progress),
            ("campaigns", self._service.reconcile_campaigns_residual),
            ("remote_lanes", self._service.reconcile_remote_lanes),
            ("human_reviews", self._service.prepare_human_reviews),
        )

    async def reconcile_remote_lanes(self) -> int:
        """Run the deployment's single bounded reconcile, isolating each folded step."""
        # Review: "a slow provider pass suppresses later local recovery" & concurrency
        # shown invalid: STA-128/204 keep one serial loop (transactional tests share
        # one connection); wake_gateway_sync_asks runs first, human_reviews runs last.
        woken = 0
        for name, step in self._reconcile_steps():
            try:
                result = await step()
            except Exception:  # noqa: BLE001 -- one recovery step never skips the next
                logger.exception("reconcile step %s failed", name)
                continue
            if result is not None:
                woken += result
        return woken

    async def recover_local(self) -> int:
        """Recover revoked, exited, deleted and held rows for this deployment."""
        with pass_lap("gateway-record-deletions"):
            try:
                await self._service.reconcile_gateway_call_records()
            except Exception as exc:  # noqa: BLE001 -- one failed sweep must not hold the others
                logger.warning(
                    "gateway call-record recovery failed: %s", scrub(str(exc))
                )
        with pass_lap("revoked"):
            runs, conversations = await self._service.mark_revoked_runs()
        # Review finding shown invalid: `wake` is one kind of work, signalling workflows
        # through `_signal`, summed over its call sites as the rebuild pass sums a step,
        # and `woken` counts what it signalled.
        with pass_lap("wake"):
            woken = await self.wake(runs, PLUGIN_RUNS)
            woken += await self.wake(conversations, TASK_QA)
        # A runtime's last member exits as an unreaped zombie, so its reap sends no
        # event; this step wakes the runtime's row instead (live-events.md).
        with pass_lap("exited"):
            exited = await self._service.mark_exited_supervisors()
        with pass_lap("wake"):
            woken += await self._wake(exited)
        with pass_lap("deleted"):
            deleted = await self.wake_deleted_rows()
        pass_count("deleted", deleted)
        woken += deleted
        with pass_lap("held"):
            heads = await self._service.held_heads()
        pass_count("held", len(heads))
        with pass_lap("wake"):
            return woken + await self._wake(heads)

    async def wake_deleted_rows(self) -> int:
        """Recover open plugin and Task QA workflows whose deleted row left no \
tombstone."""
        query = (
            f"TaskQueue = '{self._temporal.control_task_queue}'"
            " AND ExecutionStatus = 'Running'"
            " AND WorkflowType IN ('PluginRunWorkflow', 'TaskQaWorkflow')"
        )
        try:
            listed = [run.id async for run in self._client.list_workflows(query)]
        except RPCError as exc:
            logger.warning("listing open runs failed: %s", scrub(exc.message))
            return 0
        if not listed:
            return 0
        # Both ids carry the row's key second: `plugin-run/<id>`, `task-qa/<id>/<n>`.
        keys = {workflow_id: UUID(workflow_id.split("/")[1]) for workflow_id in listed}
        ids = list(keys.values())
        async with self._service.sessionmaker() as session:
            kept = set(
                await session.scalars(
                    sa.select(Analysis.analysis_id)
                    .where(Analysis.analysis_id.in_(ids))
                    .union_all(
                        sa.select(TaskQaSession.session_id).where(
                            TaskQaSession.session_id.in_(ids)
                        )
                    )
                )
            )
        gone = [(run, None) for run, key in keys.items() if key not in kept]
        return (await self._signal(gone, str))[1]

    @activity.defn(name="housekeeping")
    @boundary
    async def housekeeping(self, name: str) -> None:
        """One named sweep from `schedules.housekeeping`, run by its Schedule; every run
        logs one INFO line: the sweep, its ms, its result and `ROW_FIELDS` fields."""
        owner = self if name in _ACTIVITY_SWEEPS else self._service
        started = time.monotonic()
        result: object = "cancelled"
        with timed_row(name) as fields:
            try:
                result = await getattr(owner, name)()
            except Exception as exc:
                result = f"error:{type(exc).__name__}"
                raise
            finally:
                # Review: "per-run INFO is noisy" was shown invalid: every sweep
                # returns an int or None, and no measured incident asks for a
                # sampling flag or cap.
                logger.info(
                    "housekeeping row=%s ms=%d result=%s%s",
                    name,
                    round((time.monotonic() - started) * 1000),
                    result,
                    fields(),
                )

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
            self.launch,
            self.recover_launch,
            self.poll_once,
            self.look_later,
            self.prepare_wait,
            self.terminalize,
            self.cancel,
            self.finish,
            self.release_gateway,
            self.start_workflows,
            self.deliver_cancellations,
            self.admit,
            self.drain_held_image_handoffs,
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

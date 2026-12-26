"""Writes the compute usage books from the launch paths (KTD2-KTD4).

Every write is idempotent on the attempt's provider key, so a retried activity or an
adopted Batch job never records an attempt twice. Nothing here refuses a launch.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Container, Mapping
from datetime import UTC, datetime
from decimal import Decimal
from functools import partial
from typing import Any, Protocol
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.tables import (
    ComputeMonthClose,
    ComputeUsageActive,
    ComputeUsageAttempt,
    ComputeUsageClose,
    ComputeUsageMeasurement,
    ComputeUsageStart,
    JobSubmission,
)
from ge_api.services.compute_accounting import (
    current_compute_accounting,
    payer_decision_for,
)
from ge_api.services.launch_records import Launch, record_launch
from ge_core.adapters.batch_plugin_jobs import JOB_PREFIX as BATCH_JOB_PREFIX
from ge_core.adapters.cloud_run_jobs import (
    ExecutionState,
    ExecutionView,
    JobShape,
    LaunchRecorder,
)
from ge_core.bundle import task_reference_digest
from ge_core.gcp_batch.usage import PhaseUsage
from ge_core.metering.payer import AttemptOutcome
from ge_core.metering.pricing import CLOUD_RUN_LANE
from ge_core.metering.usage import (
    BILL_DAY,
    month_of,
)
from ge_core.ports.runner import LaunchRecord, PhaseEnding, RunStatus
from ge_core.retry_policy import SystemErrorKind

logger = logging.getLogger(__name__)

#: Why the runner re-created a phase's Batch job: its placement loop moved on.
REPLACED_REASON = SystemErrorKind.CAPACITY_UNAVAILABLE.value
#: Failure reason stored on Spot executions ended by Batch exit code 50001.
PREEMPTED_REASON = "spot_preempted"


async def load_closed_months(
    session: AsyncSession, from_month: str | None = None
) -> frozenset[str]:
    """Invoice months already closed, optionally filtered from *from_month* onward."""
    stmt = sa.select(ComputeMonthClose.invoice_month)
    if from_month is not None:
        stmt = stmt.where(ComputeMonthClose.invoice_month >= from_month)
    return frozenset(await session.scalars(stmt))


async def record_missing_starts(
    session: AsyncSession, starts: Mapping[str, datetime]
) -> int:
    """Bulk-record *running_at* for open attempts in `compute_usage_active` whose
    `running_at` is still NULL, skipping already-started and closed attempts."""
    if not starts:
        return 0
    rows = (
        await session.execute(
            sa.select(ComputeUsageAttempt.attempt_id, ComputeUsageAttempt.attempt_key)
            .join(
                ComputeUsageActive,
                ComputeUsageActive.attempt_id == ComputeUsageAttempt.attempt_id,
            )
            .where(
                ComputeUsageAttempt.attempt_key.in_(starts.keys()),
                ComputeUsageActive.running_at.is_(None),
            )
        )
    ).all()
    if not rows:
        return 0
    await session.execute(
        pg_insert(ComputeUsageStart)
        .values([{"attempt_id": aid, "running_at": starts[key]} for aid, key in rows])
        .on_conflict_do_nothing(index_elements=["attempt_id"])
    )
    return len(rows)


async def record_start(
    session: AsyncSession, attempt_key: str, running_at: datetime
) -> bool:
    """Record *running_at* once for *attempt_key*; False if closed, unknown, or set."""
    return bool(await record_missing_starts(session, {attempt_key: running_at}))


async def record_close(
    session: AsyncSession,
    attempt_key: str,
    *,
    running_at: datetime | None,
    ended_at: datetime,
    outcome: AttemptOutcome,
    failure_reason: str | None = None,
    machine_type: str | None = None,
    execution_name: str | None = None,
    approximations: tuple[str, ...] = (),
    usage: Mapping[str, Any] | None = None,
    closed_months: Container[str] | None = None,
    inserted: list[UUID] | None = None,
) -> bool:
    """Close *attempt_key* once, priced by any bound policy; False if never recorded.
    *inserted* gains the attempt's id only when this call wrote its close row."""
    attempt = await session.scalar(
        sa.select(ComputeUsageAttempt).where(
            ComputeUsageAttempt.attempt_key == attempt_key
        )
    )
    if attempt is None:
        return False
    decision = (
        payer_decision_for(AttemptOutcome.NEVER_STARTED)
        if attempt.user_id is None
        else payer_decision_for(outcome, failure_reason)
    )
    payer = decision.payer
    if running_at is not None and running_at > ended_at:
        running_at = ended_at
    closed_id = await session.scalar(
        pg_insert(ComputeUsageClose)
        .values(
            attempt_id=attempt.attempt_id,
            running_at=running_at,
            ended_at=ended_at,
            outcome=outcome,
            reason=failure_reason,
            payer=payer,
            payer_rule_version=decision.rule_version,
            machine_type=machine_type,
            execution_name=execution_name,
            approximations=list(approximations),
        )
        .on_conflict_do_nothing(index_elements=["attempt_id"])
        .returning(ComputeUsageClose.attempt_id)
    )
    if closed_id is not None and inserted is not None:
        inserted.append(closed_id)
    policy = current_compute_accounting()
    if closed_id is not None and policy is not None:
        await policy.record_close_accounting(
            session,
            attempt,
            payer=payer,
            running_at=running_at,
            ended_at=ended_at,
            closed_months=closed_months,
        )
    if usage:
        await _record_measurement(session, attempt, PhaseUsage.model_validate(usage))
    return True


async def _record_preempted_slices(
    session: AsyncSession,
    attempt: ComputeUsageAttempt,
    slices: list[dict[str, Any]] | tuple[dict[str, Any], ...],
    *,
    fallback_ended_at: datetime,
    machine_type: str | None = None,
    closed_months: Container[str] | None = None,
) -> None:
    """Insert and close `-p1`, `-p2`, ... for *attempt*'s exit-50001 slices."""
    for index, raw in enumerate(slices, start=1):
        slice_key = f"{attempt.attempt_key}-p{index}"
        slice_running = _when(raw.get("running_at"))
        slice_ended = _when(raw.get("ended_at")) or fallback_ended_at
        await session.execute(
            pg_insert(ComputeUsageAttempt)
            .values(
                attempt_key=slice_key,
                source=attempt.source,
                user_id=attempt.user_id,
                organization_id=attempt.organization_id,
                feature=attempt.feature,
                lane=attempt.lane,
                subject_kind=attempt.subject_kind,
                subject_id=attempt.subject_id,
                phase=attempt.phase,
                attempt_number=attempt.attempt_number,
                machine_type=attempt.machine_type,
                vcpus=attempt.vcpus,
                memory_mib=attempt.memory_mib,
                gpu_type=attempt.gpu_type,
                gpu_count=attempt.gpu_count,
                boot_disk_gib=attempt.boot_disk_gib,
                region=attempt.region,
                provisioning_model=attempt.provisioning_model,
                cost_micros_per_second=attempt.cost_micros_per_second,
                charge_micros_per_second=attempt.charge_micros_per_second,
                started_at=attempt.started_at,
                approximations=list(attempt.approximations),
            )
            .on_conflict_do_nothing(index_elements=["attempt_key"])
        )
        await record_close(
            session,
            slice_key,
            running_at=slice_running,
            ended_at=slice_ended,
            outcome=AttemptOutcome.PREEMPTED,
            failure_reason=PREEMPTED_REASON,
            machine_type=machine_type or attempt.machine_type,
            closed_months=closed_months,
        )


def _upgraded_slices(
    slices: list[dict[str, Any]] | tuple[dict[str, Any], ...],
    machine_started_at: datetime | None,
) -> list[dict[str, Any]]:
    """Use *machine_started_at* for slice 0 only when it actually reached RUNNING."""
    upgraded = [dict(item) for item in slices]
    if (
        upgraded
        and machine_started_at is not None
        and _when(upgraded[0].get("running_at")) is not None
    ):
        upgraded[0]["running_at"] = machine_started_at.isoformat()
    return upgraded


async def _record_measurement(
    session: AsyncSession, attempt: ComputeUsageAttempt, used: PhaseUsage
) -> None:
    """Append *used* for *attempt*, keyed by its job's one task, agent and model."""
    task = agent = model = None
    if attempt.subject_kind == "job":
        job = await session.get(JobSubmission, UUID(attempt.subject_id))
        if job is not None:
            task, agent, model = await graded_identity(
                session, job.harbor_job_config, job.source_agent_job_id
            )
    cores = used.trial_cpu_peak_cores
    columns = frozenset(ComputeUsageMeasurement.__table__.columns.keys())
    measured = {
        key: value
        for key, value in used.model_dump(
            exclude={"trial_cpu_peak_cores", "interval_seconds"}
        ).items()
        if key in columns
    }
    await session.execute(
        pg_insert(ComputeUsageMeasurement)
        .values(
            attempt_id=attempt.attempt_id,
            task_digest=task,
            agent=agent,
            model=model,
            **measured,
            trial_cpu_peak_cores=None if cores is None else Decimal(str(cores)),
            interval_seconds=Decimal(str(used.interval_seconds)),
        )
        .on_conflict_do_nothing(index_elements=["attempt_id"])
    )


async def graded_identity(
    session: AsyncSession,
    config: Mapping[str, Any] | None,
    source_agent_job_id: UUID | None,
) -> tuple[str | None, str | None, str | None]:
    """(task, agent, model) whose output this job grades: its own one agent, else a
    regrade's source agent job's, since a regrade carries no agent of its own."""
    task, agent, model = job_task_and_agent(config)
    if agent is None and source_agent_job_id is not None:
        source = await session.get(JobSubmission, source_agent_job_id)
        if source is not None:
            _, agent, model = job_task_and_agent(source.harbor_job_config)
    return task, agent, model


async def measured_grader_peak(
    session: AsyncSession,
    config: Mapping[str, Any] | None,
    source_agent_job_id: UUID | None = None,
    *,
    owner: str | None,
) -> dict[str, float | int] | None:
    """The largest cores and memory *owner*'s graders of this task, agent and model used
    at declared limits; None unmeasured, or after a kill, timeout or unwatched run."""
    task, agent, model = await graded_identity(session, config, source_agent_job_id)
    # Without one known agent the key would match every agent-less row of the task.
    if task is None or agent is None:
        return None
    m, a, j = ComputeUsageMeasurement, ComputeUsageAttempt, JobSubmission
    # A run under lowered limits peaks below them, so it never sizes the next one; a
    # failed job's grader may have stopped early, so only succeeded jobs count.
    succeeded = sa.exists().where(
        j.job_id == sa.cast(a.subject_id, sa.Uuid), j.status == RunStatus.SUCCEEDED
    )
    declared = m.limit_cpus.is_(None) & m.limit_memory_mib.is_(None) & succeeded
    cores, memory, killed = (
        await session.execute(
            sa.select(
                sa.func.max(m.trial_cpu_peak_cores).filter(declared),
                sa.func.max(m.trial_memory_peak_mib).filter(declared),
                # A kill, a timeout, or a lowered run that could not watch for one
                # keeps the declaration. Review note (PR 1374): one tenant's veto only
                # restores the size graders had before 2026-11-01; it lowers nothing.
                sa.func.bool_or(
                    (m.oom_kills > 0)
                    | (m.verifier_timeouts > 0)
                    | (
                        ~m.oom_watched
                        & ~(m.limit_cpus.is_(None) & m.limit_memory_mib.is_(None))
                    )
                ),
            )
            .join(a, a.attempt_id == m.attempt_id)
            .where(
                m.task_digest == task,
                m.agent.is_not_distinct_from(agent),
                m.model.is_not_distinct_from(model),
                a.phase == "grader",
                a.user_id.is_not_distinct_from(owner),
            )
        )
    ).one()
    if killed or cores is None or memory is None:
        return None
    return {"cores": float(cores), "memory_mib": int(memory)}


async def measured_agent_disk(
    session: AsyncSession, config: Mapping[str, Any] | None, *, owner: str | None
) -> int | None:
    """The most boot disk, in GiB, *owner*'s agent phases of this one task used over
    every agent and model; None for a job of several tasks or one never measured."""
    task, _, _ = job_task_and_agent(config)
    if task is None:
        return None
    m, a = ComputeUsageMeasurement, ComputeUsageAttempt
    # Review finding shown invalid: every agent run counts, failed or censored, as a
    # censored peak is still disk the task used. Only the paying account's runs count,
    # so a run that filled its disk raises only its own account's next disk.
    return await session.scalar(
        sa.select(sa.func.max(m.disk_peak_gib))
        .join(a, a.attempt_id == m.attempt_id)
        .where(
            m.task_digest == task,
            a.phase == "agent",
            a.user_id.is_not_distinct_from(owner),
        )
    )


def job_task_and_agent(
    config: Mapping[str, Any] | None,
) -> tuple[str | None, str | None, str | None]:
    """(task digest, agent, model) of a job running one task with one agent; each is
    None where the job names several or none."""
    tasks, agents = (
        (config or {}).get("tasks") or [],
        (config or {}).get("agents") or [],
    )
    task = (
        task_reference_digest(str(tasks[0].get("path", "")))
        if len(tasks) == 1 and isinstance(tasks[0], Mapping)
        else None
    )
    if len(agents) != 1 or not isinstance(agents[0], Mapping):
        return task, None, None
    name, model = agents[0].get("name"), agents[0].get("model_name")
    return task, str(name) if name else None, str(model) if model else None


def feature_of(job: JobSubmission) -> str:
    """The feature a job's compute is reported under: its kind."""
    return job.kind


class JobUsageMeter:
    """The `LaunchMeter` VM runners report to; it reads each job's owner by id."""

    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        """Write through *sessionmaker*, committing each record itself."""
        self._sessionmaker = sessionmaker
        self._clock = clock

    async def launched(self, record: LaunchRecord) -> None:
        """Write the attempt before the runner's create call; a failure is logged."""
        try:
            await self._launched(record)
        except Exception:  # noqa: BLE001 -- the usage books never refuse a launch
            logger.warning(
                "usage record failed for %s", record.attempt_key, exc_info=True
            )

    async def started(self, attempt_key: str, running_at: datetime) -> None:
        """Record when *attempt_key* entered RUNNING; a failure is logged."""
        try:
            await self._started(attempt_key, running_at)
        except Exception:  # noqa: BLE001 -- the usage books never refuse a launch
            logger.warning("usage start failed for %s", attempt_key, exc_info=True)

    async def ended(self, ending: PhaseEnding) -> None:
        """Close a phase that succeeded, or an attempt the runner replaced; a failure
        is logged and the terminal sweep closes it."""
        try:
            await self._ended(ending)
        except Exception:  # noqa: BLE001 -- the usage books never refuse a launch
            logger.warning(
                "usage close failed for %s", ending.attempt_key, exc_info=True
            )

    async def _launched(self, record: LaunchRecord) -> None:
        """Write *record*'s attempt with its job's owner and feature."""
        async with self._sessionmaker() as session:
            job = await session.get(JobSubmission, record.job_id)
            if job is None:
                return
            await record_launch(
                session,
                Launch(
                    attempt_key=record.attempt_key,
                    user_id=job.submitted_by,
                    organization_id=(
                        str(job.organization_id)
                        if job.organization_id is not None
                        else None
                    ),
                    feature=feature_of(job),
                    lane=job.environment,
                    subject_kind="job",
                    subject_id=str(record.job_id),
                    phase=record.phase,
                    attempt_number=record.attempt,
                    machine_type=record.machine_type,
                    region=record.region,
                    provisioning_model=record.provisioning_model,
                    boot_disk_gib=record.boot_disk_gib,
                    gpu_type=record.gpu_type,
                    gpu_count=record.gpu_count,
                    external_ip=record.external_ip,
                    started_at=self._clock(),
                ),
            )
            await session.commit()

    async def _started(self, attempt_key: str, running_at: datetime) -> None:
        """Persist *running_at* for *attempt_key*."""
        async with self._sessionmaker() as session:
            if await record_start(session, attempt_key, running_at):
                await session.commit()

    async def _ended(self, ending: PhaseEnding) -> None:
        """Close *ending*'s attempt and any prior exit-50001 Spot slices."""
        async with self._sessionmaker() as session:
            await record_close(
                session,
                ending.attempt_key,
                running_at=ending.running_at,
                ended_at=ending.ended_at,
                outcome=AttemptOutcome.COMPLETED
                if ending.completed
                else AttemptOutcome.FAILED,
                failure_reason=None if ending.completed else REPLACED_REASON,
                machine_type=ending.machine_type,
                usage=ending.usage,
            )
            if ending.preempted_slices:
                attempt = await session.scalar(
                    sa.select(ComputeUsageAttempt).where(
                        ComputeUsageAttempt.attempt_key == ending.attempt_key
                    )
                )
                if attempt is not None:
                    await _record_preempted_slices(
                        session,
                        attempt,
                        ending.preempted_slices,
                        fallback_ended_at=ending.ended_at,
                        machine_type=ending.machine_type,
                    )
            await session.commit()


#: How a terminal job's attempts end, for live closes and the backfill alike.
JOB_OUTCOMES = {
    RunStatus.SUCCEEDED: AttemptOutcome.COMPLETED,
    RunStatus.CANCELLED: AttemptOutcome.CANCELLED,
    RunStatus.FAILED: AttemptOutcome.FAILED,
}

#: A phase the lane reports SUCCEEDED completed, whatever the job did later; any other
#: phase state takes the job's outcome and reason, so a platform failure stays ours.
PHASE_SUCCEEDED = "SUCCEEDED"


async def close_job_attempts(
    session: AsyncSession,
    job: JobSubmission,
    status: RunStatus,
    metadata: Callable[[], Awaitable[Mapping[str, Any] | None]],
    now: datetime,
    *,
    final: bool = False,
    closed_months: Container[str] | None = None,
) -> int:
    """`_close_job_attempts` in a savepoint; returns the attempts closed. A failure is
    logged, rolled back and counts 0, never raised (the books never fail a job)."""
    try:
        async with session.begin_nested():
            closed = await _close_job_attempts(
                session,
                job,
                status,
                metadata,
                now,
                final=final,
                closed_months=closed_months,
            )
            if final:
                job.usage_close_pending = False
    except Exception:  # noqa: BLE001 -- the sweep retries what this pass could not close
        logger.warning("usage close failed for %s", job.job_id, exc_info=True)
        return 0
    return closed


async def _close_job_attempts(
    session: AsyncSession,
    job: JobSubmission,
    status: RunStatus,
    metadata: Callable[[], Awaitable[Mapping[str, Any] | None]],
    now: datetime,
    *,
    final: bool = False,
    closed_months: Container[str] | None = None,
) -> int:
    """Close *job*'s open attempts (KTD4); return how many this call wrote. Unreported
    never started, no report starts at launch, unreadable waits unless *final*."""
    open_attempts = list(
        await session.scalars(
            sa.select(ComputeUsageAttempt)
            .outerjoin(ComputeUsageClose)
            .where(
                ComputeUsageAttempt.subject_kind == "job",
                ComputeUsageAttempt.subject_id == str(job.job_id),
                ComputeUsageClose.attempt_id.is_(None),
            )
        )
    )
    if not open_attempts:
        return 0
    unavailable: tuple[str, ...] = ()
    # Review note (PR 1048): no provider I/O inside the transaction; the one lane
    # with a report (Batch) builds it from its `runner_handles` row in this database.
    try:
        report = await metadata()
    except Exception:  # noqa: BLE001 -- metering must not fail a finished job
        if not final:
            logger.warning("phase report unavailable for %s; sweep closes", job.job_id)
            return 0
        report, unavailable = None, ("report_unavailable",)
    if closed_months is None:
        priced = [a for a in open_attempts if a.cost_micros_per_second is not None]
        if priced:
            earliest = min(month_of(a.started_at.astimezone(BILL_DAY)) for a in priced)
            closed_months = await load_closed_months(session, earliest)
    phases = _phase_records(report)
    outcome = JOB_OUTCOMES[status]
    inserted: list[UUID] = []
    for attempt in open_attempts:
        record = phases.get(attempt.attempt_key)
        approximations: tuple[str, ...] = ()
        preempted_slices = (record.get("preempted_slices") or ()) if record else ()
        reported = (
            AttemptOutcome.COMPLETED
            if record and record.get("state") == PHASE_SUCCEEDED
            else None
        )
        if record is not None:
            if preempted_slices:
                running_at = _when(record.get("final_running_at"))
                if running_at is None and reported is not None:
                    running_at = _when(preempted_slices[-1].get("ended_at")) or _when(
                        record.get("running_at")
                    )
            else:
                running_at = _when(record.get("machine_started_at")) or _when(
                    record.get("running_at")
                )
            ended_at = _when(record.get("ended_at")) or now
        elif report is None:
            running_at, ended_at = attempt.started_at, now
            approximations = ("launch_to_terminal", *unavailable)
        else:
            running_at, ended_at = None, now
        preempted = bool(record and record.get("preempted")) or (
            record is not None
            and reported is None
            and status is RunStatus.FAILED
            and job.failure_reason == PREEMPTED_REASON
        )
        if preempted:
            ending = AttemptOutcome.PREEMPTED
        elif running_at is None:
            ending = AttemptOutcome.NEVER_STARTED
        else:
            ending = reported or outcome
        failure_reason = (
            PREEMPTED_REASON
            if ending is AttemptOutcome.PREEMPTED
            else job.failure_reason
            if ending is AttemptOutcome.FAILED
            else None
        )
        await record_close(
            session,
            attempt.attempt_key,
            running_at=running_at,
            ended_at=ended_at,
            outcome=ending,
            failure_reason=failure_reason,
            machine_type=record.get("machine_type") if record else None,
            approximations=approximations,
            usage=record.get("usage") if record else None,
            closed_months=closed_months,
            inserted=inserted,
        )
        if preempted_slices and record is not None:
            await _record_preempted_slices(
                session,
                attempt,
                _upgraded_slices(
                    preempted_slices, _when(record.get("machine_started_at"))
                ),
                fallback_ended_at=ended_at,
                machine_type=record.get("machine_type"),
                closed_months=closed_months,
            )
    return len(inserted)


async def close_terminal_attempts(
    session: AsyncSession,
    metadata: Callable[[JobSubmission], Awaitable[Mapping[str, Any] | None]],
    now: datetime,
) -> tuple[int, int]:
    """Recover marked terminal jobs, locking each against a concurrent late attempt;
    return the jobs visited and the attempts closed."""
    jobs = (
        await session.scalars(
            sa.select(JobSubmission)
            .where(JobSubmission.usage_close_pending.is_(True))
            .order_by(JobSubmission.job_id)
            .with_for_update(key_share=True, skip_locked=True)
        )
    ).all()
    if not jobs:
        return 0, 0
    closed_months = await load_closed_months(session)
    closed = 0
    for job in jobs:
        closed += await close_job_attempts(
            session,
            job,
            job.status,
            partial(metadata, job),
            job.finished_at or now,
            final=True,
            closed_months=closed_months,
        )
    return len(jobs), closed


def _phase_records(metadata: Mapping[str, Any] | None) -> dict[str, dict[str, Any]]:
    """The runner's phase records keyed by attempt key (the job name's last part)."""
    found: dict[str, dict[str, Any]] = {}
    for record in ((metadata or {}).get("phases") or {}).values():
        if isinstance(record, dict) and record.get("job_name"):
            found[str(record["job_name"]).rsplit("/", 1)[-1]] = record
    return found


def _when(raw: object) -> datetime | None:
    """An ISO timestamp from a phase report, or None."""
    return datetime.fromisoformat(raw) if isinstance(raw, str) and raw else None


class _Executions(Protocol):
    """The part of `CloudRunJobs` a close reads."""

    async def get(self, name: str) -> ExecutionView | None:
        """One execution as it stands."""
        ...


def cloud_run_recorder(
    sessions: async_sessionmaker[AsyncSession],
    *,
    attempt_key: str,
    user_id: str | None,
    feature: str,
    subject_kind: str,
    subject_id: str,
    organization_id: str | None = None,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> LaunchRecorder:
    """The recorder a plugin or Task QA launch calls first, committing on its own; a
    shape naming a VM lane (Batch) is recorded there with its machine and disk."""

    async def record(shape: JobShape) -> str:
        """Write the attempt with the template's shape; the key it is filed under, even
        when the write raises, as a commit whose reply was lost may have succeeded."""
        # A Batch VM goes under its job id (`plugin_run_attempt_key`).
        # Reviewed 2026-11-11 (PR 1773): `shape.job` is the bare id, and
        # rpartition keeps a name with no `/jobs/` whole, so both forms give
        # one key (`test_a_batch_plugin_run_is_keyed_by_its_batch_job`).
        key = (
            plugin_run_attempt_key("", shape.job)
            if shape.lane and shape.lane != CLOUD_RUN_LANE
            else attempt_key
        )
        try:
            async with sessions() as session:
                await record_launch(
                    session,
                    Launch(
                        attempt_key=key,
                        user_id=user_id,
                        organization_id=organization_id,
                        feature=feature,
                        lane=shape.lane or CLOUD_RUN_LANE,
                        subject_kind=subject_kind,
                        subject_id=subject_id,
                        machine_type=shape.machine_type,
                        region=shape.region,
                        provisioning_model="STANDARD",
                        vcpus=shape.vcpus,
                        memory_mib=shape.memory_mib,
                        boot_disk_gib=shape.boot_disk_gib,
                        external_ip=shape.external_ip,
                        started_at=clock(),
                    ),
                )
                await session.commit()
        except Exception:  # noqa: BLE001 -- the usage books never refuse a launch
            # Review (STA-505): every failure is caught, and `CloudRunJobs.run` launched
            # after one on main too; refusing a write that failed before its commit is
            # a new refusal on a run (Code 14). A key with no row is never looked up,
            # as `launched_execution` reads open rows, so that launch is not recovered.
            logger.warning("usage record failed for attempt %s", key, exc_info=True)
        return key

    return record


_EXECUTION_OUTCOMES = {
    ExecutionState.SUCCEEDED: AttemptOutcome.COMPLETED,
    ExecutionState.CANCELLED: AttemptOutcome.CANCELLED,
    ExecutionState.FAILED: AttemptOutcome.FAILED,
    ExecutionState.RUNNING: AttemptOutcome.CANCELLED,
}


async def record_cloud_run_start(
    sessions: async_sessionmaker[AsyncSession],
    attempt_key: str,
    running_at: datetime,
) -> None:
    """Record *running_at* for a Cloud Run or Batch plugin execution; errors are
    logged so a books error never holds back a launch or poll."""
    try:
        async with sessions() as session:
            if await record_start(session, attempt_key, running_at):
                await session.commit()
    except Exception:  # noqa: BLE001 -- the usage books never fail a run
        logger.warning("usage start failed for %s", attempt_key, exc_info=True)


async def close_cloud_run(
    sessions: async_sessionmaker[AsyncSession],
    jobs: _Executions,
    attempt_key: str,
    execution: str,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    subject_id: str | None = None,
) -> None:
    """Close a Cloud Run attempt from its execution's own start and completion; a
    failure is logged, so a books error never holds back a finished run."""
    try:
        await _close_cloud_run(sessions, jobs, attempt_key, execution, now, subject_id)
    except Exception:  # noqa: BLE001 -- the usage books never fail a finished run
        logger.warning("usage close failed for %s", attempt_key, exc_info=True)


async def _close_cloud_run(
    sessions: async_sessionmaker[AsyncSession],
    jobs: _Executions,
    attempt_key: str,
    execution: str,
    now: Callable[[], datetime],
    subject_id: str | None = None,
) -> None:
    """Read the execution's times and write the attempt's close; with no execution,
    every open attempt for *subject_id*'s analysis closes as never started too."""
    view = await jobs.get(execution) if execution else None
    running_at = view.start_time if view is not None else None
    outcome = (
        _EXECUTION_OUTCOMES[view.state]
        if view is not None and running_at is not None
        else AttemptOutcome.NEVER_STARTED
    )
    async with sessions() as session:
        await record_close(
            session,
            attempt_key,
            running_at=running_at,
            ended_at=(view.completion_time if view is not None else None) or now(),
            outcome=outcome,
            execution_name=execution or None,
        )
        if not execution and subject_id is not None:
            # A Batch launch records under the job id it made before the create call,
            # so a failed create leaves that key behind with no handle to name it.
            stranded = await session.scalars(
                sa.select(ComputeUsageAttempt.attempt_key).where(
                    ComputeUsageAttempt.subject_kind == "analysis",
                    ComputeUsageAttempt.subject_id == subject_id,
                    ~sa.exists().where(
                        ComputeUsageClose.attempt_id == ComputeUsageAttempt.attempt_id
                    ),
                )
            )
            stranded_keys = stranded.all()
            if stranded_keys:
                closed_months = await load_closed_months(session)
                for key in stranded_keys:
                    await record_close(
                        session,
                        key,
                        running_at=None,
                        ended_at=now(),
                        outcome=AttemptOutcome.NEVER_STARTED,
                        closed_months=closed_months,
                    )
        await session.commit()


def plugin_run_attempt_key(analysis_id: str, execution: str | None = None) -> str:
    """The attempt key of one plugin run's execution: a Batch job's id, as a trial's is,
    since Batch labels its VM `batch-job-id` with it and bill lines match on that."""
    job = (execution or "").rpartition("/jobs/")[2]
    return job if job.startswith(BATCH_JOB_PREFIX) else f"plugin_run:{analysis_id}"


def conversation_feature(plugin: str) -> str:
    """The feature a conversation's compute is reported under: its plugin."""
    return plugin.replace("-", "_")


def task_qa_attempt_key(session_id: str, generation: int) -> str:
    """The attempt key of one Task QA generation's execution."""
    return f"task_qa:{session_id}:{generation}"


def trace_conversion_attempt_key(group_id: str) -> str:
    """The attempt key of one trace group conversion's Cloud Run execution."""
    return f"trace_conversion:{group_id}"


__all__ = [
    "CLOUD_RUN_LANE",
    "close_cloud_run",
    "cloud_run_recorder",
    "plugin_run_attempt_key",
    "conversation_feature",
    "task_qa_attempt_key",
    "trace_conversion_attempt_key",
    "JobUsageMeter",
    "Launch",
    "close_job_attempts",
    "load_closed_months",
    "record_close",
    "record_cloud_run_start",
    "record_launch",
    "record_missing_starts",
    "record_start",
]

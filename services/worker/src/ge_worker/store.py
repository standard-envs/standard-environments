"""The durable job queue, in Postgres (SPEC 8.7 item 1).

`ge_core`'s `InMemoryQueue` says of itself that it is process-local and not
durable, which is honest and correct for the POC -- and unusable for the thing
this service exists to guarantee. A lab's 5,000-trial job has to survive a
deploy, so the queue is a table.

The protocol is the one `ge_core.ports.queue.JobQueue` describes, implemented
against SQL:

* **Dequeue leases, it does not remove.** A worker that dies mid-job must not
  take the job with it. The lease expires and the row becomes claimable again.
* **Ack and nack are explicit.** A queue you can only pop from cannot recover
  from a crash.
* **The lease token proves the acker is the current lessee.** A worker
  returning from a long pause must not be able to ack work someone else has
  taken over. This is the failure that produces two Harbor processes writing
  the same output directory.

`FOR UPDATE SKIP LOCKED` is what makes the claim safe with many workers: each
one takes a different row instead of blocking on the same one, without any
worker-side coordination.

**At-least-once, not exactly-once.** That is the only guarantee that survives a
hard kill, so ingestion is idempotent (see `ingest.py`) rather than the queue
pretending otherwise.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, NamedTuple
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    JobCredential,
    JobEnv,
    JobSubmission,
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptExecution,
    RunGroupAttemptSlot,
    RunGroupPlacementDecision,
    RunnerImageBuild,
    Task,
)
from ge_api.services.job_env import build_job_env
from ge_core.harbor.lane_reservation import LANE_RESERVATION_KEY
from ge_core.models.credential import CredentialRole
from ge_core.models.job_env import refused_job_env_selector_names
from ge_core.ports.runner import RunStatus
from ge_core.scrubber import scrub

DEFAULT_KIND = "harbor_run"


def claim_readiness_conditions(now: datetime) -> list[Any]:
    """Base readiness before any kind/environment/lane filter (415 finding 5):
    shared with studio_admission so a job awaiting its image build is never
    charged against a lane it cannot actually claim yet."""
    return [
        JobSubmission.status == RunStatus.PENDING,
        JobSubmission.available_at <= now,
        JobSubmission.cancel_requested_at.is_(None),
        JobSubmission.terminal_status.is_(None),
        # 233c-2b: a job stamped with the wanted contract digest waits for
        # that rebuild to succeed; a NULL digest is unaffected.
        sa.or_(
            JobSubmission.runner_contract_digest.is_(None),
            sa.select(RunnerImageBuild.id)
            .where(
                RunnerImageBuild.contract_digest
                == JobSubmission.runner_contract_digest,
                RunnerImageBuild.provider == JobSubmission.environment,
                RunnerImageBuild.status == RunStatus.SUCCEEDED,
            )
            .exists(),
        ),
    ]


class StaleLease(RuntimeError):
    """The lease token presented is not the current one.

    Raised rather than silently ignored: a worker acting on a lease it no
    longer holds is a bug that otherwise shows up as duplicated work much
    later, somewhere else.
    """


#: A Studio-supplied failure is bounded before it is retained (430).
_MAX_STUDIO_ERROR_LENGTH = 2000


def _failure_metadata(
    job: JobSubmission,
    *,
    stage: str,
    reason: str,
    retryable: bool,
) -> tuple[str | None, str | None, bool]:
    if job.kind != DEFAULT_KIND:
        return None, None, False
    return stage, reason, retryable


async def enqueue(
    session: AsyncSession,
    *,
    harbor_job_config: dict[str, Any],
    submitted_by: str | None = None,
    environment: str = "docker",
    kind: str = DEFAULT_KIND,
    estimated_usd: float | None = None,
    litellm_key: str | None = None,
    credentials: Mapping[CredentialRole, UUID] | None = None,
    env: Mapping[str, str] | None = None,
    max_attempts: int = 3,
) -> JobSubmission:
    """Accept a job. It is durable the moment this commits.

    `credentials` is a mapping because a trial needs two: the agent drives the
    harness and the verifier's judge authenticates separately, usually to a
    different provider (R24). `env` carries only the shared registry's reviewed
    judge/model/effort selectors; the shared service refuses every other
    name/value pair, so this cannot become a plaintext or host-process-control
    channel.
    """
    job = JobSubmission(
        credentials=[
            JobCredential(role=role, credential_id=credential_id)
            for role, credential_id in (credentials or {}).items()
        ],
        # Through the shared validator, not a bare loop: this path used to skip
        # the name and shape checks and rely on the database's CHECK, which
        # turns a fixable mistake into an unreadable IntegrityError.
        env=build_job_env(env),
        kind=kind,
        submitted_by=submitted_by,
        status=RunStatus.PENDING,
        environment=environment,
        harbor_job_config=harbor_job_config,
        estimated_usd=estimated_usd,
        litellm_key=litellm_key,
        max_attempts=max_attempts,
    )
    session.add(job)
    await session.flush()

    return job


async def claim(
    session: AsyncSession,
    *,
    kinds: list[str] | None = None,
    environments: Sequence[str] | None = None,
    lease_seconds: int = 300,
    job_ids: Sequence[UUID] | None = None,
    exclude_job_ids: Sequence[UUID] | None = None,
) -> JobSubmission | None:
    """Lease the next available job, or None.

    Oldest-available first, so a job that has been waiting cannot be starved by
    a steady arrival of new ones. `environments` names the execution lanes this
    worker serves; a job for another lane is left for the worker that has it.
    `exclude_job_ids` skips jobs waiting on a Studio lane (415), left PENDING
    for the next tick.
    """
    while True:
        now = datetime.now(UTC)
        conditions = claim_readiness_conditions(now)
        if kinds:
            conditions.append(JobSubmission.kind.in_(kinds))
        if environments is not None:
            conditions.append(JobSubmission.environment.in_(list(environments)))
        if job_ids is not None:
            if not job_ids:
                return None
            conditions.append(JobSubmission.job_id.in_(list(job_ids)))
        if exclude_job_ids:
            conditions.append(JobSubmission.job_id.notin_(list(exclude_job_ids)))

        candidate = await session.scalar(
            sa.select(JobSubmission)
            .where(sa.and_(*conditions))
            .order_by(
                JobSubmission.available_at.asc(), JobSubmission.submitted_at.asc()
            )
            .limit(1)
            # SKIP LOCKED: another worker mid-claim on this row means take the next
            # one, not wait. Without it, N workers serialize on the queue head.
            .with_for_update(skip_locked=True)
        )
        if candidate is None:
            return None

        # Query the rows directly rather than trusting an already-populated ORM
        # relationship. A raw insert in this same process can otherwise leave
        # the identity-map collection stale and bypass this final queue check.
        selector_rows = (
            await session.execute(
                sa.select(JobEnv.name, JobEnv.value).where(
                    JobEnv.job_id == candidate.job_id
                )
            )
        ).tuples()
        selector_env = {name: value for name, value in selector_rows}
        refused = sorted(refused_job_env_selector_names(selector_env))
        if refused:
            # Historical queue rows can predate the current exact selector
            # registry. They are user-invalid, not transient runner failures:
            # terminally refuse them while the row is still unclaimed so a
            # deploy does not consume every attempt retrying the same input.
            # Names are operational metadata; values may be credentials and
            # must never enter this diagnostic.
            candidate.status = RunStatus.FAILED
            candidate.finished_at = now
            candidate.last_error = (
                "job environment refused before launch; unsupported selector "
                f"name(s): {', '.join(refused)}"
            )
            await session.flush()
            # Do not let one legacy row block the next valid queued job during
            # this worker tick.
            continue

        candidate.status = RunStatus.RUNNING
        candidate.lease_token = uuid4()
        candidate.lease_expires_at = now + timedelta(seconds=lease_seconds)
        candidate.attempts += 1
        candidate.started_at = candidate.started_at or now
        await session.flush()
        return candidate


async def expiring_leases(
    session: AsyncSession, *, limit: int = 100
) -> list[JobSubmission]:
    """Jobs whose lease has run out, without changing any of them.

    A read-only preview of what `reclaim_expired` is about to act on, so the
    caller can do work that must happen *before* the row's state changes --
    specifically, destroying credential material for a job that is about to be
    marked FAILED and will then never be looked at again. Reading first rather
    than returning the jobs from `reclaim_expired` keeps that function's single
    responsibility intact and keeps its callers, which only want a count,
    unchanged.
    """
    now = datetime.now(UTC)
    result = await session.scalars(
        sa.select(JobSubmission)
        .where(
            JobSubmission.status == RunStatus.RUNNING,
            JobSubmission.cancel_requested_at.is_(None),
            JobSubmission.terminal_status.is_(None),
            JobSubmission.lease_expires_at.is_not(None),
            JobSubmission.lease_expires_at < now,
        )
        .order_by(JobSubmission.lease_expires_at.asc())
        .limit(limit)
        .with_for_update(skip_locked=True)
    )
    return list(result)


def _drop_lane_reservation(job: JobSubmission) -> None:
    """A stamp is one tick's admission, not a durable request, so every path
    back to PENDING clears it (433 r2, CodeRabbit)."""
    if LANE_RESERVATION_KEY in job.harbor_job_config:
        job.harbor_job_config = {
            key: value
            for key, value in job.harbor_job_config.items()
            if key != LANE_RESERVATION_KEY
        }


async def reclaim_expired(session: AsyncSession, *, limit: int = 100) -> int:
    """Return jobs whose lease ran out to the pending pool.

    This is the recovery half of the lease. A worker killed between claiming
    and finishing leaves a row in `running` with an expired lease; without this
    sweep the job is stuck forever, which is worse than failing it.

    The lease token is cleared, so the dead worker's eventual ack is rejected
    rather than clobbering whoever picked the job up.
    """
    now = datetime.now(UTC)
    stale = await session.scalars(
        sa.select(JobSubmission)
        .where(
            JobSubmission.status == RunStatus.RUNNING,
            JobSubmission.cancel_requested_at.is_(None),
            JobSubmission.terminal_status.is_(None),
            JobSubmission.lease_expires_at.is_not(None),
            JobSubmission.lease_expires_at < now,
        )
        .order_by(JobSubmission.lease_expires_at.asc())
        .limit(limit)
        .with_for_update(skip_locked=True)
    )

    reclaimed = 0
    for job in stale:
        job.lease_token = None
        job.lease_expires_at = None
        if job.attempts >= job.max_attempts:
            job.status = RunStatus.FAILED
            job.finished_at = now
            job.last_error = f"lease expired after {job.attempts} attempt(s); giving up"
            stage = "grader" if job.retry_of_trial_id else "agent"
            job.failure_stage, job.failure_reason, job.failure_retryable = (
                _failure_metadata(
                    job,
                    stage=stage,
                    reason=(
                        "grader_transport" if stage == "grader" else "runner_transport"
                    ),
                    retryable=True,
                )
            )
        else:
            job.status = RunStatus.PENDING
            _drop_lane_reservation(job)
            job.available_at = now
            job.last_error = "lease expired; returned to the queue"
        reclaimed += 1

    await session.flush()
    return reclaimed


async def claim_cancellation(
    session: AsyncSession,
    *,
    kinds: list[str] | None = None,
    environments: Sequence[str] | None = None,
    exclude_job_ids: set[UUID] | None = None,
    lease_seconds: int = 300,
) -> JobSubmission | None:
    """Lease one durable cancellation request for worker-owned cleanup.

    Pending requests have never spent. A running request with a durable handle
    enters this lane even while its old lease is live: the row lock is the
    exclusive boundary before runner IO. A live no-handle reservation stays
    with its launcher, which re-checks cancellation immediately after submit.
    """
    now = datetime.now(UTC)
    conditions = [
        JobSubmission.cancel_requested_at.is_not(None),
        sa.or_(
            JobSubmission.cancellation_started_at.is_(None),
            JobSubmission.available_at <= now,
        ),
        sa.or_(
            JobSubmission.status == RunStatus.PENDING,
            sa.and_(
                JobSubmission.status == RunStatus.RUNNING,
                sa.or_(
                    JobSubmission.external_ref.is_not(None),
                    JobSubmission.cancellation_started_at.is_not(None),
                    JobSubmission.lease_token.is_(None),
                    JobSubmission.lease_expires_at.is_(None),
                    JobSubmission.lease_expires_at < now,
                ),
            ),
        ),
    ]
    if kinds:
        conditions.append(JobSubmission.kind.in_(kinds))
    if environments is not None:
        conditions.append(JobSubmission.environment.in_(list(environments)))
    if exclude_job_ids:
        conditions.append(JobSubmission.job_id.not_in(exclude_job_ids))
    job = await session.scalar(
        sa.select(JobSubmission)
        .where(sa.and_(*conditions))
        .order_by(
            JobSubmission.available_at.asc(),
            JobSubmission.cancel_requested_at.asc(),
        )
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    if job is None:
        return None
    job.status = RunStatus.RUNNING
    job.cancellation_started_at = job.cancellation_started_at or now
    job.lease_token = uuid4()
    job.lease_expires_at = now + timedelta(seconds=lease_seconds)
    await session.flush()
    return job


async def claim_terminalization(
    session: AsyncSession,
    *,
    kinds: list[str] | None = None,
    environments: Sequence[str] | None = None,
    job_id: UUID | None = None,
    expected_lease_token: UUID | None = None,
    exclude_job_ids: set[UUID] | None = None,
    lease_seconds: int = 300,
) -> JobSubmission | None:
    """Exclusively lease one observed-terminal result-processing retry.

    Queue scans may take only an unowned or expired row.  A worker that just
    observed the terminal state may instead present its exact current lease;
    retaining that token fences the immediate handoff without letting another
    worker consume the same retry budget while the lease remains live.
    """
    now = datetime.now(UTC)
    available_lease = sa.or_(
        JobSubmission.lease_token.is_(None),
        JobSubmission.lease_expires_at.is_(None),
        JobSubmission.lease_expires_at < now,
    )
    conditions = [
        JobSubmission.status == RunStatus.RUNNING,
        JobSubmission.terminal_status.is_not(None),
        (
            sa.or_(
                available_lease,
                JobSubmission.lease_token == expected_lease_token,
            )
            if expected_lease_token is not None
            else available_lease
        ),
    ]
    if job_id is None:
        conditions.append(JobSubmission.cancel_requested_at.is_(None))
    if kinds:
        conditions.append(JobSubmission.kind.in_(kinds))
    if environments is not None:
        conditions.append(JobSubmission.environment.in_(list(environments)))
    if job_id is not None:
        conditions.append(JobSubmission.job_id == job_id)
    if exclude_job_ids:
        conditions.append(JobSubmission.job_id.not_in(exclude_job_ids))
    job = await session.scalar(
        sa.select(JobSubmission)
        .where(sa.and_(*conditions))
        .order_by(JobSubmission.submitted_at.asc())
        .limit(1)
        .with_for_update(skip_locked=True)
        .execution_options(populate_existing=True)
    )
    if job is None:
        return None
    if expected_lease_token is None or job.lease_token != expected_lease_token:
        job.lease_token = uuid4()
    job.lease_expires_at = now + timedelta(seconds=lease_seconds)
    await session.flush()
    return job


async def record_handle(
    session: AsyncSession,
    job: JobSubmission,
    *,
    external_ref: str | None,
    output_dir: str | None,
) -> None:
    """Persist where the running process can be found again.

    Written the moment Harbor is launched, before anything else happens. A job
    we started and cannot find again is strictly worse than one we never
    started -- it burns metered spend nobody can attribute and leaves
    containers nobody will clean up.
    """
    job.external_ref = external_ref
    # A launch that took is not the failure a previous attempt recorded.
    job.last_error = None
    job.output_dir = output_dir
    await session.flush()


async def heartbeat(
    session: AsyncSession, job: JobSubmission, *, lease_seconds: int = 300
) -> None:
    """Extend the lease on a job that is genuinely still running.

    Harbor jobs outlive any sane lease, so a long job must renew or the sweeper
    reclaims work that is progressing fine.
    """
    _require_lease(job)
    job.lease_expires_at = datetime.now(UTC) + timedelta(seconds=lease_seconds)
    await session.flush()


async def ack(
    session: AsyncSession,
    job: JobSubmission,
    *,
    status: RunStatus = RunStatus.SUCCEEDED,
) -> None:
    """Mark leased work complete."""
    _require_lease(job)
    job.status = status
    job.finished_at = datetime.now(UTC)
    job.lease_token = None
    job.lease_expires_at = None
    await session.flush()


async def defer_unstarted_launch(
    session: AsyncSession,
    job: JobSubmission,
    *,
    error: str | None,
    retry_in_seconds: int,
) -> None:
    """Requeue a cleanup-blocked claim without charging a launch attempt;
    `error=None` leaves `last_error` alone, for a wait that is not a failure."""

    _require_lease(job)
    if job.attempts <= 0:
        raise RuntimeError("claimed launch has no attempt to restore")
    now = datetime.now(UTC)
    job.attempts -= 1
    job.status = RunStatus.PENDING
    _drop_lane_reservation(job)
    if error is not None:
        job.last_error = error
    job.lease_token = None
    job.lease_expires_at = None
    job.available_at = now + timedelta(seconds=retry_in_seconds)
    if job.attempts == 0:
        job.started_at = None
    await session.flush()


async def fail_studio_load(
    session: AsyncSession,
    job: JobSubmission,
    *,
    error: str,
    failure_retryable: bool,
) -> None:
    """Fail a PENDING job whose Studio load will never complete (423); no
    lease exists yet, so `attempts` is untouched."""
    job.status = RunStatus.FAILED
    # The endpoint controls the model label and the error text, and /runs
    # shows last_error to non-owners (430 security review).
    job.last_error = scrub(error)[:_MAX_STUDIO_ERROR_LENGTH]
    job.failure_stage, job.failure_reason, job.failure_retryable = _failure_metadata(
        job,
        stage="agent",
        reason="studio_load_failed",
        retryable=failure_retryable,
    )
    job.finished_at = datetime.now(UTC)
    await session.flush()


async def fail_unstarted_launch(
    session: AsyncSession,
    job: JobSubmission,
    *,
    error: str,
    failure_reason: str = "prelaunch_cleanup",
    failure_retryable: bool = True,
    failure_stage: str = "agent",
) -> None:
    """Fail cleanup-exhausted prelaunch work without charging an attempt."""

    _require_lease(job)
    if job.attempts <= 0:
        raise RuntimeError("claimed launch has no attempt to restore")
    job.attempts -= 1
    job.status = RunStatus.FAILED
    job.last_error = error
    job.failure_stage, job.failure_reason, job.failure_retryable = _failure_metadata(
        job,
        stage=failure_stage,
        reason=failure_reason,
        retryable=failure_retryable,
    )
    job.finished_at = datetime.now(UTC)
    job.lease_token = None
    job.lease_expires_at = None
    if job.attempts == 0:
        job.started_at = None
    await session.flush()


async def nack(
    session: AsyncSession,
    job: JobSubmission,
    *,
    error: str | None = None,
    retry_in_seconds: int = 0,
    failure_reason: str = "runner_transport",
    failure_retryable: bool = True,
    failure_stage: str = "agent",
) -> None:
    """Return work to the queue, or fail it once attempts are exhausted."""
    _require_lease(job)
    now = datetime.now(UTC)
    job.last_error = error
    job.lease_token = None
    job.lease_expires_at = None
    if job.is_exhausted:
        job.status = RunStatus.FAILED
        job.failure_stage, job.failure_reason, job.failure_retryable = (
            _failure_metadata(
                job,
                stage=failure_stage,
                reason=failure_reason,
                retryable=failure_retryable,
            )
        )
        job.finished_at = now
    else:
        job.status = RunStatus.PENDING
        job.available_at = now + timedelta(seconds=retry_in_seconds)
        _drop_lane_reservation(job)
    await session.flush()


async def park_terminalization(
    session: AsyncSession,
    job: JobSubmission,
    *,
    error: str,
) -> None:
    """Release completed work after a non-retryable bookkeeping fault."""
    _require_lease(job)
    job.terminalization_attempts += 1
    job.last_error = error
    job.lease_token = None
    job.lease_expires_at = None
    await session.flush()


async def adopt_running(
    session: AsyncSession,
    *,
    kinds: list[str] | None = None,
    environments: Sequence[str] | None = None,
    exclude_job_ids: set[UUID] | None = None,
) -> list[JobSubmission]:
    """Jobs that were running when we last stopped, and have a live handle.

    This is the restart path, and it is why `external_ref` is persisted at
    launch. `harbor run` was started in its own session (`start_new_session`),
    so it outlived us; the process is still going and its results are still
    landing on disk. Re-queueing those jobs would start a *second* Harbor
    process against the same output directory. Adopting them instead means a
    deploy costs a poll interval, not a duplicated 5,000-trial run.
    """
    conditions = [
        JobSubmission.status == RunStatus.RUNNING,
        JobSubmission.external_ref.is_not(None),
        JobSubmission.terminal_status.is_(None),
        # Every requested cancellation belongs exclusively to the dedicated
        # lane before external IO. A second worker may SKIP LOCKED there and
        # otherwise observe the old committed version here, issuing a
        # concurrent runner.cancel even before cancellation_started_at commits.
        JobSubmission.cancel_requested_at.is_(None),
    ]
    if kinds:
        conditions.append(JobSubmission.kind.in_(kinds))
    if environments is not None:
        conditions.append(JobSubmission.environment.in_(list(environments)))
    if exclude_job_ids:
        conditions.append(JobSubmission.job_id.not_in(exclude_job_ids))
    rows = await session.scalars(
        sa.select(JobSubmission)
        .where(sa.and_(*conditions))
        .order_by(JobSubmission.started_at.asc())
    )
    return list(rows)


async def running_count(
    session: AsyncSession,
    *,
    kinds: list[str] | None = None,
    environments: Sequence[str] | None = None,
) -> int:
    """Count launched and capacity-reserved RUNNING rows.

    A reservation has no external handle yet, deliberately: workers commit it
    under the short capacity lock before materialising or invoking the runner.
    Counting only adoptable rows would let another worker oversubscribe during
    that window.
    """
    conditions = [
        JobSubmission.status == RunStatus.RUNNING,
        JobSubmission.terminal_status.is_(None),
    ]
    if kinds:
        conditions.append(JobSubmission.kind.in_(kinds))
    if environments is not None:
        conditions.append(JobSubmission.environment.in_(list(environments)))
    return int(
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(JobSubmission)
            .where(sa.and_(*conditions))
        )
        or 0
    )


async def quota_waiting_count(
    session: AsyncSession,
    *,
    kinds: list[str] | None = None,
    environments: Sequence[str] | None = None,
) -> int:
    """RUNNING rows holding no Batch job while globally quota-paced (fr39K):
    they wait on the project cap, not on a lane slot."""
    handle = sa.cast(JobSubmission.external_ref, JSONB)
    # fsSLK: the live phase's record carries the wait -- grader after the agent.
    live = sa.type_coerce(
        sa.case(
            (handle["phase"].astext == "grader", handle["grader"]),
            else_=handle["agent"],
        ),
        JSONB,
    )
    conditions = [
        JobSubmission.status == RunStatus.RUNNING,
        JobSubmission.terminal_status.is_(None),
        JobSubmission.external_ref.is_not(None),
        live["job_name"].astext.is_(None),
        live["quota_held_at"].astext.is_not(None),
    ]
    if kinds:
        conditions.append(JobSubmission.kind.in_(kinds))
    if environments is not None:
        conditions.append(JobSubmission.environment.in_(list(environments)))
    return int(
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(JobSubmission)
            .where(sa.and_(*conditions))
        )
        or 0
    )


async def get(session: AsyncSession, job_id: UUID) -> JobSubmission | None:
    """Read a job's current state -- the status half of submit/status/resume."""
    return await session.get(JobSubmission, job_id)


async def pending_count(
    session: AsyncSession,
    *,
    kinds: list[str] | None = None,
    environments: Sequence[str] | None = None,
) -> int:
    conditions = [
        JobSubmission.status == RunStatus.PENDING,
        JobSubmission.cancel_requested_at.is_(None),
    ]
    if kinds:
        conditions.append(JobSubmission.kind.in_(kinds))
    if environments is not None:
        conditions.append(JobSubmission.environment.in_(list(environments)))
    return (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(JobSubmission)
            .where(sa.and_(*conditions))
        )
    ) or 0


def _require_lease(job: JobSubmission) -> None:
    if job.lease_token is None:
        raise StaleLease(
            f"job {job.job_id} holds no lease; another worker has taken it over"
        )


async def task_org(session: AsyncSession, job: JobSubmission) -> str | None:
    """The dataset org of a job's task: selects the baked template (121)."""
    if job.task_id is None:
        return None
    return await session.scalar(sa.select(Task.org).where(Task.task_id == job.task_id))


async def run_group_vm_count(session: AsyncSession, group_id: UUID) -> int:
    """Distinct current sibling jobs still needing a VM (pending or running); finished
    siblings no longer count against headroom (Devin r11). Never below one."""
    count = await session.scalar(
        sa.select(sa.func.count(sa.distinct(RunGroupAttemptCurrentExecution.job_id)))
        .select_from(RunGroupAttemptCurrentExecution)
        .join(
            RunGroupAttemptSlot,
            RunGroupAttemptSlot.slot_id == RunGroupAttemptCurrentExecution.slot_id,
        )
        .join(
            JobSubmission,
            JobSubmission.job_id == RunGroupAttemptCurrentExecution.job_id,
        )
        .where(
            RunGroupAttemptSlot.group_id == group_id,
            JobSubmission.status.in_([RunStatus.PENDING, RunStatus.RUNNING]),
            JobSubmission.cancel_requested_at.is_(None),
        )
    )
    return max(1, int(count or 0))


async def run_group_membership(
    session: AsyncSession, job_id: UUID
) -> tuple[UUID, int] | None:
    """`(group_id, distinct current sibling jobs)` for a run-group child, else None.

    Distinct jobs, not slots: headroom sizes VMs, and one job can own several."""
    group_id = await session.scalar(
        sa.select(RunGroupAttemptExecution.group_id)
        .where(RunGroupAttemptExecution.job_id == job_id)
        .distinct()
    )
    if group_id is None:
        return None
    return group_id, await run_group_vm_count(session, group_id)


class PlacementDecision(NamedTuple):
    candidate_index: int
    region: str
    #: The shape the group's headroom was sized on; every sibling submits it.
    machine_type: str | None
    #: `{metric, headroom, limit, wave_size, group_size}` on a partial fit, null on
    #: a full fit (180); `headroom`/`limit` use `metric`'s unit (fobSq).
    quota_paced: dict[str, Any] | None


def _quota_paced_columns(quota_paced: dict[str, Any] | None) -> dict[str, Any]:
    """The dict shape as the five typed columns it's stored in (180): category
    B has no JSONB, and every field here is read individually."""
    if quota_paced is None:
        return {
            "quota_paced_metric": None,
            "quota_paced_headroom": None,
            "quota_paced_limit": None,
            "quota_paced_wave_size": None,
            "quota_paced_group_size": None,
        }
    return {
        "quota_paced_metric": quota_paced["metric"],
        "quota_paced_headroom": quota_paced["headroom"],
        "quota_paced_limit": quota_paced["limit"],
        "quota_paced_wave_size": quota_paced["wave_size"],
        "quota_paced_group_size": quota_paced["group_size"],
    }


def _quota_paced_from_columns(
    metric: str | None,
    headroom: float | None,
    limit: float | None,
    wave_size: int | None,
    group_size: int | None,
) -> dict[str, Any] | None:
    """The five typed columns reassembled into the dict shape callers use."""
    if group_size is None:
        return None
    return {
        "metric": metric,
        "headroom": headroom,
        "limit": limit,
        "wave_size": wave_size,
        "group_size": group_size,
    }


async def placement_decision(
    session: AsyncSession, group_id: UUID, *, for_update: bool = True
) -> PlacementDecision | None:
    """The group's current decision (locked `FOR UPDATE` by default), or None."""
    query = sa.select(
        RunGroupPlacementDecision.candidate_index,
        RunGroupPlacementDecision.region,
        RunGroupPlacementDecision.machine_type,
        RunGroupPlacementDecision.quota_paced_metric,
        RunGroupPlacementDecision.quota_paced_headroom,
        RunGroupPlacementDecision.quota_paced_limit,
        RunGroupPlacementDecision.quota_paced_wave_size,
        RunGroupPlacementDecision.quota_paced_group_size,
    ).where(RunGroupPlacementDecision.group_id == group_id)
    if for_update:
        query = query.with_for_update()
    row = (await session.execute(query)).first()
    if row is None:
        return None
    return PlacementDecision(
        int(row[0]), str(row[1]), row[2], _quota_paced_from_columns(*row[3:])
    )


async def realign_placement_decision(
    session: AsyncSession, *, group_id: UUID, candidate_index: int
) -> None:
    """Point the decision at the index its region now holds (Devin r11)."""
    await session.execute(
        sa.update(RunGroupPlacementDecision)
        .where(RunGroupPlacementDecision.group_id == group_id)
        .values(candidate_index=candidate_index)
    )


async def seed_placement_decision(
    session: AsyncSession,
    *,
    group_id: UUID,
    candidate_index: int,
    region: str,
    zone: str | None,
    machine_type: str | None = None,
    quota_paced: dict[str, Any] | None = None,
) -> PlacementDecision:
    """Create the group's decision if absent and read it under `FOR UPDATE`; the
    winner's row comes back, not the caller's proposal (Macroscope r3).

    No decider and no `run_groups` lock: either FK lock deadlocks `cancel_run_group`."""
    await session.execute(
        pg_insert(RunGroupPlacementDecision)
        .values(
            group_id=group_id,
            candidate_index=candidate_index,
            region=region,
            zone=zone,
            machine_type=machine_type,
            **_quota_paced_columns(quota_paced),
        )
        .on_conflict_do_nothing(index_elements=["group_id"])
    )
    decided = await placement_decision(session, group_id)
    assert decided is not None
    return decided


async def advance_placement_decision(
    session: AsyncSession,
    *,
    group_id: UUID,
    candidate_index: int,
    region: str,
    zone: str | None,
    decided_by_job_id: UUID,
    machine_type: str | None = None,
    quota_paced: dict[str, Any] | None = None,
) -> bool:
    """Move the group forward only; a stale or older report changes nothing (R4)."""
    moved = await session.scalar(
        sa.update(RunGroupPlacementDecision)
        .where(
            RunGroupPlacementDecision.group_id == group_id,
            RunGroupPlacementDecision.candidate_index < candidate_index,
        )
        .values(
            candidate_index=candidate_index,
            region=region,
            zone=zone,
            decided_by_job_id=decided_by_job_id,
            machine_type=machine_type,
            decided_at=sa.func.now(),
            **_quota_paced_columns(quota_paced),
        )
        .returning(RunGroupPlacementDecision.group_id)
    )
    return moved is not None


async def update_placement_pacing(
    session: AsyncSession,
    *,
    group_id: UUID,
    candidate_index: int,
    quota_paced: dict[str, Any] | None,
    machine_type: str | None = None,
) -> bool:
    """Refresh pacing (and, when given, the shape: fo7jA) at the current
    candidate without moving the decision (180); guarded on the index last seen."""
    values: dict[str, Any] = dict(_quota_paced_columns(quota_paced))
    if machine_type is not None:
        values["machine_type"] = machine_type
    updated = await session.scalar(
        sa.update(RunGroupPlacementDecision)
        .where(
            RunGroupPlacementDecision.group_id == group_id,
            RunGroupPlacementDecision.candidate_index == candidate_index,
        )
        .values(**values)
        .returning(RunGroupPlacementDecision.group_id)
    )
    return updated is not None

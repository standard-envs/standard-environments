"""The job table's transitions, in Postgres (SPEC 8.7 item 1).

A lab's 5,000-trial job has to survive a deploy, so the row is durable; a
Temporal `JobWorkflow` per row drives it, and these functions are the only
writes that move a row between states.

* **The row is the record.** The API reads it, and the workflow re-derives its
  next step from it, so a restarted workflow resumes where the row says.
* **Admission is a claim.** `claim` flips a waiting row to RUNNING under the
  dispatcher's advisory lock; RUNNING rows are the capacity reservations.
* **Writes are fenced on the owning run.** `require_run` refuses a write from a
  workflow run the row no longer names, which is what a lease token used to do.

`FOR NO KEY UPDATE SKIP LOCKED` keeps admission safe with several dispatch passes
in flight. At-least-once, not exactly-once: ingestion is idempotent (`ingest.py`).
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import fields
from datetime import UTC, datetime, timedelta
from typing import Any, NamedTuple
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    Campaign,
    GcpZoneStockout,
    JobCredential,
    JobEnv,
    JobLaunchNeed,
    JobSubmission,
    RunGroup,
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptExecution,
    RunGroupAttemptSlot,
    RunGroupPlacementDecision,
)
from ge_api.services.job_env import build_job_env
from ge_api.services.jobs import publish_org
from ge_api.services.zone_stockouts import (
    recent_zone_stockouts as recent_zone_stockouts,
)
from ge_core.gcp_batch.shape import LaunchNeed
from ge_core.harbor.lane_reservation import LANE_RESERVATION_KEY
from ge_core.lanes import RUNNER_IMAGE_LANES
from ge_core.models.credential import CredentialRole
from ge_core.models.job_env import refused_job_env_selector_names
from ge_core.ports.runner import RunStatus
from ge_core.scrubber import scrub
from ge_worker.runner_policy import RUNNER_IMAGE_POLICY_KEY

DEFAULT_KIND = "harbor_run"


def runner_policy_selector() -> Any:
    """Use the worker-recorded phase namespace or the historical lane key."""
    return sa.func.coalesce(
        JobSubmission.harbor_job_config[RUNNER_IMAGE_POLICY_KEY].as_string(),
        JobSubmission.environment,
    )


def _pledged_to_a_filling_campaign() -> sa.Exists:
    """Whether a row's run group pledged it to a campaign that has not filled yet."""
    return sa.exists().where(
        RunGroupAttemptExecution.job_id == JobSubmission.job_id,
        RunGroup.group_id == RunGroupAttemptExecution.group_id,
        Campaign.campaign_id == RunGroup.campaign_id,
        # Review finding shown invalid: a starter's jobs never commit while it is
        # `starting`; start_campaign flips it to `filling` in the launch's own commit.
        Campaign.status == "filling",
    )


def _held_by_a_paused_group() -> sa.Exists:
    """Whether a row belongs to a run group that is paused."""
    return sa.exists().where(
        RunGroupAttemptExecution.job_id == JobSubmission.job_id,
        RunGroup.group_id == RunGroupAttemptExecution.group_id,
        RunGroup.paused_at.is_not(None),
    )


def held_from_admission() -> sa.ColumnElement[bool]:
    """A filling campaign's pledge or a paused group's job: no claim takes it and no
    runner-identity change re-prepares it until the release's dispatcher pass."""
    return sa.or_(_pledged_to_a_filling_campaign(), _held_by_a_paused_group())


async def held_by_a_paused_group(session: AsyncSession, job_id: UUID) -> bool:
    """A fresh read of whether this job's run group is paused right now."""
    held = await session.scalar(
        sa.select(JobSubmission.job_id).where(
            JobSubmission.job_id == job_id, _held_by_a_paused_group()
        )
    )
    return held is not None


def claim_readiness_conditions(
    now: datetime,
    deployment: str | None = None,
    runner_requests: Mapping[str, str] | None = None,
) -> list[Any]:
    """Base readiness before any kind/environment/lane filter (415 finding 5):
    shared with studio_admission so a job awaiting its image build is never
    charged against a lane it cannot actually claim yet."""
    conditions = [
        JobSubmission.status == RunStatus.PENDING,
        JobSubmission.available_at <= now,
        JobSubmission.cancel_requested_at.is_(None),
        JobSubmission.terminal_status.is_(None),
        # Only a row whose workflow is waiting for capacity may be admitted.
        JobSubmission.workflow_run_id.is_not(None),
        JobSubmission.wait_reason.in_(ADMISSIBLE_WAIT_REASONS),
        # A pledge waits here, prepared, until its campaign's last task is pledged,
        # and a paused group's rows wait here, unclaimed, until its resume.
        # Review finding declined: no filling deadline or pledge cap, by the owner's
        # call; the starter or an admin cancels a stalled campaign, and held jobs wait
        # as jobs under a run group's concurrency cap already do.
        ~held_from_admission(),
        sa.or_(
            JobSubmission.environment.not_in(RUNNER_IMAGE_LANES),
            sa.and_(
                JobSubmission.runner_image_workflow_id.is_not(None),
                JobSubmission.runner_image_digest.is_not(None),
                JobSubmission.runner_image_started_at.is_(None),
                JobSubmission.runner_image_error.is_(None),
            ),
        ),
    ]
    if runner_requests is not None:
        conditions.append(
            sa.or_(
                JobSubmission.environment.not_in(RUNNER_IMAGE_LANES),
                *[
                    sa.and_(
                        runner_policy_selector() == environment,
                        JobSubmission.runner_image_workflow_id == workflow_id,
                    )
                    for environment, workflow_id in runner_requests.items()
                ],
            )
        )
    if deployment is not None:
        conditions.append(JobSubmission.deployment == deployment)
    return conditions


def runner_preparation_complete(job: JobSubmission) -> bool:
    """Whether this row completed a preparation boundary without an active hold."""
    return (
        job.runner_image_workflow_id is not None
        and job.runner_image_digest is not None
        and job.runner_image_started_at is None
        and job.runner_image_error is None
    )


#: `wait_reason` values of a PENDING row waiting on admission alone.
ADMISSIBLE_WAIT_REASONS = ("capacity", "studio_lane", "group_concurrency")


def job_id_filter(ids: Collection[UUID], *, exclude: bool = False) -> Any:
    """Bind many job IDs as one PostgreSQL array, including an empty set."""
    values = sa.bindparam(None, list(ids), type_=ARRAY(sa.Uuid()))
    return (
        JobSubmission.job_id != sa.all_(values)
        if exclude
        else JobSubmission.job_id == sa.any_(values)
    )


class StaleRun(RuntimeError):
    """The row now belongs to another workflow run than the one acting on it;
    raised, since ignoring it shows up later as duplicated work."""


def require_run(job: JobSubmission, run_id: str | None) -> None:
    """Fence a write on the workflow run that owns the row."""
    if run_id is None or job.workflow_run_id != run_id:
        raise StaleRun(f"job {job.job_id} is not owned by workflow run {run_id}")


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
    job_ids: Sequence[UUID] | None = None,
    exclude_job_ids: Sequence[UUID] | None = None,
    deployment: str | None = None,
    runner_requests: Mapping[str, str] | None = None,
) -> JobSubmission | None:
    """Admit the next job waiting for capacity, or None.

    Oldest-available first, so a job that has been waiting cannot be starved by
    a steady arrival of new ones. `environments` names the execution lanes this
    worker serves; a job for another lane is left for the worker that has it.
    `exclude_job_ids` skips jobs waiting on a Studio lane (415), left PENDING
    for the next tick.
    """
    while True:
        now = datetime.now(UTC)
        conditions = claim_readiness_conditions(now, deployment, runner_requests)
        if kinds:
            conditions.append(JobSubmission.kind.in_(kinds))
        if environments is not None:
            conditions.append(JobSubmission.environment.in_(list(environments)))
        if job_ids is not None:
            if not job_ids:
                return None
            conditions.append(job_id_filter(job_ids))
        if exclude_job_ids:
            conditions.append(job_id_filter(exclude_job_ids, exclude=True))

        candidate = await session.scalar(
            sa.select(JobSubmission)
            .where(sa.and_(*conditions))
            .order_by(
                JobSubmission.available_at.asc(), JobSubmission.submitted_at.asc()
            )
            .limit(1)
            # SKIP LOCKED: another worker mid-claim on this row means take the next
            # one, not wait. Without it, N workers serialize on the queue head.
            .with_for_update(key_share=True, skip_locked=True)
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
            candidate.failure_reason = "environment_configuration"
            candidate.failure_retryable = False
            candidate.last_error = (
                "job environment refused before launch; unsupported selector "
                f"name(s): {', '.join(refused)}"
            )
            await session.flush()
            # Do not let one legacy row block the next valid queued job during
            # this worker tick.
            continue

        candidate.status = RunStatus.RUNNING
        candidate.wait_reason = None
        candidate.attempts += 1
        candidate.started_at = candidate.started_at or now
        await session.flush()
        return candidate


def _drop_lane_reservation(job: JobSubmission) -> None:
    """A stamp is one tick's admission, not a durable request, so every path
    back to PENDING clears it (433 r2, CodeRabbit)."""
    if LANE_RESERVATION_KEY in job.harbor_job_config:
        job.harbor_job_config = {
            key: value
            for key, value in job.harbor_job_config.items()
            if key != LANE_RESERVATION_KEY
        }


def requeue_interrupted_launch(job: JobSubmission) -> None:
    """Return a reservation whose launch never recorded a handle to the queue."""
    job.status = RunStatus.PENDING
    _drop_lane_reservation(job)
    job.available_at = datetime.now(UTC)
    job.last_error = "launch interrupted; returned to the queue"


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


async def ack(
    session: AsyncSession,
    job: JobSubmission,
    *,
    status: RunStatus = RunStatus.SUCCEEDED,
) -> None:
    """Mark work complete."""
    job.status = status
    job.finished_at = datetime.now(UTC)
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

    if job.attempts <= 0:
        raise RuntimeError("claimed launch has no attempt to restore")
    now = datetime.now(UTC)
    job.attempts -= 1
    job.status = RunStatus.PENDING
    _drop_lane_reservation(job)
    if error is not None:
        job.last_error = error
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


async def fail_pending(
    session: AsyncSession,
    job: JobSubmission,
    *,
    error: str,
    failure_reason: str,
    failure_retryable: bool,
    failure_stage: str = "agent",
) -> None:
    """Fail a PENDING job before admission; no attempt was charged, so none moves.
    Its hold stays, so a replacement (`pending_publish_hold`) is held too."""
    job.status = RunStatus.FAILED
    job.last_error = error
    job.failure_stage, job.failure_reason, job.failure_retryable = _failure_metadata(
        job,
        stage=failure_stage,
        reason=failure_reason,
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
    now = datetime.now(UTC)
    job.last_error = error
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


async def running_count(
    session: AsyncSession,
    *,
    kinds: list[str] | None = None,
    environments: Sequence[str] | None = None,
    deployment: str | None = None,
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
    if deployment is not None:
        conditions.append(JobSubmission.deployment == deployment)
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
    include_runner_preparation: bool = False,
    job_ids: Sequence[UUID] | None = None,
) -> int:
    """Count no-VM quota waits, optionally including runner preparation holds."""
    handle = sa.cast(JobSubmission.external_ref, JSONB)
    # fsSLK: the live phase's record carries the wait -- grader after the agent.
    live = sa.type_coerce(
        sa.case(
            (handle["phase"].astext == "grader", handle["grader"]),
            else_=handle["agent"],
        ),
        JSONB,
    )
    held: sa.ColumnElement[bool] = live["quota_held_at"].astext.is_not(None)
    if include_runner_preparation:
        held = sa.and_(
            live["runner_preparation_slot_acquired_at"].astext.is_(None),
            live["reservation"].astext.is_(None),
            sa.or_(
                live["reservation_state"].astext.is_(None),
                live["reservation_state"].astext == "released",
            ),
            sa.or_(held, live["runner_preparation_held_at"].astext.is_not(None)),
        )
    conditions = [
        JobSubmission.status == RunStatus.RUNNING,
        JobSubmission.terminal_status.is_(None),
        JobSubmission.external_ref.is_not(None),
        live["job_name"].astext.is_(None),
        held,
    ]
    if kinds:
        conditions.append(JobSubmission.kind.in_(kinds))
    if environments is not None:
        conditions.append(JobSubmission.environment.in_(list(environments)))
    if job_ids is not None:
        conditions.append(JobSubmission.job_id.in_(job_ids))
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


async def task_org(session: AsyncSession, job: JobSubmission) -> str | None:
    """The dataset org of a job's task: selects the baked template (121). A gate or
    draft job has no task_id; `publish_org` reads the org from its gate or draft run."""
    return await publish_org(session, job)


async def run_group_vm_count(session: AsyncSession, group_id: UUID) -> int:
    """Distinct current sibling jobs still needing a VM (pending or running); finished
    siblings no longer count against headroom (Devin r11). Never below one."""
    count = await session.scalar(
        _siblings_needing_vms(
            group_id,
            sa.func.count(sa.distinct(RunGroupAttemptCurrentExecution.job_id)),
        )
    )
    return max(1, int(count or 0))


def _siblings_needing_vms(group_id: UUID, *columns: Any) -> sa.Select[Any]:
    """*columns* over a group's current sibling jobs still needing a VM: pending or
    running, and not cancelled."""
    return (
        sa.select(*columns)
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


#: A need's kept fields: trials per VM are read from the job's row at each pick,
#: since a claim's lane reservation can still lower them after the need is kept.
KEPT_NEED_FIELDS = tuple(f.name for f in fields(LaunchNeed) if f.name != "at_once")


async def run_group_launch_needs(
    session: AsyncSession, group_id: UUID
) -> tuple[int, list[tuple[LaunchNeed, Any, int]]]:
    """How many siblings `run_group_vm_count` counts have no need kept yet, and the
    rest as one row per kept need and current lane stamp, with its sibling count."""
    kept = [getattr(JobLaunchNeed, name) for name in KEPT_NEED_FIELDS]
    # Unkept siblings group as one row, whatever their stamps; grouping by the label
    # keeps the stamp's bound key out of a second copy of the expression.
    stamp = sa.type_coerce(
        sa.case(
            (JobLaunchNeed.job_id.is_(None), sa.null()),
            else_=JobSubmission.harbor_job_config[LANE_RESERVATION_KEY],
        ),
        JSONB,
    ).label("lane_stamp")
    rows = await session.execute(
        _siblings_needing_vms(
            group_id,
            *kept,
            stamp,
            sa.func.count(sa.distinct(RunGroupAttemptCurrentExecution.job_id)).label(
                "siblings"
            ),
        )
        .outerjoin(
            JobLaunchNeed,
            JobLaunchNeed.job_id == RunGroupAttemptCurrentExecution.job_id,
        )
        .group_by(*kept, sa.literal_column("lane_stamp"))
    )
    unkept, shapes = 0, []
    for row in rows:
        if row.boot_disk_gb is None:
            unkept += row.siblings
            continue
        need = LaunchNeed(**{name: getattr(row, name) for name in KEPT_NEED_FIELDS})
        shapes.append((need, row.lane_stamp, row.siblings))
    return unkept, shapes


async def run_group_unnoted_launches(
    session: AsyncSession, group_id: UUID
) -> list[tuple[UUID, LaunchNeed, Any]]:
    """Each launched sibling whose kept need names no floor and no type it launched on,
    with that need and its current lane stamp; none once every launch is noted."""
    kept = [getattr(JobLaunchNeed, name) for name in KEPT_NEED_FIELDS]
    stamp = sa.type_coerce(JobSubmission.harbor_job_config[LANE_RESERVATION_KEY], JSONB)
    rows = await session.execute(
        _siblings_needing_vms(
            group_id, JobLaunchNeed.job_id, *kept, stamp.label("lane_stamp")
        )
        .join(
            JobLaunchNeed,
            JobLaunchNeed.job_id == RunGroupAttemptCurrentExecution.job_id,
        )
        .where(
            JobLaunchNeed.submitted_on.is_(None),
            JobLaunchNeed.floor.is_(None),
            JobSubmission.external_ref.is_not(None),
        )
        # A child has a row per slot (one per target and sample). Every column is the
        # child's, so DISTINCT leaves one row per child.
        .distinct()
    )
    return [
        (
            row.job_id,
            LaunchNeed(**{name: getattr(row, name) for name in KEPT_NEED_FIELDS}),
            row.lane_stamp,
        )
        for row in rows
    ]


async def record_launch_needs(
    session: AsyncSession, needs: Mapping[UUID, LaunchNeed]
) -> None:
    """Store each job's derived need, keeping any already stored; rows are sorted by
    `job_id` so concurrent idempotent inserts cannot deadlock."""
    if not needs:
        return
    kept = [
        {
            "job_id": job,
            **{name: getattr(needs[job], name) for name in KEPT_NEED_FIELDS},
        }
        for job in sorted(needs)
    ]
    await session.execute(
        pg_insert(JobLaunchNeed)
        .values(kept)
        .on_conflict_do_nothing(index_elements=["job_id"])
    )


async def record_submitted_on(
    session: AsyncSession, job_id: UUID, machine_type: str
) -> None:
    """Note the group's type *job_id* launched on, in a conditional write that changes
    its kept need only when the type differs; a job with none kept changes nothing."""
    await session.execute(
        sa.update(JobLaunchNeed)
        .where(
            JobLaunchNeed.job_id == job_id,
            JobLaunchNeed.submitted_on.is_distinct_from(machine_type),
        )
        .values(submitted_on=machine_type)
    )


async def run_group_membership(
    session: AsyncSession, job_id: UUID
) -> tuple[UUID, int] | None:
    """`(group_id, distinct current sibling jobs)` for a run-group child, else None.

    Distinct jobs, not slots: headroom sizes VMs, and one job can own several."""
    group_id = await run_group_id(session, job_id)
    if group_id is None:
        return None
    return group_id, await run_group_vm_count(session, group_id)


async def run_group_id(session: AsyncSession, job_id: UUID) -> UUID | None:
    """The run group *job_id* is a child of, or None for a solo job."""
    return await session.scalar(
        sa.select(RunGroupAttemptExecution.group_id)
        .where(RunGroupAttemptExecution.job_id == job_id)
        .distinct()
    )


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


async def move_placement_decision(
    session: AsyncSession,
    *,
    group_id: UUID,
    expected_index: int,
    candidate_index: int,
    region: str,
    zone: str | None,
    decided_by_job_id: UUID,
    machine_type: str | None = None,
    quota_paced: dict[str, Any] | None = None,
) -> bool:
    """Move the group to any candidate, only from `expected_index`: a report
    read against an older decision changes nothing (compare-and-swap)."""
    moved = await session.scalar(
        sa.update(RunGroupPlacementDecision)
        .where(
            RunGroupPlacementDecision.group_id == group_id,
            RunGroupPlacementDecision.candidate_index == expected_index,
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


async def record_zone_stockout(
    session: AsyncSession,
    *,
    zone: str,
    machine_type: str,
    reason_code: str,
    job_id: UUID | None,
) -> None:
    """The newest failed insert for this zone and shape, on the database clock."""
    await session.execute(
        pg_insert(GcpZoneStockout)
        .values(
            zone=zone,
            machine_type=machine_type,
            reason_code=reason_code,
            observed_by_job_id=job_id,
        )
        .on_conflict_do_update(
            index_elements=["zone", "machine_type"],
            set_={
                "observed_at": sa.func.now(),
                "reason_code": reason_code,
                "observed_by_job_id": job_id,
            },
        )
    )


async def clear_zone_stockout(
    session: AsyncSession, *, zone: str, machine_type: str
) -> None:
    """A hold in this zone for this shape is newer evidence than any mark."""
    await session.execute(
        sa.delete(GcpZoneStockout).where(
            GcpZoneStockout.zone == zone, GcpZoneStockout.machine_type == machine_type
        )
    )

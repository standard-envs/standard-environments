"""Leased, bounded background preparation of task and completed trial displays."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.tables import (
    DisplayProjectionJob,
    JobSubmission,
    Task,
    TaskDisplayProjection,
    Trial,
    TrialDisplayProjection,
)
from ge_api.services.actor_metrics import (
    current_actor_trials,
    trials_with_actor_rows,
)
from ge_api.services.run_outputs import LaneOutputStorage
from ge_api.services.task_display import (
    PROJECTOR_VERSION as TASK_PROJECTOR_VERSION,
)
from ge_api.services.task_display import (
    store_task_display,
    task_source_revision,
)
from ge_api.services.task_workspace import _produce_projection
from ge_api.services.trace_metrics import finished_trial
from ge_api.services.trial_artifacts import trial_is_team, trials_with_team_members
from ge_api.services.trial_display import (
    DEFAULT_ARTIFACT,
    MAX_PREPARATION_ATTEMPTS,
    SCRUB_VERSION,
    TERMINAL_RUN_STATUSES,
    display_revision,
    enqueue_display,
    save_trial_display,
    source_revision,
)
from ge_api.services.trial_display import (
    PROJECTOR_VERSION as TRIAL_PROJECTOR_VERSION,
)
from ge_api.services.worker_wakes import wait_for_change, worker_wakes
from ge_cli_core.team import TEAM_HARNESS
from ge_core.harbor.team_evidence import step_records
from ge_core.ports.secrets import SecretStore
from ge_core.ports.storage import ObjectStorage

logger = logging.getLogger(__name__)
LEASE_SECONDS = 300
MAX_ATTEMPTS = MAX_PREPARATION_ATTEMPTS
DISPLAY_QUEUE_SUBJECT = "queue:display-preparation"


async def backfill_display_jobs(
    session: AsyncSession,
    *,
    after: UUID | None = None,
    limit: int = 100,
    kind: str = "task",
) -> tuple[int, UUID | None]:
    """Enqueue one resumable UUID-ordered page, skipping already current projections."""
    if kind == "task":
        query = sa.select(Task).where(Task.archive_digest.is_not(None))
        if after:
            query = query.where(Task.task_id > after)
        rows = list(await session.scalars(query.order_by(Task.task_id).limit(limit)))
        for row in rows:
            cached = await session.get(TaskDisplayProjection, row.task_id)
            if (
                not cached
                or cached.source_revision != task_source_revision(row)
                or cached.state != "ready"
            ):
                await enqueue_display(session, task_id=row.task_id, retry_failed=True)
        return len(rows), rows[-1].task_id if rows else None
    trial_query = (
        sa.select(Trial)
        .join(JobSubmission, Trial.job_id == JobSubmission.job_id)
        .where(
            sa.or_(
                Trial.finished_at.is_not(None),
                JobSubmission.status.in_(TERMINAL_RUN_STATUSES),
            ),
            JobSubmission.purged_at.is_(None),
        )
    )
    if after:
        trial_query = trial_query.where(Trial.trial_id > after)
    trials = list(
        await session.scalars(trial_query.order_by(Trial.trial_id).limit(limit))
    )
    with_members = await trials_with_team_members(session, [t.trial_id for t in trials])
    # As `actor_pass`: rows can outlive a trial's seats and steps, and are cleared then.
    saved = await trials_with_actor_rows(session, [t.trial_id for t in trials])
    # The revision and count of steps of each trial whose seats or steps have own rows.
    acting: dict[UUID, tuple[str, int]] = {}
    pending: list[UUID] = []
    for trial in trials:
        job = await session.get(JobSubmission, trial.job_id)
        cached_trial = await session.get(
            TrialDisplayProjection, (trial.trial_id, DEFAULT_ARTIFACT)
        )
        is_team = trial.agent_name == TEAM_HARNESS or trial.trial_id in with_members
        if job is None:
            continue
        source = source_revision(trial, job, is_team=is_team)
        steps = step_records(trial.harbor_payload)
        if steps or trial.trial_id in with_members | saved:
            acting[trial.trial_id] = source, len(steps)
        if (
            not cached_trial
            or cached_trial.source_revision != source
            or cached_trial.projector_version != TRIAL_PROJECTOR_VERSION
            or cached_trial.scrub_version != SCRUB_VERSION
            or cached_trial.state != "ready"
        ):
            pending.append(trial.trial_id)
    # Review finding (files that are gone are queued on every pass) shown invalid: only
    # `ge-ingest display-backfill` asks, by hand, and once for each page.
    if acting:
        measured = await current_actor_trials(session, acting)
        pending += [t for t in acting if t not in measured and t not in pending]
    for trial_id in pending:
        await enqueue_display(session, trial_id=trial_id, retry_failed=True)
    return len(trials), trials[-1].trial_id if trials else None


async def _record_failure(
    session: AsyncSession, task_id: UUID | None, trial_id: UUID | None
) -> None:
    """Publish a bounded failure state without overwriting a ready transcript."""
    if task_id:
        task = await session.get(Task, task_id)
        if task and task.archive_digest:
            await session.merge(
                TaskDisplayProjection(
                    task_id=task_id,
                    source_digest=task.digest,
                    archive_digest=task.archive_digest,
                    source_revision=task_source_revision(task),
                    projector_version=TASK_PROJECTOR_VERSION,
                    state="failed",
                    reason="preparation_failed",
                    document=None,
                )
            )
    elif trial_id:
        loaded = await finished_trial(session, trial_id, lock=True)
        if loaded:
            saved_rows = list(
                await session.scalars(
                    sa.select(TrialDisplayProjection).where(
                        TrialDisplayProjection.trial_id == trial_id,
                        TrialDisplayProjection.projector_version
                        == TRIAL_PROJECTOR_VERSION,
                        TrialDisplayProjection.scrub_version == SCRUB_VERSION,
                        sa.or_(
                            TrialDisplayProjection.state == "ready",
                            TrialDisplayProjection.metadata_document.is_not(None),
                        ),
                    )
                )
            )
            if saved_rows:
                for saved in saved_rows:
                    if saved.state != "ready" and saved.metadata_document is not None:
                        saved.state = "ready"
                        saved.reason = None
                return
            source = source_revision(
                *loaded, is_team=await trial_is_team(session, loaded[0])
            )
            await session.execute(
                sa.delete(TrialDisplayProjection).where(
                    TrialDisplayProjection.trial_id == trial_id
                )
            )
            session.add(
                TrialDisplayProjection(
                    trial_id=trial_id,
                    artifact_path=DEFAULT_ARTIFACT,
                    revision=display_revision(source, DEFAULT_ARTIFACT, "unavailable"),
                    source_revision=source,
                    projector_version=TRIAL_PROJECTOR_VERSION,
                    scrub_version=SCRUB_VERSION,
                    scrub_fingerprint="unavailable",
                    scrub_owner_id=loaded[1].submitted_by,
                    scrub_generation=0,
                    state="failed",
                    reason="preparation_failed",
                    metadata_document=None,
                    chunk_count=0,
                    total_bytes=0,
                )
            )


def _claimable(now: datetime | sa.ColumnElement[datetime]) -> sa.ColumnElement[bool]:
    """Requests due at *now* with attempts left or a lease left to recover."""
    return sa.and_(
        DisplayProjectionJob.available_at <= now,
        sa.or_(
            DisplayProjectionJob.attempts < MAX_ATTEMPTS,
            DisplayProjectionJob.lease_id.is_not(None),
        ),
    )


async def prepare_one_display(
    factory: async_sessionmaker[AsyncSession],
    storage: ObjectStorage,
    secrets: SecretStore,
    lane_outputs: LaneOutputStorage | None = None,
    original_storage: ObjectStorage | None = None,
) -> bool:
    """Lease one request and acknowledge only the generation actually prepared."""
    async with factory() as session:
        now = await session.scalar(sa.select(sa.func.clock_timestamp()))
        assert now is not None
        request = await session.scalar(
            sa.select(DisplayProjectionJob)
            .where(_claimable(now))
            .order_by(DisplayProjectionJob.available_at, DisplayProjectionJob.job_id)
            .with_for_update(skip_locked=True)
            .limit(1)
            .execution_options(populate_existing=True)
        )
        if request is None:
            return False
        job_id, task_id, trial_id, generation = (
            request.job_id,
            request.task_id,
            request.trial_id,
            request.generation,
        )
        exhausted = request.attempts >= MAX_ATTEMPTS
        lease = uuid4()
        request.lease_id = lease
        request.available_at = now + timedelta(seconds=LEASE_SECONDS)
        request.attempts += int(not exhausted)
        await session.commit()
    failed = False
    async with factory() as session:
        try:
            async with asyncio.timeout(LEASE_SECONDS - 30):
                if exhausted:
                    raise RuntimeError("display preparation retry budget exhausted")
                if task_id:
                    task = await session.get(Task, task_id)
                    if task and task.archive_digest:
                        revision = task_source_revision(task)
                        projection = await _produce_projection(
                            storage, task.archive_digest, task.digest
                        )
                        current = await session.get(
                            Task,
                            task_id,
                            populate_existing=True,
                            with_for_update={"read": True},
                        )
                        if current and revision == task_source_revision(current):
                            await store_task_display(session, current, projection)
                elif trial_id:
                    await save_trial_display(
                        session,
                        trial_id,
                        secrets,
                        storage=storage,
                        original_storage=original_storage,
                        lane_output_storage=lane_outputs,
                    )
                await session.commit()
        except Exception:  # noqa: BLE001 -- durable requests retain bounded retries
            logger.exception("display preparation failed for %s", job_id)
            await session.rollback()
            failed = True
            await _record_failure(session, task_id, trial_id)
            await session.commit()
    async with factory() as session:
        request = await session.get(
            DisplayProjectionJob, job_id, with_for_update=True, populate_existing=True
        )
        if request is None or request.lease_id != lease:
            return True
        now = await session.scalar(sa.select(sa.func.clock_timestamp()))
        assert now is not None
        if request.generation != generation:
            request.available_at = now
            request.attempts = 0
            request.lease_id = None
        elif failed:
            request.available_at = now + timedelta(seconds=2**request.attempts)
            request.error = "preparation_failed"
            request.lease_id = None
        else:
            await session.delete(request)
        await session.commit()
    return True


async def _next_display_delay(
    factory: async_sessionmaker[AsyncSession],
) -> float | None:
    """Read one earliest retry or lease deadline using the database's clock."""
    async with factory() as session:
        delay = await session.scalar(
            sa.select(
                sa.extract(
                    "epoch",
                    DisplayProjectionJob.available_at - sa.func.clock_timestamp(),
                )
            )
            .where(
                sa.or_(
                    DisplayProjectionJob.attempts < MAX_ATTEMPTS,
                    DisplayProjectionJob.lease_id.is_not(None),
                )
            )
            .order_by(DisplayProjectionJob.available_at, DisplayProjectionJob.job_id)
            # A locked due row needs failure backoff: a plain read spins at zero,
            # while SKIP LOCKED can sleep forever after an unchanged unlock.
            .with_for_update(nowait=True)
            .limit(1)
        )
    return max(0, float(delay)) if delay is not None else None


_wait_for_display_change = wait_for_change


async def run_display_preparation(
    factory: async_sessionmaker[AsyncSession],
    storage: ObjectStorage,
    secrets: SecretStore,
    stop: asyncio.Event,
    lane_outputs: LaneOutputStorage | None = None,
    original_storage: ObjectStorage | None = None,
) -> None:
    """Consume one request at a time; expired leases recover after process failure."""
    # Review: "the failure wait grows without bound" was shown invalid: the next
    # request's notice ends it and its pass serves every waiting request, a pass that
    # works resets it (Code rule 12), and production logs since 2026-10-28 show a
    # longest run of 4 failed passes.
    backoff = 1.0
    with worker_wakes.subscription([DISPLAY_QUEUE_SUBJECT]) as changed:
        while not stop.is_set():
            changed.clear()
            delay = None
            if worker_wakes.available:
                try:
                    if await prepare_one_display(
                        factory, storage, secrets, lane_outputs, original_storage
                    ):
                        backoff = 1.0
                        continue
                    delay = await _next_display_delay(factory)
                    backoff = 1.0
                except Exception:  # noqa: BLE001 -- retry a failed database operation
                    logger.exception("display preparation queue unavailable")
                    delay, backoff = backoff, backoff * 2
            await _wait_for_display_change(changed, stop, delay)

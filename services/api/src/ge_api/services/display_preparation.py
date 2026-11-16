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
from ge_api.services.display_scrub import DisplayScrubChanged, scrub_generation
from ge_api.services.run_outputs import LaneOutputStorage
from ge_api.services.task_display import (
    PROJECTOR_VERSION,
    store_task_display,
    task_source_revision,
)
from ge_api.services.task_workspace import _produce_projection
from ge_api.services.trace_metrics import finished_trial, source_revision
from ge_api.services.trial_display import (
    DEFAULT_ARTIFACT,
    SCRUB_VERSION,
    display_revision,
    enqueue_display,
    save_trial_display,
)
from ge_api.services.worker_wakes import LIVE_CHANNEL, wait_for_change, worker_wakes
from ge_core.ports.secrets import SecretStore
from ge_core.ports.storage import ObjectStorage

logger = logging.getLogger(__name__)
LEASE_SECONDS = 300
MAX_ATTEMPTS = 5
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
        .where(Trial.finished_at.is_not(None), JobSubmission.purged_at.is_(None))
    )
    if after:
        trial_query = trial_query.where(Trial.trial_id > after)
    trials = list(
        await session.scalars(trial_query.order_by(Trial.trial_id).limit(limit))
    )
    for trial in trials:
        job = await session.get(JobSubmission, trial.job_id)
        cached_trial = await session.get(
            TrialDisplayProjection, (trial.trial_id, DEFAULT_ARTIFACT)
        )
        if job and (
            not cached_trial
            or cached_trial.source_revision != source_revision(trial, job)
            or cached_trial.projector_version != PROJECTOR_VERSION
            or cached_trial.scrub_version != SCRUB_VERSION
            or cached_trial.scrub_owner_id != job.submitted_by
            or cached_trial.scrub_generation != await scrub_generation(session, job)
            or cached_trial.state != "ready"
        ):
            await enqueue_display(session, trial_id=trial.trial_id, retry_failed=True)
    return len(trials), trials[-1].trial_id if trials else None


async def _record_failure(
    session: AsyncSession, task_id: UUID | None, trial_id: UUID | None
) -> None:
    """Publish a bounded failure state, withholding all content after scrub failure."""
    if task_id:
        task = await session.get(Task, task_id)
        if task and task.archive_digest:
            await session.merge(
                TaskDisplayProjection(
                    task_id=task_id,
                    source_digest=task.digest,
                    archive_digest=task.archive_digest,
                    source_revision=task_source_revision(task),
                    projector_version=PROJECTOR_VERSION,
                    state="failed",
                    reason="preparation_failed",
                    document=None,
                )
            )
    elif trial_id:
        loaded = await finished_trial(session, trial_id, lock=True)
        if loaded:
            source = source_revision(*loaded)
            epoch = await scrub_generation(session, loaded[1], lock=True)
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
                    projector_version=PROJECTOR_VERSION,
                    scrub_version=SCRUB_VERSION,
                    scrub_fingerprint="unavailable",
                    scrub_owner_id=loaded[1].submitted_by,
                    scrub_generation=epoch,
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
    scrub_changed = False
    attempted_scrub: tuple[str | None, int] | None = None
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
                    loaded = await finished_trial(session, trial_id)
                    if loaded:
                        attempted_scrub = (
                            loaded[1].submitted_by,
                            await scrub_generation(session, loaded[1]),
                        )
                    await save_trial_display(
                        session,
                        trial_id,
                        secrets,
                        storage=storage,
                        original_storage=original_storage,
                        lane_output_storage=lane_outputs,
                    )
                await session.commit()
        except DisplayScrubChanged:
            scrub_changed = True
            await session.rollback()
        except Exception:  # noqa: BLE001 -- durable requests retain bounded retries
            logger.exception("display preparation failed for %s", job_id)
            await session.rollback()
            if trial_id and attempted_scrub is not None:
                current_trial = await finished_trial(session, trial_id, lock=True)
                current_scrub = (
                    (
                        current_trial[1].submitted_by,
                        await scrub_generation(session, current_trial[1], lock=True),
                    )
                    if current_trial
                    else None
                )
                scrub_changed = current_scrub != attempted_scrub
            if scrub_changed:
                await session.rollback()
            else:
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
        if request.generation != generation or scrub_changed:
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


async def wake_for_due_display_jobs(factory: async_sessionmaker[AsyncSession]) -> bool:
    """The reconcile's `display-preparation-asks` pass: when a request is due, send the
    queue's notice so a request delayed by a long backoff is picked up in a period."""
    async with factory() as session, session.begin():
        due = sa.exists().where(_claimable(sa.func.clock_timestamp()))
        if not await session.scalar(sa.select(due)):
            return False
        await session.execute(
            sa.select(sa.func.pg_notify(LIVE_CHANNEL, DISPLAY_QUEUE_SUBJECT))
        )
    return True


async def run_display_preparation(
    factory: async_sessionmaker[AsyncSession],
    storage: ObjectStorage,
    secrets: SecretStore,
    stop: asyncio.Event,
    lane_outputs: LaneOutputStorage | None = None,
    original_storage: ObjectStorage | None = None,
) -> None:
    """Consume one request at a time; expired leases recover after process failure."""
    # Review: "the failure wait grows without bound" was shown invalid: a notice or the
    # `display-preparation-asks` row ends it, and a pass that works resets it.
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

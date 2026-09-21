"""455: an admin permanently deletes failed and cancelled runs.

Never eligible, enforced here rather than by the caller: `succeeded`,
`pending`, and `running` jobs, anything younger than `MIN_PURGE_AGE`, and any
job holding a trial that scored a reward or a criterion -- a failed job can
still hold graded trials, and those never go.

A purge removes, per job, in order, stopping on the first failure so a later
step never runs over a job an earlier step could not finish: the bucket's
named `jobs/<job_id>/` objects, the local run folder, then the database rows.
`ObjectStorage` (the content-addressed store) has no delete method, so a
content blob a phase tree's manifest points at is never removed here, even
when nothing else references it -- see `_purge_bucket`.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import shutil
import time
from collections import OrderedDict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    CalibrationPoint,
    Job,
    JobProviderPhase,
    JobSubmission,
    RunPurge,
    RunPurgeJobOutcome,
    Trial,
    TrialCriterionResult,
    TrialReward,
)
from ge_api.services.run_outputs import (
    REMOTE_PHASE_LANES,
    LaneOutputUnavailable,
    LiveRelayStore,
)
from ge_core.harbor.batch_evidence import batch_job_dir
from ge_core.ports.runner import RunStatus

logger = logging.getLogger(__name__)

#: A failed or cancelled run stays in place at least this long, so a run
#: someone is actively debugging is never pulled out from under them.
MIN_PURGE_AGE = timedelta(hours=24)
#: Never eligible regardless of caller input -- the query never admits any
#: other status, whatever a caller upstream of this module passes in.
PURGEABLE_STATUSES = frozenset({RunStatus.FAILED, RunStatus.CANCELLED})

_PREVIEW_TTL_SECONDS = 600.0
_PREVIEW_CACHE_LIMIT = 256
#: The preview response shows at most this many ids; the token carries the
#: rest, so the confirm step still acts on the exact set the admin was shown.
_PREVIEW_JOB_IDS_SHOWN = 200


class PreviewExpired(Exception):
    """The token names no live preview -- expired, consumed, or never issued."""


@dataclass(frozen=True, slots=True)
class RunPurgeFilterValues:
    statuses: frozenset[RunStatus]
    lanes: tuple[str, ...] | None
    older_than_days: int


@dataclass(frozen=True, slots=True)
class RunPurgePreview:
    preview_token: str
    total: int
    job_ids: list[UUID]
    job_ids_truncated: bool
    local_bytes_estimate: int
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class PurgeJobOutcome:
    job_id: UUID
    lane: str
    purged: bool
    bucket_objects_deleted: int
    local_bytes_freed: int
    failed_step: str | None
    reason: str | None

    def as_row(self) -> RunPurgeJobOutcome:
        return RunPurgeJobOutcome(
            job_id=self.job_id,
            lane=self.lane,
            purged=self.purged,
            bucket_objects_deleted=self.bucket_objects_deleted,
            local_bytes_freed=self.local_bytes_freed,
            failed_step=self.failed_step,
            reason=self.reason,
        )


def _cutoff(older_than_days: int) -> datetime:
    age = max(timedelta(days=older_than_days), MIN_PURGE_AGE)
    return datetime.now(UTC) - age


def _has_graded_trial_clause() -> sa.ColumnElement[bool]:
    """A trial of this job scored a reward or a rewardkit criterion -- the
    'a failed job can still hold graded trials' exclusion (455)."""
    return (
        sa.select(Trial.trial_id)
        .where(
            Trial.job_id == JobSubmission.job_id,
            sa.or_(
                sa.exists().where(TrialReward.trial_id == Trial.trial_id),
                sa.exists().where(TrialCriterionResult.trial_id == Trial.trial_id),
            ),
        )
        .exists()
    )


def eligible_jobs_query(filters: RunPurgeFilterValues) -> sa.Select[Any]:
    """Never eligible is enforced here, not by the caller's input: `statuses`
    is intersected with `PURGEABLE_STATUSES` before it ever reaches the SQL."""
    statuses = tuple(PURGEABLE_STATUSES & filters.statuses)
    stmt = sa.select(JobSubmission).where(
        JobSubmission.status.in_(statuses),
        JobSubmission.finished_at.is_not(None),
        JobSubmission.finished_at <= _cutoff(filters.older_than_days),
        ~_has_graded_trial_clause(),
    )
    if filters.lanes:
        stmt = stmt.where(JobSubmission.environment.in_(filters.lanes))
    return stmt.order_by(JobSubmission.finished_at)


async def eligible_job_ids(
    session: AsyncSession, filters: RunPurgeFilterValues
) -> list[UUID]:
    stmt = eligible_jobs_query(filters).with_only_columns(JobSubmission.job_id)
    return list(await session.scalars(stmt))


async def _still_eligible(
    session: AsyncSession, job: JobSubmission, filters: RunPurgeFilterValues
) -> bool:
    """Re-checked immediately before a job is purged: the preview and the
    purge are two requests apart, and a race must never delete a job the
    admin's preview would no longer have shown."""
    if job.status not in (PURGEABLE_STATUSES & filters.statuses):
        return False
    if job.finished_at is None or job.finished_at > _cutoff(filters.older_than_days):
        return False
    if filters.lanes and job.environment not in filters.lanes:
        return False
    graded = await session.scalar(
        sa.select(
            sa.exists().where(
                Trial.job_id == job.job_id,
                sa.or_(
                    sa.exists().where(TrialReward.trial_id == Trial.trial_id),
                    sa.exists().where(TrialCriterionResult.trial_id == Trial.trial_id),
                ),
            )
        )
    )
    return not bool(graded)


# --------------------------------------------------------------------------
# preview -- read-only, and the only way to mint a token `execute_purge` honours
# --------------------------------------------------------------------------


@dataclass(slots=True)
class _PreviewEntry:
    job_ids: tuple[UUID, ...]
    filters: RunPurgeFilterValues
    expires_at: float


#: Module-level, matching the coalescing caches in `routers/settings.py`: one
#: API process, one in-flight set of previews, cleared on eviction and TTL.
_PREVIEW_CACHE: OrderedDict[str, _PreviewEntry] = OrderedDict()


def _evict_expired_previews(now: float) -> None:
    for token in [t for t, e in _PREVIEW_CACHE.items() if e.expires_at < now]:
        del _PREVIEW_CACHE[token]


def _store_preview(job_ids: list[UUID], filters: RunPurgeFilterValues) -> str:
    now = time.monotonic()
    _evict_expired_previews(now)
    token = secrets.token_urlsafe(24)
    _PREVIEW_CACHE[token] = _PreviewEntry(
        tuple(job_ids), filters, now + _PREVIEW_TTL_SECONDS
    )
    while len(_PREVIEW_CACHE) > _PREVIEW_CACHE_LIMIT:
        _PREVIEW_CACHE.popitem(last=False)
    return token


def _consume_preview(token: str) -> _PreviewEntry:
    """One-shot: a token is good for exactly one purge attempt, successful or
    not, so a stale confirm can never replay an admin's earlier preview."""
    entry = _PREVIEW_CACHE.pop(token, None)
    if entry is None or entry.expires_at < time.monotonic():
        raise PreviewExpired(token)
    return entry


def _local_target(job: JobSubmission, data_root: Path) -> Path | None:
    """The local run folder `job.output_dir` names, or the batch job dir it
    sits under -- only when the resolved path is inside `data_root` (455)."""
    if not job.output_dir:
        return None
    output = Path(job.output_dir)
    target = batch_job_dir(output) or output
    try:
        target.resolve().relative_to(data_root.resolve())
    except ValueError:
        return None
    return target


def _tree_bytes(root: Path) -> int:
    total = 0
    for path in root.rglob("*"):
        try:
            if path.is_file() and not path.is_symlink():
                total += path.stat().st_size
        except OSError:
            continue
    return total


async def preview_purge(
    session: AsyncSession,
    *,
    statuses: Sequence[str],
    lanes: list[str] | None,
    older_than_days: int,
    data_root: Path,
) -> RunPurgePreview:
    filters = RunPurgeFilterValues(
        statuses=frozenset(RunStatus(s) for s in statuses),
        lanes=tuple(lanes) if lanes else None,
        older_than_days=older_than_days,
    )
    job_ids = await eligible_job_ids(session, filters)
    shown = job_ids[:_PREVIEW_JOB_IDS_SHOWN]
    bytes_estimate = 0
    if shown:
        jobs = await session.scalars(
            sa.select(JobSubmission).where(JobSubmission.job_id.in_(shown))
        )
        for job in jobs:
            target = _local_target(job, data_root)
            if target is not None and target.is_dir():
                bytes_estimate += await asyncio.to_thread(_tree_bytes, target)
    token = _store_preview(job_ids, filters)
    return RunPurgePreview(
        preview_token=token,
        total=len(job_ids),
        job_ids=shown,
        job_ids_truncated=len(job_ids) > len(shown),
        local_bytes_estimate=bytes_estimate,
        expires_at=datetime.now(UTC) + timedelta(seconds=_PREVIEW_TTL_SECONDS),
    )


# --------------------------------------------------------------------------
# purge -- bucket, then local, then database; stop on the first failure
# --------------------------------------------------------------------------


async def _purge_bucket(
    job: JobSubmission, phases: list[str], live_relay_store: LiveRelayStore
) -> int:
    """The job's named `jobs/<job_id>/...` objects (live relay batches, log
    tails) -- never the phase tree's content-addressed blobs. Those are
    shared by content hash and `ObjectStorage` has no delete, so a blob
    another job's manifest still points at, or one nothing points at any
    more, is left exactly the same way: untouched."""
    if job.environment not in REMOTE_PHASE_LANES or not phases:
        return 0
    deleted = 0
    for phase in phases:
        store = await live_relay_store(job, phase)
        if store is None:
            continue
        try:
            deleted += await store.delete_prefix(f"jobs/{job.job_id}/")
        finally:
            close = getattr(store, "close", None)
            if close is not None:
                await close()
    return deleted


def _purge_local_sync(target: Path) -> int:
    freed = _tree_bytes(target)
    shutil.rmtree(target)
    return freed


async def _purge_local(job: JobSubmission, data_root: Path) -> int:
    target = _local_target(job, data_root)
    if target is None or not target.is_dir():
        return 0
    return await asyncio.to_thread(_purge_local_sync, target)


async def _purge_database(session: AsyncSession, job_id: UUID) -> None:
    """Children first, discovered from the real foreign keys: `calibration_points`
    is `ON DELETE RESTRICT` against `trials`, so it is deleted explicitly before
    the trials it blocks; `trial_rewards`, `trial_criterion_results`, `gt_grades`
    and `trial_analyses` all cascade off `trials` and need no row of their own."""
    trial_ids = list(
        await session.scalars(sa.select(Trial.trial_id).where(Trial.job_id == job_id))
    )
    if trial_ids:
        await session.execute(
            sa.delete(CalibrationPoint).where(CalibrationPoint.trial_id.in_(trial_ids))
        )
        await session.execute(sa.delete(Trial).where(Trial.trial_id.in_(trial_ids)))
    await session.execute(
        sa.delete(JobProviderPhase).where(JobProviderPhase.job_id == job_id)
    )
    await session.execute(sa.delete(Job).where(Job.job_id == job_id))
    await session.execute(
        sa.delete(JobSubmission).where(JobSubmission.job_id == job_id)
    )


async def _purge_one_job(
    session: AsyncSession,
    job_id: UUID,
    filters: RunPurgeFilterValues,
    live_relay_store: LiveRelayStore,
    data_root: Path,
) -> PurgeJobOutcome:
    job = await session.get(JobSubmission, job_id)
    if job is None:
        return PurgeJobOutcome(
            job_id, "", False, 0, 0, "database", "job no longer exists"
        )
    if not await _still_eligible(session, job, filters):
        return PurgeJobOutcome(
            job_id, job.environment, False, 0, 0, None, "no longer eligible"
        )

    try:
        phases = list(
            await session.scalars(
                sa.select(JobProviderPhase.phase)
                .where(JobProviderPhase.job_id == job_id)
                .distinct()
            )
        )
        bucket_deleted = await _purge_bucket(job, phases, live_relay_store)
    except LaneOutputUnavailable as exc:
        return PurgeJobOutcome(job_id, job.environment, False, 0, 0, "bucket", str(exc))
    except Exception as exc:  # noqa: BLE001 -- a bucket outage must not sink the job's row
        logger.warning("run purge bucket step failed job=%s: %s", job_id, exc)
        return PurgeJobOutcome(job_id, job.environment, False, 0, 0, "bucket", str(exc))

    try:
        local_freed = await _purge_local(job, data_root)
    except OSError as exc:
        return PurgeJobOutcome(
            job_id, job.environment, False, bucket_deleted, 0, "local", str(exc)
        )

    try:
        async with session.begin_nested():
            await _purge_database(session, job_id)
    except Exception as exc:  # noqa: BLE001 -- an FK conflict must not sink the whole purge
        logger.warning("run purge database step failed job=%s: %s", job_id, exc)
        return PurgeJobOutcome(
            job_id,
            job.environment,
            False,
            bucket_deleted,
            local_freed,
            "database",
            str(exc),
        )
    return PurgeJobOutcome(
        job_id, job.environment, True, bucket_deleted, local_freed, None, None
    )


async def execute_purge(
    session: AsyncSession,
    *,
    requested_by: str | None,
    live_relay_store: LiveRelayStore,
    data_root: Path,
    preview_token: str,
) -> RunPurge:
    """Purges exactly the preview's job set -- `_consume_preview` is what makes
    a purge without a matching preview refused, per job the admin never saw."""
    entry = _consume_preview(preview_token)
    outcomes = [
        await _purge_one_job(
            session, job_id, entry.filters, live_relay_store, data_root
        )
        for job_id in entry.job_ids
    ]
    purge = RunPurge(
        requested_by=requested_by,
        statuses=sorted(status.value for status in entry.filters.statuses),
        lanes=list(entry.filters.lanes) if entry.filters.lanes else None,
        older_than_days=entry.filters.older_than_days,
        job_ids=list(entry.job_ids),
        outcomes=[outcome.as_row() for outcome in outcomes],
        bucket_objects_deleted=sum(o.bucket_objects_deleted for o in outcomes),
        local_bytes_freed=sum(o.local_bytes_freed for o in outcomes),
    )
    session.add(purge)
    await session.flush()
    return purge

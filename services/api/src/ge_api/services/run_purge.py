"""455: an admin purges failed and cancelled runs: their files go, their rows stay
stamped `purged_at`, so spend, retry chains and run-group lineage stay true. 459:
"files" now includes the run's own content-store tree root, not just its
named bucket objects -- purged means gone, and a leaf blob it shared with a
kept run stays for `content-store-sweep` to judge once nothing needs it."""

from __future__ import annotations

import asyncio
import logging
import secrets
import shutil
import time
from collections import OrderedDict
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, selectinload

from ge_api.db.tables import (
    JobProviderPhase,
    JobSubmission,
    RunPurge,
    RunPurgeJobOutcome,
    Trial,
    TrialCriterionResult,
    TrialReward,
)
from ge_api.services.content_store_sweep import delete_unreferenced_job_manifests
from ge_api.services.run_outputs import (
    REMOTE_PHASE_LANES,
    LiveRelayStore,
    local_run_folder,
)
from ge_api.services.run_visibility import HARBOR_RUN_KIND
from ge_core.harbor.batch_evidence import batch_job_dir
from ge_core.ports.runner import RunStatus
from ge_core.ports.storage import ObjectStorage

logger = logging.getLogger(__name__)

#: A failed or cancelled run stays in place at least this long, so a run
#: someone is actively debugging is never pulled out from under them.
MIN_PURGE_AGE = timedelta(hours=24)
#: Never eligible regardless of caller input -- the query never admits any
#: other status, whatever a caller upstream of this module passes in.
PURGEABLE_STATUSES = frozenset({RunStatus.FAILED, RunStatus.CANCELLED})
_ACTIVE_STATUSES = (RunStatus.PENDING, RunStatus.RUNNING)

_PREVIEW_TTL_SECONDS = 600.0
_PREVIEW_CACHE_LIMIT = 256
#: One purge acts on at most this many jobs: exactly the ids its preview showed.
#: `total` reports how many more are eligible, for the next preview.
_PREVIEW_JOB_IDS_SHOWN = 200


class _BucketStepFailed(Exception):
    """The bucket step stopped part-way; `deleted` objects had already gone."""

    def __init__(self, deleted: int, cause: Exception) -> None:
        super().__init__(str(cause))
        self.deleted = deleted


class _LocalStepFailed(Exception):
    """The local step stopped part-way; `freed` bytes had already gone."""

    def __init__(self, freed: int, cause: Exception) -> None:
        super().__init__(str(cause))
        self.freed = freed


class PreviewExpired(Exception):
    """The token names no live preview -- expired, consumed, or never issued."""


@dataclass(frozen=True, slots=True)
class RunPurgeFilterValues:
    statuses: frozenset[RunStatus]
    lanes: tuple[str, ...] | None
    older_than_days: int


@dataclass(frozen=True, slots=True)
class RunPurgeCount:
    lane: str
    status: str
    count: int


@dataclass(frozen=True, slots=True)
class RunPurgePreview:
    preview_token: str
    total: int
    #: Every eligible run by lane and status, not only the ids this purge acts on.
    counts: list[RunPurgeCount]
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


def _feeds_an_active_regrade_clause() -> sa.ColumnElement[bool]:
    """A pending or running regrade reads this job's trial folder in place
    (`prepare_grading_retry` symlinks it), so the source stays until it ends."""
    regrade = aliased(JobSubmission)
    return (
        sa.select(regrade.job_id)
        .join(Trial, regrade.retry_of_trial_id == Trial.trial_id)
        .where(
            Trial.job_id == JobSubmission.job_id,
            regrade.status.in_(_ACTIVE_STATUSES),
        )
        .exists()
    )


def eligible_jobs_query(filters: RunPurgeFilterValues) -> sa.Select[Any]:
    """Never eligible is enforced here, not by the caller's input: `statuses`
    is intersected with `PURGEABLE_STATUSES` before it ever reaches the SQL."""
    statuses = tuple(PURGEABLE_STATUSES & filters.statuses)
    stmt = sa.select(JobSubmission).where(
        JobSubmission.kind == HARBOR_RUN_KIND,
        JobSubmission.status.in_(statuses),
        JobSubmission.finished_at.is_not(None),
        JobSubmission.finished_at <= _cutoff(filters.older_than_days),
        JobSubmission.purged_at.is_(None),
        ~_has_graded_trial_clause(),
        ~_feeds_an_active_regrade_clause(),
    )
    if filters.lanes:
        stmt = stmt.where(JobSubmission.environment.in_(filters.lanes))
    return stmt.order_by(JobSubmission.finished_at)


async def eligible_job_ids(
    session: AsyncSession, filters: RunPurgeFilterValues
) -> list[UUID]:
    stmt = eligible_jobs_query(filters).with_only_columns(JobSubmission.job_id)
    return list(await session.scalars(stmt))


async def eligible_counts(
    session: AsyncSession, filters: RunPurgeFilterValues
) -> list[RunPurgeCount]:
    lane, status = JobSubmission.environment, JobSubmission.status
    stmt = (
        eligible_jobs_query(filters)
        .with_only_columns(lane, status, sa.func.count())
        .order_by(None)
        .group_by(lane, status)
        .order_by(lane, status)
    )
    return [
        RunPurgeCount(row[0], str(row[1]), int(row[2]))
        for row in await session.execute(stmt)
    ]


async def _still_eligible(
    session: AsyncSession, job: JobSubmission, filters: RunPurgeFilterValues
) -> bool:
    """The preview and the purge are two requests apart, so the same query decides
    again, for this one job, immediately before its files go."""
    stmt = eligible_jobs_query(filters).where(JobSubmission.job_id == job.job_id)
    found = await session.scalar(stmt.with_only_columns(JobSubmission.job_id))
    return found is not None


# Preview: read-only, and the only way to mint a token `execute_purge` honours.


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
    """The job's own folder under `data_root`: a batch job dir (`batch_job_dir`) or a
    local lane's run folder (`local_run_folder`). Any other path: None."""
    if not job.output_dir:
        return None
    target = batch_job_dir(Path(job.output_dir)) or local_run_folder(job)
    # `batch_job_dir` checks the shape, not the owner: the folder must be this job's.
    if target is None or target.name != str(job.job_id):
        return None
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
    token = _store_preview(shown, filters)
    return RunPurgePreview(
        preview_token=token,
        total=len(job_ids),
        counts=await eligible_counts(session, filters),
        job_ids=shown,
        job_ids_truncated=len(job_ids) > len(shown),
        local_bytes_estimate=bytes_estimate,
        expires_at=datetime.now(UTC) + timedelta(seconds=_PREVIEW_TTL_SECONDS),
    )


# Purge: bucket, then local folder, then the stamp. It stops at the first failure.


async def _purge_bucket(
    session: AsyncSession,
    job: JobSubmission,
    phases: list[str],
    live_relay_store: LiveRelayStore,
    storage: ObjectStorage,
) -> int:
    """The job's named `jobs/<job_id>/...` objects (remote lanes only), plus its
    own tree-root manifest(s) when no other row still needs them (459) --
    leaf blobs stay, since `content-store-sweep` reclaims an orphan one later."""
    deleted = 0
    if job.environment in REMOTE_PHASE_LANES and phases:
        for phase in phases:
            store = None
            try:
                store = await live_relay_store(job, phase)
                if store is not None:
                    deleted += await store.delete_prefix(f"jobs/{job.job_id}/")
            except Exception as exc:  # noqa: BLE001 -- the audit row still owes the count
                raise _BucketStepFailed(deleted, exc) from exc
            finally:
                await _close_store(store)
    try:
        deleted += await delete_unreferenced_job_manifests(session, storage, job.job_id)
    except Exception as exc:  # noqa: BLE001 -- the audit row still owes the count
        raise _BucketStepFailed(deleted, exc) from exc
    return deleted


async def _close_store(store: Any) -> None:
    """A close that fails must not hide the objects `delete_prefix` already removed."""
    close = getattr(store, "close", None)
    if close is None:
        return
    try:
        await close()
    except Exception as exc:  # noqa: BLE001 -- the deletion already happened
        logger.warning("run purge bucket close failed (%s)", type(exc).__name__)


def _purge_local_sync(target: Path) -> int:
    before = _tree_bytes(target)
    try:
        shutil.rmtree(target)
    except OSError as exc:
        raise _LocalStepFailed(before - _tree_bytes(target), exc) from exc
    return before


async def _purge_local(job: JobSubmission, data_root: Path) -> int:
    target = _local_target(job, data_root)
    if target is None or not target.is_dir():
        return 0
    return await asyncio.to_thread(_purge_local_sync, target)


async def _purge_one_job(
    session: AsyncSession,
    job_id: UUID,
    filters: RunPurgeFilterValues,
    live_relay_store: LiveRelayStore,
    data_root: Path,
    storage: ObjectStorage,
) -> PurgeJobOutcome:
    # The lock `ingest_job_result` takes, held to this job's commit: a grade cannot
    # land between the eligibility read below and the deletes.
    job = await session.scalar(
        sa.select(JobSubmission)
        .where(JobSubmission.job_id == job_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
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
        bucket_deleted = await _purge_bucket(
            session, job, phases, live_relay_store, storage
        )
    except _BucketStepFailed as failed:
        logger.warning("run purge bucket step failed job=%s: %s", job_id, failed)
        return PurgeJobOutcome(
            job_id, job.environment, False, failed.deleted, 0, "bucket", str(failed)
        )

    try:
        local_freed = await _purge_local(job, data_root)
    except (_LocalStepFailed, OSError) as failed:
        freed = failed.freed if isinstance(failed, _LocalStepFailed) else 0
        return PurgeJobOutcome(
            job_id, job.environment, False, bucket_deleted, freed, "local", str(failed)
        )

    job.purged_at = datetime.now(UTC)
    await session.flush()
    return PurgeJobOutcome(
        job_id, job.environment, True, bucket_deleted, local_freed, None, None
    )


async def _record_outcome(
    session: AsyncSession, purge_id: UUID, outcome: PurgeJobOutcome
) -> None:
    """The outcome row and the header's running totals, in one commit: no later
    step can leave the header at zero for jobs whose files went."""
    row = outcome.as_row()
    row.purge_id = purge_id
    session.add(row)
    await session.execute(
        sa.update(RunPurge)
        .where(RunPurge.purge_id == purge_id)
        .values(
            bucket_objects_deleted=RunPurge.bucket_objects_deleted
            + outcome.bucket_objects_deleted,
            local_bytes_freed=RunPurge.local_bytes_freed + outcome.local_bytes_freed,
        )
    )
    await session.commit()


async def execute_purge(
    session: AsyncSession,
    *,
    requested_by: str | None,
    live_relay_store: LiveRelayStore,
    data_root: Path,
    storage: ObjectStorage,
    preview_token: str,
) -> RunPurge:
    """Purges exactly the jobs the preview showed, committing after each one: a
    job's files cannot come back, so its stamp and its audit row must not roll back."""
    entry = _consume_preview(preview_token)
    purge = RunPurge(
        requested_by=requested_by,
        statuses=sorted(status.value for status in entry.filters.statuses),
        lanes=list(entry.filters.lanes) if entry.filters.lanes else None,
        older_than_days=entry.filters.older_than_days,
        job_ids=list(entry.job_ids),
        bucket_objects_deleted=0,
        local_bytes_freed=0,
    )
    session.add(purge)
    await session.commit()
    purge_id = purge.purge_id
    for job_id in entry.job_ids:
        outcome = None
        try:
            outcome = await _purge_one_job(
                session, job_id, entry.filters, live_relay_store, data_root, storage
            )
            await _record_outcome(session, purge_id, outcome)
        except Exception as exc:  # noqa: BLE001 -- one job must not undo the others
            logger.exception("run purge failed job=%s", job_id)
            await session.rollback()
            reason = f"{type(exc).__name__}: {exc}"
            # A failed commit: the files went, so their counts stay on the audit row.
            outcome = (
                PurgeJobOutcome(job_id, "", False, 0, 0, None, reason)
                if outcome is None
                else replace(
                    outcome, purged=False, failed_step="database", reason=reason
                )
            )
            await _record_outcome(session, purge_id, outcome)
    done = await session.get(
        RunPurge,
        purge_id,
        options=[selectinload(RunPurge.outcomes)],
        populate_existing=True,
    )
    assert done is not None
    return done

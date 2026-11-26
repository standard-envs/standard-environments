"""455: an admin purges failed and cancelled runs: files go, rows stay stamped
`purged_at`; 459: the sweep reclaims the tree, nothing under `sha256/` goes here."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import secrets
import shutil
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
    RunPurgePreviewToken,
    Trial,
    TrialCriterionResult,
    TrialMetricProjection,
    TrialRecord,
    TrialReward,
)
from ge_api.services.display_purge import delete_job_displays
from ge_api.services.run_outputs import (
    REMOTE_PHASE_LANES,
    LiveRelayStore,
    local_run_folder,
)
from ge_api.services.run_visibility import HARBOR_RUN_KIND
from ge_core.ports.runner import RunStatus

logger = logging.getLogger(__name__)

#: A failed or cancelled run stays in place at least this long, so a run
#: someone is actively debugging is never pulled out from under them.
MIN_PURGE_AGE = timedelta(hours=24)
#: Never eligible regardless of caller input -- the query never admits any
#: other status, whatever a caller upstream of this module passes in.
PURGEABLE_STATUSES = frozenset({RunStatus.FAILED, RunStatus.CANCELLED})
_ACTIVE_STATUSES = (RunStatus.PENDING, RunStatus.RUNNING)

_PREVIEW_TTL_SECONDS = 600.0
_PREVIEW_LIMIT = 256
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


@dataclass(frozen=True, slots=True)
class _PreviewEntry:
    """A purge preview's job ids and the filters that chose them."""

    job_ids: tuple[UUID, ...]
    filters: RunPurgeFilterValues


def _token_sha256(token: str) -> str:
    """The stored name of a preview token; the token itself is never kept."""
    return hashlib.sha256(token.encode()).hexdigest()


async def _store_preview(
    session: AsyncSession,
    job_ids: list[UUID],
    filters: RunPurgeFilterValues,
    *,
    owner_id: str | None = None,
) -> tuple[str, datetime]:
    """Mint a scoped preview, dropping expired rows and keeping five per owner
    within the global `_PREVIEW_LIMIT`."""
    now = await session.scalar(sa.select(sa.func.now()))
    assert now is not None
    expires_at = now + timedelta(seconds=_PREVIEW_TTL_SECONDS)
    token = secrets.token_urlsafe(24)
    await session.execute(
        sa.delete(RunPurgePreviewToken).where(RunPurgePreviewToken.expires_at < now)
    )
    session.add(
        RunPurgePreviewToken(
            token_sha256=_token_sha256(token),
            owner_id=owner_id,
            statuses=sorted(status.value for status in filters.statuses),
            lanes=list(filters.lanes) if filters.lanes else None,
            older_than_days=filters.older_than_days,
            job_ids=job_ids,
            expires_at=expires_at,
        )
    )
    await session.flush()
    if owner_id is not None:
        own = RunPurgePreviewToken.owner_id == owner_id
        newest_owned = (
            sa.select(RunPurgePreviewToken.token_sha256)
            .where(own)
            .order_by(RunPurgePreviewToken.expires_at.desc())
            .limit(5)
        )
        await session.execute(
            sa.delete(RunPurgePreviewToken).where(
                own,
                RunPurgePreviewToken.token_sha256.not_in(
                    newest_owned.scalar_subquery()
                ),
            )
        )
    newest = (
        sa.select(RunPurgePreviewToken.token_sha256)
        .order_by(RunPurgePreviewToken.expires_at.desc())
        .limit(_PREVIEW_LIMIT)
    )
    await session.execute(
        sa.delete(RunPurgePreviewToken).where(
            RunPurgePreviewToken.token_sha256.not_in(newest.scalar_subquery())
        )
    )
    return token, expires_at


async def _consume_preview(
    session: AsyncSession, token: str, *, owner_id: str | None = None
) -> _PreviewEntry:
    """Atomically consume the requesting scope's preview before purge admission.
    Null scope retains admin-preview compatibility."""
    now = await session.scalar(sa.select(sa.func.now()))
    row = await session.scalar(
        sa.delete(RunPurgePreviewToken)
        .where(
            RunPurgePreviewToken.token_sha256 == _token_sha256(token),
            RunPurgePreviewToken.owner_id == owner_id,
        )
        .returning(RunPurgePreviewToken)
    )
    if row is None or now is None or row.expires_at < now:
        raise PreviewExpired(token)
    filters = RunPurgeFilterValues(
        statuses=frozenset(RunStatus(status) for status in row.statuses),
        lanes=tuple(row.lanes) if row.lanes else None,
        older_than_days=row.older_than_days,
    )
    return _PreviewEntry(tuple(row.job_ids), filters)


async def preview_job_ids(
    session: AsyncSession, token: str, *, owner_id: str | None = None
) -> list[UUID]:
    """The runs the scope's preview names, read without consuming or locking it;
    `_consume_preview` stays the one check of use and expiry."""
    job_ids = await session.scalar(
        sa.select(RunPurgePreviewToken.job_ids).where(
            RunPurgePreviewToken.token_sha256 == _token_sha256(token),
            RunPurgePreviewToken.owner_id == owner_id,
        )
    )
    return list(job_ids or ())


def _local_target(job: JobSubmission, data_root: Path) -> Path | None:
    """A local lane's run folder (`local_run_folder`) under `data_root`; None for
    anything else (SN-U11: a remote lane keeps no folder on any host)."""
    if not job.output_dir:
        return None
    target = local_run_folder(job)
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
    """The runs a purge with these filters would delete, kept as a row under a token."""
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
    token, expires_at = await _store_preview(session, shown, filters)
    return RunPurgePreview(
        preview_token=token,
        total=len(job_ids),
        counts=await eligible_counts(session, filters),
        job_ids=shown,
        job_ids_truncated=len(job_ids) > len(shown),
        local_bytes_estimate=bytes_estimate,
        expires_at=expires_at,
    )


# Purge: bucket, then local folder, then the stamp. It stops at the first failure.


async def _purge_bucket(
    job: JobSubmission, phases: list[str], live_relay_store: LiveRelayStore
) -> int:
    """The job's named `jobs/<job_id>/...` objects only. Nothing under `sha256/` is
    touched: a content-addressed blob can belong to a kept run as well (453)."""
    if job.environment not in REMOTE_PHASE_LANES or not phases:
        return 0
    deleted = 0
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
) -> PurgeJobOutcome:
    """Purge job artifacts and derived metrics under the ingestion lock."""
    # The lock `ingest_job_result` takes, held to this job's commit: a grade cannot
    # land between the eligibility read below and the deletes.
    job = await session.scalar(
        sa.select(JobSubmission)
        .where(JobSubmission.job_id == job_id)
        .with_for_update(key_share=True)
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
        bucket_deleted = await _purge_bucket(job, phases, live_relay_store)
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

    trial_ids = sa.select(Trial.trial_id).where(Trial.job_id == job_id)
    await session.execute(
        sa.delete(TrialMetricProjection).where(
            TrialMetricProjection.trial_id.in_(trial_ids)
        )
    )
    await session.execute(
        sa.delete(TrialRecord).where(TrialRecord.trial_id.in_(trial_ids))
    )
    await delete_job_displays(session, job_id)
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
    preview_token: str,
) -> RunPurge:
    """Purges exactly the jobs the preview showed, committing after each one: a
    job's files cannot come back, so its stamp and its audit row must not roll back."""
    entry = await _consume_preview(session, preview_token)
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
                session, job_id, entry.filters, live_relay_store, data_root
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

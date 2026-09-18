"""Resolve an authorized live-trial reference to worker-owned files."""

from __future__ import annotations

import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    DraftQualityCheckRun,
    DraftRevision,
    JobSubmission,
    Trial,
    ValidityGateRun,
)
from ge_api.services.authoring import AuthoringNotFound, get_draft
from ge_api.services.run_outputs import LaneOutputStorage
from ge_api.services.trial_artifacts import (
    DEFAULT_ARTIFACT_CACHE_MAX_BYTES,
    DEFAULT_ARTIFACT_CACHE_MAX_FILES,
    DEFAULT_ARTIFACT_SNAPSHOT_MAX_BYTES,
    DEFAULT_ARTIFACT_SNAPSHOT_MAX_FILES,
    SnapshotLease,
    resolve_job_output_lease,
)
from ge_core.harbor.attempt_outcome import ATTEMPT_FAILURE_KEY, ATTEMPT_OUTCOME_KEY
from ge_core.live_trajectory import (
    LiveStreamMeta,
    TrajectoryAvailability,
    authoritative_trajectory_state,
    make_stream_ref,
    parse_stream_ref,
    read_authoritative,
    read_meta,
    safe_trial_directory,
)
from ge_core.ports.identity import Principal
from ge_core.ports.storage import ObjectStorage


@dataclass(frozen=True, slots=True)
class ResolvedTrialStream:
    trial_dir: Path
    meta: LiveStreamMeta
    job_id: UUID
    draft_id: UUID | None
    task_id: UUID | None
    #: The platform's attempt classification, when the ingested trial has one (166).
    attempt_failure: dict[str, Any] | None = None
    snapshot_lease: SnapshotLease | None = None

    @contextmanager
    def cache_lease(self) -> Iterator[None]:
        if self.snapshot_lease is None:
            yield
            return
        with self.snapshot_lease.hold():
            yield

    def close(self) -> None:
        if self.snapshot_lease is not None:
            self.snapshot_lease.close()

    def authoritative_trajectory(self) -> dict[str, Any] | None:
        return read_authoritative(self.trial_dir, stream_ref=self.meta.stream_ref)

    def authoritative_trajectory_state(
        self,
    ) -> tuple[TrajectoryAvailability, dict[str, Any] | None]:
        return authoritative_trajectory_state(
            self.trial_dir, stream_ref=self.meta.stream_ref
        )


_LIVE_CONTROL_FILES = frozenset(
    {
        "meta.json",
        "meta.lock",
        "native-cursor.json",
        "publication.lock",
        "steps.jsonl",
        "trajectory.json",
    }
)


def _secure_restored_live_controls(trial_dir: Path) -> None:
    """Restore private modes lost by the canonical layered-bundle format."""
    live_dir = trial_dir / ".ge-live"
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    directory_fd = os.open(live_dir, flags)
    try:
        directory = os.fstat(directory_fd)
        if not stat.S_ISDIR(directory.st_mode) or directory.st_uid != os.geteuid():
            raise ValueError("unsafe restored live trajectory directory")
        os.fchmod(directory_fd, 0o700)
        for name in _LIVE_CONTROL_FILES:
            try:
                descriptor = os.open(
                    name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory_fd
                )
            except FileNotFoundError:
                continue
            try:
                control = os.fstat(descriptor)
                if (
                    not stat.S_ISREG(control.st_mode)
                    or control.st_uid != os.geteuid()
                    or control.st_nlink != 1
                ):
                    raise ValueError("unsafe restored live trajectory control file")
                os.fchmod(descriptor, 0o600)
            finally:
                os.close(descriptor)
    finally:
        os.close(directory_fd)


async def _may_read_job_stream(
    session: AsyncSession,
    principal: Principal,
    job: JobSubmission,
    trial: Trial | None,
) -> tuple[bool, UUID | None, UUID | None]:
    gate_revision_id = await session.scalar(
        sa.select(ValidityGateRun.draft_revision_id).where(
            ValidityGateRun.job_id == job.job_id
        )
    )
    quality_revision_id = await session.scalar(
        sa.select(DraftQualityCheckRun.revision_id).where(
            DraftQualityCheckRun.job_id == job.job_id
        )
    )
    revision_ids = {
        revision_id
        for revision_id in (gate_revision_id, quality_revision_id)
        if revision_id is not None
    }
    if len(revision_ids) > 1:
        return False, None, None
    if revision_ids:
        revision_id = next(iter(revision_ids))
        draft_id = await session.scalar(
            sa.select(DraftRevision.draft_id).where(
                DraftRevision.revision_id == revision_id
            )
        )
        if draft_id is None:
            return False, None, None
        try:
            draft = await get_draft(session, principal, draft_id)
        except AuthoringNotFound:
            return False, None, None
        return True, draft_id, draft.base_task_id
    submitted_by = trial.submitted_by if trial is not None else job.submitted_by
    return principal.is_admin or submitted_by == principal.user_id, None, job.task_id


async def may_continue_trial_stream(
    session: AsyncSession,
    principal: Principal,
    resolved: ResolvedTrialStream,
) -> bool:
    """Recheck mutable draft authorization while an SSE connection is open."""
    if resolved.draft_id is None:
        return True
    try:
        await get_draft(session, principal, resolved.draft_id)
    except AuthoringNotFound:
        return False
    return True


async def resolve_trial_stream(
    session: AsyncSession,
    principal: Principal,
    reference: str,
    *,
    storage: ObjectStorage | None = None,
    artifact_cache_root: Path | None = None,
    lane_output_storage: LaneOutputStorage | None = None,
    max_snapshot_bytes: int = DEFAULT_ARTIFACT_SNAPSHOT_MAX_BYTES,
    max_cache_bytes: int = DEFAULT_ARTIFACT_CACHE_MAX_BYTES,
    max_snapshot_files: int = DEFAULT_ARTIFACT_SNAPSHOT_MAX_FILES,
    max_cache_files: int = DEFAULT_ARTIFACT_CACHE_MAX_FILES,
) -> ResolvedTrialStream | None:
    """Resolve a live reference or ingested UUID without revealing ownership."""
    requested_trial_id: UUID | None = None
    trial: Trial | None = None
    try:
        job_id, trial_name = parse_stream_ref(reference)
    except ValueError:
        try:
            trial_id = UUID(reference)
        except ValueError:
            return None
        requested_trial_id = trial_id
        trial = await session.get(Trial, trial_id)
        if trial is None or trial.job_id is None:
            return None
        job_id, trial_name = trial.job_id, trial.trial_name

    job = await session.get(JobSubmission, job_id)
    if job is None or job.output_dir is None:
        return None
    authorized, draft_id, task_id = await _may_read_job_stream(
        session, principal, job, trial
    )
    if not authorized:
        return None

    (
        output_dir,
        _cache_root,
        _snapshot_digest,
        snapshot_lease,
    ) = await resolve_job_output_lease(
        session,
        job,
        storage=storage,
        artifact_cache_root=artifact_cache_root,
        lane_output_storage=lane_output_storage,
        trial_name=trial_name,
        before_recovery=session.close,
        max_snapshot_bytes=max_snapshot_bytes,
        max_cache_bytes=max_cache_bytes,
        max_snapshot_files=max_snapshot_files,
        max_cache_files=max_cache_files,
    )
    try:
        trial_dir = safe_trial_directory(output_dir, trial_name)
        if snapshot_lease is not None:
            _secure_restored_live_controls(trial_dir)
    except (OSError, ValueError):
        if snapshot_lease is not None:
            snapshot_lease.close()
        return None
    meta = read_meta(trial_dir)
    if (
        meta is None
        or meta.stream_ref != make_stream_ref(job_id, trial_name)
        or (requested_trial_id is not None and meta.trial_id != requested_trial_id)
    ):
        if snapshot_lease is not None:
            snapshot_lease.close()
        return None
    if trial is None and meta.trial_id is not None:
        trial = await session.get(Trial, meta.trial_id)
    return ResolvedTrialStream(
        trial_dir=trial_dir,
        meta=meta,
        job_id=job_id,
        draft_id=draft_id,
        task_id=task_id,
        attempt_failure=_attempt_failure(trial),
        snapshot_lease=snapshot_lease,
    )


async def current_attempt_failure(
    session: AsyncSession, trial_id: UUID
) -> dict[str, Any] | None:
    """Re-read the attempt failure fresh: ingest can commit after resolve (166)."""
    trial = await session.get(Trial, trial_id)
    return _attempt_failure(trial)


def _attempt_failure(trial: Trial | None) -> dict[str, Any] | None:
    """A failed attempt streams as `failed`, never as `complete` (166)."""
    if trial is None or not isinstance(trial.harbor_payload, dict):
        return None
    if trial.harbor_payload.get(ATTEMPT_OUTCOME_KEY) != "failed":
        return None
    failure = trial.harbor_payload.get(ATTEMPT_FAILURE_KEY)
    return dict(failure) if isinstance(failure, dict) else {"code": "failed"}

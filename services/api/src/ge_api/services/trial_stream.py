"""Resolve an authorized live-trial reference: a batch lane streams straight from
its bucket and the database (445); a local lane reads its own files while it
holds them and, once shipped (457), the database the same way a batch lane does."""

from __future__ import annotations

import asyncio
import logging
import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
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
from ge_api.services.job_logs import (
    REMOTE_PHASE_LANES,
    credential_scrubber,
)
from ge_api.services.results import AGENT_TRIAL_NAME_KEY
from ge_api.services.run_outputs import (
    LIVE_RELAY_PHASE,
    LOCAL_SHIP_LANES,
    LaneOutputStorage,
    LaneOutputUnavailable,
    LiveRelayStore,
    local_run_folder,
)
from ge_api.services.trial_artifacts import (
    DEFAULT_ARTIFACT_CACHE_MAX_BYTES,
    DEFAULT_ARTIFACT_CACHE_MAX_FILES,
    DEFAULT_ARTIFACT_SNAPSHOT_MAX_BYTES,
    DEFAULT_ARTIFACT_SNAPSHOT_MAX_FILES,
    SnapshotLease,
    project_oversized_transcript,
    resolve_job_output_lease,
)
from ge_core.gcp_batch.objects import NamedObjectStore
from ge_core.harbor.attempt_outcome import ATTEMPT_FAILURE_KEY, ATTEMPT_OUTCOME_KEY
from ge_core.live.publisher import read_trajectory_source
from ge_core.live_relay import LiveRelayReader
from ge_core.live_trajectory import (
    LiveStreamMeta,
    LiveStreamState,
    TrajectoryAvailability,
    authoritative_trajectory_state,
    make_stream_ref,
    parse_stream_ref,
    read_authoritative,
    read_meta,
    safe_trial_directory,
)
from ge_core.ports.identity import Principal
from ge_core.ports.runner import RunStatus
from ge_core.ports.secrets import SecretStore
from ge_core.ports.storage import ObjectStorage
from ge_core.scrubber import scrub_structure

logger = logging.getLogger(__name__)

_TERMINAL_STATE = {
    RunStatus.SUCCEEDED: LiveStreamState.COMPLETE,
    RunStatus.FAILED: LiveStreamState.FAILED,
    RunStatus.CANCELLED: LiveStreamState.CANCELLED,
}


class _NothingPushed:
    """A finished batch trial with no live objects: no steps, only the document."""

    async def steps(
        self, trial: str, *, after_sequence: int, after_step: int
    ) -> tuple[list[dict[str, Any]], int]:
        return [], after_sequence

    async def meta(self, trial: str) -> LiveStreamMeta | None:
        return None


def _live_name_clause(trial_name: str) -> sa.ColumnElement[bool]:
    """The ingested trial a pushed name belongs to: its own name, or the agent
    trial name ingest recorded on the grader's trial (two-VM lane)."""
    return sa.or_(
        Trial.trial_name == trial_name,
        Trial.harbor_payload[AGENT_TRIAL_NAME_KEY].as_string() == trial_name,
    )


def _live_name(trial: Trial) -> str:
    payload = trial.harbor_payload if isinstance(trial.harbor_payload, dict) else {}
    recorded = payload.get(AGENT_TRIAL_NAME_KEY)
    return recorded if isinstance(recorded, str) and recorded else trial.trial_name


@dataclass(slots=True)
class RelayTrialStream:
    """445: one trial's live stream, read from the bucket; no worker, no files."""

    #: None when nothing was pushed under a name this trial is known by.
    store: NamedObjectStore | None
    reader: LiveRelayReader | _NothingPushed
    #: The name the agent VM pushed under; on the two-VM lane not the ingested one.
    trial_name: str
    closed: bool = False

    async def close(self) -> None:
        """Idempotent: the generator and the response's background task both call."""
        if self.closed:
            return
        self.closed = True
        close = getattr(self.store, "close", None) if self.store is not None else None
        if close is not None:
            await close()


async def relay_stream_meta(
    session: AsyncSession, job_id: UUID, trial_name: str, pushed: LiveStreamMeta
) -> LiveStreamMeta:
    """What the VM pushed, finished by what only the database knows: the VM never
    sees the ingested trial id or the job's final status (the worker's seal did)."""
    # One column, fresh each poll: the row's relationships are not needed here.
    status = await session.scalar(
        sa.select(JobSubmission.status).where(JobSubmission.job_id == job_id)
    )
    trial_ids = list(
        await session.scalars(
            sa.select(Trial.trial_id).where(
                Trial.job_id == job_id, _live_name_clause(trial_name)
            )
        )
    )
    update: dict[str, Any] = {}
    if len(trial_ids) == 1:
        update["trial_id"] = trial_ids[0]
    terminal = _TERMINAL_STATE.get(status) if status is not None else None
    if terminal is not None:
        update["state"] = terminal
    return pushed.model_copy(update=update) if update else pushed


@dataclass(frozen=True, slots=True)
class ResolvedTrialStream:
    #: None when the stream is read from the bucket (`relay`).
    trial_dir: Path | None
    meta: LiveStreamMeta
    job_id: UUID
    draft_id: UUID | None
    task_id: UUID | None
    #: The platform's attempt classification, when the ingested trial has one (166).
    attempt_failure: dict[str, Any] | None = None
    snapshot_lease: SnapshotLease | None = None
    relay: RelayTrialStream | None = None
    trial_name: str | None = None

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

    async def aclose(self) -> None:
        """Everything this reference holds: the cache lease and the bucket client."""
        self.close()
        if self.relay is not None:
            await self.relay.close()

    def authoritative_trajectory(self) -> dict[str, Any] | None:
        if self.trial_dir is None:
            return None
        return read_authoritative(self.trial_dir, stream_ref=self.meta.stream_ref)

    def authoritative_trajectory_state(
        self,
    ) -> tuple[TrajectoryAvailability, dict[str, Any] | None]:
        if self.trial_dir is None:
            return TrajectoryAvailability.ABSENT, None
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


def _local_output_present(job: JobSubmission) -> bool:
    """457: whether this host still holds the local lane's run folder."""
    folder = local_run_folder(job)
    return folder is not None and folder.is_dir()


async def _open_relay(
    live_relay_store: LiveRelayStore | None, job: JobSubmission, trial_name: str
) -> tuple[RelayTrialStream, LiveStreamMeta] | None:
    """445: a batch lane's stream is in its bucket. None when the lane has no relay
    or nothing was pushed for this trial; the shipped tree answers then."""
    if live_relay_store is None or job.environment not in REMOTE_PHASE_LANES:
        return None
    store = await live_relay_store(job, LIVE_RELAY_PHASE)
    if store is None:
        return None
    relay = RelayTrialStream(
        store,
        LiveRelayReader(store, job_id=job.job_id, phase=LIVE_RELAY_PHASE),
        trial_name,
    )
    try:
        pushed = await relay.reader.meta(trial_name)
    except BaseException:
        await relay.close()
        raise
    if pushed is None:
        await relay.close()
        return None
    return relay, pushed


async def relay_final_trajectory(
    session: AsyncSession,
    resolved: ResolvedTrialStream,
    *,
    secrets: SecretStore,
    trial_id: UUID | None = None,
    **output_lease: Any,
) -> tuple[TrajectoryAvailability, dict[str, Any] | None, Any]:
    """445: the VM never seals, so a finished batch trial's trajectory is its slice
    of the shipped tree, scrubbed here exactly; plus its re-fold when oversized."""
    # Reloaded whole: the scrubber walks the row's eager relationships.
    job = await session.get(JobSubmission, resolved.job_id, populate_existing=True)
    if job is None or resolved.trial_name is None:
        return TrajectoryAvailability.ABSENT, None, None
    try:
        scrubber, _fingerprint = await credential_scrubber(session, secrets, job)
    except Exception:  # noqa: BLE001 -- no exact scrub, no document
        logger.warning(
            "final trajectory withheld for job %s: no exact scrubber",
            resolved.job_id,
            exc_info=True,
        )
        return TrajectoryAvailability.REFUSED, None, None
    # The ingested trial lives in the finished (grader) tree under its own name; a
    # trial never ingested exists only in the agent tree, under the pushed name.
    ingested = await session.get(Trial, trial_id) if trial_id is not None else None
    name = ingested.trial_name if ingested is not None else resolved.trial_name
    try:
        output_dir, _root, _digest, lease = await resolve_job_output_lease(
            session,
            job,
            trial_name=name,
            phases=None if ingested is not None else (LIVE_RELAY_PHASE,),
            before_recovery=session.close,
            **output_lease,
        )
    except LaneOutputUnavailable:
        return TrajectoryAvailability.REFUSED, None, None
    except (OSError, ValueError):
        return TrajectoryAvailability.ABSENT, None, None

    def read() -> tuple[TrajectoryAvailability, dict[str, Any] | None, Any]:
        with lease.hold() if lease is not None else nullcontext():
            try:
                trial_dir = safe_trial_directory(output_dir, name)
            except (OSError, ValueError):
                return TrajectoryAvailability.ABSENT, None, None
            source = read_trajectory_source(trial_dir)
            if source is None:
                return TrajectoryAvailability.ABSENT, None, None
            try:
                scrubbed = scrub_structure(source, scrubber)
            except Exception:  # noqa: BLE001 -- an unscrubbed document never leaves
                return TrajectoryAvailability.REFUSED, None, None
            if not isinstance(scrubbed, dict):
                return TrajectoryAvailability.REFUSED, None, None
            projected = project_oversized_transcript(
                trial_dir, resolved.meta.agent_name
            )
            return TrajectoryAvailability.PRESENT, scrubbed, projected

    try:
        return await asyncio.to_thread(read)
    finally:
        if lease is not None:
            lease.close()


async def resolve_trial_stream(
    session: AsyncSession,
    principal: Principal,
    reference: str,
    *,
    storage: ObjectStorage | None = None,
    artifact_cache_root: Path | None = None,
    lane_output_storage: LaneOutputStorage | None = None,
    live_relay_store: LiveRelayStore | None = None,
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
        job_id, trial_name = trial.job_id, _live_name(trial)

    job = await session.get(JobSubmission, job_id)
    if job is None or job.output_dir is None:
        return None
    authorized, draft_id, task_id = await _may_read_job_stream(
        session, principal, job, trial
    )
    if not authorized:
        return None

    opened = await _open_relay(live_relay_store, job, trial_name)
    if opened is not None:
        relay, pushed = opened
        relayed = await relay_stream_meta(session, job_id, trial_name, pushed)
        if pushed.stream_ref != make_stream_ref(job_id, trial_name) or (
            requested_trial_id is not None and relayed.trial_id != requested_trial_id
        ):
            await relay.close()
            return None
        if trial is None and relayed.trial_id is not None:
            trial = await session.get(Trial, relayed.trial_id)
        return ResolvedTrialStream(
            trial_dir=None,
            meta=relayed,
            job_id=job_id,
            draft_id=draft_id,
            task_id=task_id,
            attempt_failure=_attempt_failure(trial),
            relay=relay,
            trial_name=trial_name,
        )
    nothing_live = job.status in _TERMINAL_STATE and (
        (live_relay_store is not None and job.environment in REMOTE_PHASE_LANES)
        or (job.environment in LOCAL_SHIP_LANES and not _local_output_present(job))
    )
    if nothing_live and trial is None:
        # A stream-ref reference never looks up the trial row above; an
        # ingested trial has one by job id and name regardless.
        trial = await session.scalar(
            sa.select(Trial).where(
                Trial.job_id == job_id, Trial.trial_name == trial_name
            )
        )
    if nothing_live and trial is not None:
        # 445/457: nothing live left to read -- a batch bucket with nothing pushed
        # under this name, or a local lane whose folder is already shipped and
        # gone (`read_meta` only trusts a live writer's own files, never a
        # materialised copy). The database is the state.
        return ResolvedTrialStream(
            trial_dir=None,
            meta=LiveStreamMeta(
                stream_ref=make_stream_ref(job_id, trial.trial_name),
                trial_name=trial.trial_name,
                agent_name=trial.agent_name or "",
                state=_TERMINAL_STATE[job.status],
                trial_id=trial.trial_id,
            ),
            job_id=job_id,
            draft_id=draft_id,
            task_id=task_id,
            attempt_failure=_attempt_failure(trial),
            relay=RelayTrialStream(None, _NothingPushed(), trial.trial_name),
            trial_name=trial.trial_name,
        )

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

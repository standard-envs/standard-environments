"""445: where a job's finished output lives when this host's disk lacks it. A batch
lane ships each phase tree to its bucket by digest; the bucket is the record."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import Job, JobProviderPhase, JobSubmission
from ge_core.adapters.local_runner import holds_credential_material
from ge_core.bundle import task_reference_digest
from ge_core.gcp_batch.objects import NamedObjectStore
from ge_core.harbor.batch_evidence import batch_job_dir, manifest_receipt
from ge_core.lanes import REMOTE_PHASE_LANES, WORKER_LOCAL_ENVIRONMENTS
from ge_core.layer_manifest import (
    MAX_LAYER_MANIFEST_BYTES,
    LayerEntry,
    decode_layer_manifest,
    read_layer_manifest,
)
from ge_core.live_relay import LiveRelayReader
from ge_core.live_trajectory import list_live_streams, make_stream_ref
from ge_core.ports.runner import RunStatus
from ge_core.ports.storage import ObjectStorage

logger = logging.getLogger(__name__)

#: (job, phase) -> read-side storage of that phase's output bucket, or None.
#: The caller owns the handle and closes it (`job_logs.phase_storage` opens one).
LaneOutputStorage = Callable[[JobSubmission, str], Awaitable[ObjectStorage | None]]

#: (job, phase) -> the named store that phase's VM pushes its live stream to, or
#: None for a lane with no relay. The caller owns the handle and closes it.
LiveRelayStore = Callable[[JobSubmission, str], Awaitable[NamedObjectStore | None]]


class LaneOutputUnavailable(RuntimeError):
    """The job's shipped tree exists but this deployment cannot open its bucket
    (another estate after a migration); never the same as "no such trial"."""


#: 457: those lanes ship that folder to this deployment's own bucket.
LOCAL_SHIP_LANES = WORKER_LOCAL_ENVIRONMENTS
#: `_PHASE_ORDER` reads this phase first, and the local tree is the grader's.
LOCAL_SHIP_PHASE = "grader"
#: The agent phase is the only one that publishes a live stream (414).
LIVE_RELAY_PHASE = "agent"


async def live_trial_refs(
    job: JobSubmission, live_relay_store: LiveRelayStore | None
) -> list[str]:
    """445: a job's live streams; a batch lane's are listed from its bucket, and a
    bucket this estate cannot open lists none rather than failing the job read."""
    if not job.output_dir or task_reference_digest(job.output_dir) is not None:
        return []  # a stored snapshot (a CLI import) was never a live run
    try:
        store = (
            await live_relay_store(job, LIVE_RELAY_PHASE)
            if live_relay_store is not None
            else None
        )
    except LaneOutputUnavailable:
        store = None
    if store is not None:
        reader = LiveRelayReader(store, job_id=job.job_id, phase=LIVE_RELAY_PHASE)
        try:
            names = await reader.trials()
        except Exception as exc:  # noqa: BLE001 -- a polled read outlives a bucket blip
            logger.warning("live trial listing failed (%s)", type(exc).__name__)
            names = []
        finally:
            close = getattr(store, "close", None)
            if close is not None:
                await close()
        if names:
            return [make_stream_ref(job.job_id, name) for name in names]
    streams = await asyncio.to_thread(
        list_live_streams, Path(job.output_dir), job.job_id
    )
    return [meta.stream_ref for meta in streams]


#: A phase tree holds Harbor's job directory here (`LOCAL_JOBS_SUBDIR`).
_JOBS_SUBDIR = "jobs"
#: The grader tree is the finished result; an agent-only job has just the agent's.
_PHASE_ORDER = ("grader", "agent")
_OUTPUTS_DIR = "artifacts"


def local_run_folder(job: JobSubmission) -> Path | None:
    """`<job_dir>` when `output_dir` is `<job_dir>/jobs/<job_id>`, the run folder
    `LocalHarborRunner` writes; None for any other path, such as a CLI import's."""
    if not job.output_dir:
        return None
    output, name = Path(job.output_dir), str(job.job_id)
    job_dir = output.parent.parent
    shaped = (output.name, output.parent.name, job_dir.name) == (
        name,
        _JOBS_SUBDIR,
        name,
    )
    return job_dir if output.is_absolute() and shaped else None


async def ship_run_folder(
    job: JobSubmission, storage: ObjectStorage
) -> JobProviderPhase | None:
    """457: upload a local lane's run folder and return the phase row that records
    its confirmed digest; None when this host holds no run folder for the job."""
    job_dir = local_run_folder(job)
    if job_dir is None or not job_dir.is_dir():
        return None
    if holds_credential_material(job_dir):
        raise RuntimeError("run folder still holds credential material")
    stored = await storage.put_dir_layered(job_dir)
    if not await storage.exists(stored.digest):
        raise RuntimeError("uploaded run folder not confirmed")
    return JobProviderPhase(
        job_id=job.job_id,
        phase=LOCAL_SHIP_PHASE,
        provider=job.environment,
        external_job_name=str(job.job_id),
        output_digest=stored.digest,
    )


def record_shipped(job: JobSubmission, shipped: JobProviderPhase) -> None:
    """The job's row for the shipped phase takes the digest, else the row is added."""
    for row in job.provider_phases:
        if row.phase == shipped.phase:
            row.provider = shipped.provider
            row.external_job_name = shipped.external_job_name
            row.output_digest = shipped.output_digest
            return
    job.provider_phases.append(shipped)


def trial_subtree(job_id: object, trial_name: str) -> Callable[[LayerEntry], bool]:
    """457: one trial's complete entries inside a shipped local-lane job tree --
    no other trial, no job-level file, no size cap (regrade needs it whole)."""
    prefix = (_JOBS_SUBDIR, str(job_id), trial_name)

    def select(entry: LayerEntry) -> bool:
        return tuple(entry.path.split("/"))[: len(prefix)] == prefix

    return select


def trial_scope(job_id: object, trial_name: str) -> Callable[[LayerEntry], bool]:
    """Everything of a phase tree except a sibling trial's: what one trial's read
    may ever hold, so the rest is dropped as the manifest is decoded."""
    job_prefix = (_JOBS_SUBDIR, str(job_id))

    def in_scope(entry: LayerEntry) -> bool:
        """False only for an entry under another trial of this job."""
        parts = tuple(entry.path.split("/"))
        child = parts[2] if parts[:2] == job_prefix and len(parts) > 2 else None
        # A directory below the job directory is a trial; only this one is wanted.
        nested = child is not None and (entry.directory or len(parts) > 3)
        return not nested or child == trial_name

    return in_scope


def trial_slice(
    job_id: object, trial_name: str, *, trace_file_cap: int, output_file_cap: int
) -> Callable[[LayerEntry], bool]:
    """445: the part of a phase tree one trial's pages can ever serve: job-level
    files and this trial's, each under the cap its reader already enforces."""
    job_prefix = (_JOBS_SUBDIR, str(job_id))
    in_scope = trial_scope(job_id, trial_name)

    def select(entry: LayerEntry) -> bool:
        """In scope, and under its reader's cap."""
        if not in_scope(entry):
            return False
        parts = tuple(entry.path.split("/"))
        child = parts[2] if parts[:2] == job_prefix and len(parts) > 2 else None
        if entry.directory:
            return True
        is_output = child == trial_name and parts[3:4] == (_OUTPUTS_DIR,)
        return (entry.size or 0) <= (output_file_cap if is_output else trace_file_cap)

    return select


def handle_output_digests(external_ref: str | None) -> dict[str, str | None]:
    """The agent/grader `output_digest` a serialized runner handle carries, by
    phase: the one parser readers and the sweep (471) share."""
    digests: dict[str, str | None] = {}
    try:
        reference = json.loads(external_ref or "{}")
        for name in ("agent", "grader"):
            record = reference.get(name)
            if isinstance(record, dict):
                digests[name] = record.get("output_digest")
    except (ValueError, TypeError, AttributeError):
        pass
    return digests


def phase_output_digests(
    job: JobSubmission, phases: Iterable[JobProviderPhase | tuple[str, str | None]]
) -> dict[str, str | None]:
    """Each phase's shipped-tree digest: the ingested row, else the runner's own
    handle, which carries it before (or without) an ingest. 459: a purged job
    never resolves one -- the one rule every reader of a job's tree shares,
    since `job_output_reference` and `read_job_logs` both call this first."""
    # `getattr`, not `job.purged_at`: `read_job_logs`' callers pass a
    # `SimpleNamespace` in tests, and a job with no such column is never purged.
    if getattr(job, "purged_at", None) is not None:
        return {}
    digests: dict[str, str | None] = {}
    for phase in phases:
        name, digest = (
            phase if isinstance(phase, tuple) else (phase.phase, phase.output_digest)
        )
        digests[name] = digest
    for name, digest in handle_output_digests(
        getattr(job, "external_ref", None)
    ).items():
        if not digests.get(name):
            digests[name] = digest
    return digests


@dataclass(frozen=True, slots=True)
class JobOutputReference:
    """Where a job's output is read: a tree on this host (`local`), or a stored
    tree's manifest (`digest`) with the job directory at `subpath` inside it."""

    local: Path | None
    storage: ObjectStorage | None
    digest: str | None = None
    subpath: PurePosixPath | None = None
    #: A lane handle opened for this read; `close` releases it.
    owned: bool = False
    #: For one trial's read: which of the stored tree's entries it may serve.
    select: Callable[[LayerEntry], bool] | None = None
    #: For one trial's read: which entries it may hold at all (`trial_scope`).
    scope: Callable[[LayerEntry], bool] | None = None

    async def close(self) -> None:
        """Release the lane bucket client this reference opened, if any."""
        # `ObjectStorage` has no `close`; the bucket clients a lane opens do.
        close = getattr(self.storage, "close", None) if self.owned else None
        if close is not None:
            await close()


@dataclass(frozen=True, slots=True)
class StoredTree:
    """A stored output tree's entries by path, read from its manifest: files are
    fetched one at a time by digest, and those *select* refuses never are."""

    storage: ObjectStorage
    entries: Mapping[str, LayerEntry]
    select: Callable[[LayerEntry], bool] | None = None

    def file(self, path: str) -> LayerEntry | None:
        """The servable file entry at *path*; None for a directory, a missing
        path, or a file the slice refuses."""
        entry = self.entries.get(path)
        if entry is None or entry.directory or entry.digest is None:
            return None
        return entry if self.select is None or self.select(entry) else None


async def load_stored_tree(reference: JobOutputReference) -> StoredTree | None:
    """The reference's stored tree, or None for a local reference. An absent
    object raises FileNotFoundError; a corrupt or unreadable one raises too."""
    if reference.digest is None or reference.storage is None:
        return None
    raw = await read_layer_manifest(
        reference.storage, reference.digest, max_bytes=MAX_LAYER_MANIFEST_BYTES
    )
    entries = await asyncio.to_thread(decode_layer_manifest, raw)
    scope = reference.scope
    return StoredTree(
        reference.storage,
        {entry.path: entry for entry in entries if scope is None or scope(entry)},
        reference.select,
    )


def _complete(output_dir: Path) -> bool:
    """The runner's own completeness marker (`_materialise` trusts the same file):
    `materialise_dir` writes in place, so non-empty is not extracted."""
    try:
        return (output_dir / "result.json").is_file()
    except OSError:
        return False


def _scratch(output_dir: Path) -> bool:
    """449: a batch tree with its manifest receipt is an ingest slice the worker
    deletes after the ack, so it is never the record while the bucket can serve."""
    try:
        return manifest_receipt(output_dir.parent.parent).is_file()
    except OSError:
        return False


async def job_output_reference(
    session: AsyncSession,
    job: JobSubmission,
    *,
    default_storage: ObjectStorage | None,
    lane_output_storage: LaneOutputStorage | None,
    trial_name: str | None = None,
    trace_file_cap: int = 0,
    output_file_cap: int = 0,
    phases: tuple[str, ...] = _PHASE_ORDER,
) -> JobOutputReference | None:
    """The local tree while this host still has it, else the stored tree: a CLI
    snapshot, or the shipped phase tree sliced to *trial_name* when one is given."""
    if job.output_dir is None:
        return None
    snapshot = task_reference_digest(job.output_dir)
    if snapshot is not None:
        # A CLI import's snapshot exists only in the store; its path names the digest.
        return JobOutputReference(None, default_storage, snapshot)
    local = JobOutputReference(Path(job.output_dir), default_storage)
    # The local tree is the grader's; a caller naming another phase wants the bucket.
    complete = phases == _PHASE_ORDER and _complete(Path(job.output_dir))
    if lane_output_storage is None or (complete and not _scratch(Path(job.output_dir))):
        return local
    rows = (
        await session.execute(
            sa.select(JobProviderPhase.phase, JobProviderPhase.output_digest).where(
                JobProviderPhase.job_id == job.job_id
            )
        )
    ).tuples()
    digests = phase_output_digests(job, list(rows))
    phase = next((name for name in phases if digests.get(name)), None)
    if phase is None:
        return local
    try:
        storage = await lane_output_storage(job, phase)
    except LaneOutputUnavailable:
        if complete:
            return local  # 449: the slice still on disk beats "unavailable"
        raise
    if storage is None:
        return local
    return JobOutputReference(
        None,
        storage,
        digests[phase],
        PurePosixPath(_JOBS_SUBDIR) / str(job.job_id),
        owned=True,
        select=None
        if trial_name is None
        else trial_slice(
            job.job_id,
            trial_name,
            trace_file_cap=trace_file_cap,
            output_file_cap=output_file_cap,
        ),
        scope=None if trial_name is None else trial_scope(job.job_id, trial_name),
    )


@dataclass(frozen=True, slots=True)
class PrunableTree:
    job_id: UUID
    job_dir: Path
    size_bytes: int


def _tree_bytes(root: Path) -> int:
    total = 0
    for path in root.rglob("*"):
        try:
            if path.is_file() and not path.is_symlink():
                total += path.stat().st_size
        except OSError:
            continue
    return total


async def _bucket_holds(
    job: JobSubmission, phases: dict[str, str], lane_output_storage: LaneOutputStorage
) -> bool:
    """Every phase's shipped object answers `exists` right now; any doubt is a no."""
    for phase, digest in phases.items():
        storage = None
        try:
            storage = await lane_output_storage(job, phase)
            if storage is None or not await storage.exists(digest):
                return False
        except Exception:  # noqa: BLE001 -- an unconfirmed copy is never deleted over
            return False
        finally:
            close = getattr(storage, "close", None)
            if close is not None:
                await close()
    return True


async def prunable_batch_trees(
    session: AsyncSession, *, lane_output_storage: LaneOutputStorage | None = None
) -> list[PrunableTree]:
    """445 S5: batch jobs whose local phase trees are safe to delete from this host:
    terminal, ingested, each tree's digest recorded and, given storage, present."""
    jobs = await session.scalars(
        sa.select(JobSubmission)
        .join(Job, Job.job_id == JobSubmission.job_id)
        .where(
            JobSubmission.environment.in_(REMOTE_PHASE_LANES),
            JobSubmission.status.in_(
                (RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED)
            ),
            JobSubmission.output_dir.is_not(None),
        )
    )
    found = []
    for job in jobs:
        job_dir = batch_job_dir(Path(job.output_dir or ""))
        if job_dir is None or job_dir.name != str(job.job_id):
            continue
        phases = await session.scalars(
            sa.select(JobProviderPhase).where(JobProviderPhase.job_id == job.job_id)
        )
        digests = phase_output_digests(job, list(phases))
        on_disk = [name for name in _PHASE_ORDER if (job_dir / name).is_dir()]
        shipped = {name: digests.get(name) or "" for name in on_disk}
        if not on_disk or not all(shipped.values()):
            continue
        if lane_output_storage is None or await _bucket_holds(
            job, shipped, lane_output_storage
        ):
            size = sum(_tree_bytes(job_dir / name) for name in on_disk)
            found.append(PrunableTree(job.job_id, job_dir, size))
    return found

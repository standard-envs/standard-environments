"""A trial's on-disk traces, listed and served bounded and scrubbed (137.5).

Three things Harbor writes for every run have never had a reader:
``agent/<agent_name>.txt`` (the raw agent transcript that is the streaming
floor), ``agent/trajectory.json`` (the sealed ATIF document), ``harbor.log``
(the operator-level process log), and ``verifier/reward-details.json`` (the
per-criterion verdict). The principal's round-2 note is the requirement: "even
if it doesnt grade it should show the trajectory if it completed.. clickable
and you see all traces available in the run".

**A closed catalog, not a file browser.** Trace names come from
:func:`_catalog`; outputs come only from the retained manifest. Archive members
are inspected in place and never extracted onto disk.

**The reader is modelled on ``ge_worker.native_tail``**, which solved this
exact problem for the worker: descriptor-relative traversal with ``O_NOFOLLOW``
at every hop, an owner check on each directory, a regular-file/single-link/
not-world-writable check on the file, a hard size cap, and a re-``fstat`` after
the read so a file swapped mid-read is refused rather than served. Harbor's
mounted trial trees are deliberately ``0777``, so directories are checked for
ownership and not for mode -- the same compromise, and the same reason, as
``_prepare_native_directory``.

**Every byte served passes ``ge_core.scrubber.scrub``.** The raw transcript is
whatever the agent printed, which routinely includes its own environment.
Publication without the scrubber would widen the secret-leak surface that the
worker's own preview path is careful to close.

**Visibility is the trial's visibility, exactly** (rulings 7, 13-14) --
one shared public-task clause; see :func:`trial_traces_visible_to`.
"""

from __future__ import annotations

import asyncio
import codecs
import fcntl
import hashlib
import json
import logging
import mimetypes
import os
import re
import shutil
import stat
import tarfile
import tempfile
import threading
from collections import OrderedDict
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import ExitStack, asynccontextmanager, contextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import wraps
from pathlib import Path, PurePosixPath
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import JobSubmission, Trial
from ge_api.services.run_outputs import (
    LaneOutputStorage,
    LaneOutputUnavailable,
    job_output_reference,
)
from ge_api.services.visibility import public_task_trial_clause
from ge_core.bundle import bundle_path, digest_from_bundle_path, materialise_bundle
from ge_core.codex_projection import TailLimitError
from ge_core.harbor.reward_details import (
    merge_reward_detail_document,
)
from ge_core.layer_manifest import (
    LayerEntry,
    LayerManifestError,
    decode_layer_manifest,
    digest_bytes,
    selected_entries,
)
from ge_core.live_trajectory import safe_trial_directory
from ge_core.native_projection_registry import (
    SAME_FILE_PROJECTED_AGENTS,
    agent_log_name,
    incremental_projector_for,
)
from ge_core.ports.identity import Principal
from ge_core.ports.storage import ObjectStorage
from ge_core.scrubber import scrub

logger = logging.getLogger(__name__)

#: The same shape ``ge_worker.native_tail`` accepts for an agent transcript.
_AGENT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")

# A layered manifest is metadata; reject pathological objects before decoding.
_MAX_ARTIFACT_MANIFEST_BYTES = 32 * 1024 * 1024

#: What one fetch may return. A long run's transcript is larger than this
#: (210 KiB after four minutes of antigravity, so hours are plausible), which
#: is why an oversized file serves its **tail**: the end of a transcript is the
#: part a reader opened it for, and refusing outright would make exactly the
#: longest runs the ones with no visible trace.
MAX_ARTIFACT_BYTES = 4 * 1024 * 1024

#: A file larger than this is not a trace we are willing to stat, open, and
#: seek through on an API worker thread.
MAX_SOURCE_BYTES = 512 * 1024 * 1024

DEFAULT_ARTIFACT_SNAPSHOT_MAX_BYTES = 2 * 1024**3
DEFAULT_ARTIFACT_CACHE_MAX_BYTES = 8 * 1024**3
DEFAULT_ARTIFACT_SNAPSHOT_MAX_FILES = 100_000
DEFAULT_ARTIFACT_CACHE_MAX_FILES = 250_000
_ARTIFACT_RECOVERY_LOCK = asyncio.Lock()
_ARTIFACT_CACHE_RESERVATIONS: dict[Path, tuple[int, int, str | None]] = {}
_ARTIFACT_CACHE_RESERVATIONS_LOCK = threading.Lock()
_MATERIALISATION_LOCK_SHARDS = 256

#: Largest raw transcript this API will fully read and re-fold (181). Above
#: this, a retained trial keeps its existing tail-and-download-link view.
MAX_PROJECTABLE_TRANSCRIPT_BYTES = 32 * 1024 * 1024

MAX_OUTPUT_MANIFEST_BYTES = 1024 * 1024
MAX_OUTPUT_ARCHIVE_BYTES = 256 * 1024 * 1024
MAX_OUTPUT_MEMBER_BYTES = 32 * 1024 * 1024
MAX_OUTPUT_EXPANDED_BYTES = 1024 * 1024 * 1024
MAX_OUTPUT_MEMBERS = 10_000
MAX_OUTPUT_ARCHIVE_HEADER_BYTES = 16 * 1024 * 1024

#: Download streaming: read size and scrubber-window bounds (140.C);
#: `_MAX_BUFFER_CHARS` is the no-safe-cut-point escape hatch.
_DOWNLOAD_READ_BYTES = 1024 * 1024
_FLUSH_CHARS = 1024 * 1024
_MAX_BUFFER_CHARS = 16 * 1024 * 1024

#: `bearer` whose `\s+` may have swallowed the newline we want to cut at.
_DANGLING_BEARER = re.compile(r"[Bb][Ee][Aa][Rr][Ee][Rr]\s*$")

_ARTIFACT_KIND_MEDIA = {
    "agent-transcript": "text/plain",
    "agent-trajectory": "application/json",
    "harbor-log": "text/plain",
    "reward-details": "application/json",
}

_NESTED_ARCHIVE_SUFFIXES = (
    ".7z",
    ".bz2",
    ".gz",
    ".rar",
    ".tar",
    ".tar.bz2",
    ".tar.gz",
    ".tar.xz",
    ".tgz",
    ".txz",
    ".xz",
    ".zip",
)


class TrialArtifactMemberRead(BaseModel):
    name: str
    media_type: str
    size_bytes: int


class TrialArtifactRead(BaseModel):
    """One trace or retained output a trial produced, as a listing row.

    Deliberately not in ``schemas.py``: the artifact routes are the only thing
    that returns these, and the module that computes them is the module that
    should own their shape.
    """

    name: str
    kind: str
    media_type: str
    size_bytes: int
    modified_at: datetime
    #: True when ``size_bytes`` exceeds what one fetch returns, so a client can
    #: say "tail of" rather than presenting a cut file as the whole thing.
    truncated: bool
    members: tuple[TrialArtifactMemberRead, ...] = ()


class TrialArtifactContent(TrialArtifactRead):
    """Scrubbed text: trace tail or retained-output head when truncated."""

    text: str


class TrialOutputMemberContent(BaseModel):
    name: str
    media_type: str
    size_bytes: int
    truncated: bool
    text: str


class ProjectedTranscriptAgent(BaseModel):
    name: str
    version: str | None
    model_name: str | None
    extra: dict[str, Any]


class ProjectedTranscriptRead(BaseModel):
    """An ATIF-shaped document re-folded from the raw transcript (181):
    the retained-trial counterpart of the live projector's output."""

    schema_version: str
    agent: ProjectedTranscriptAgent
    steps: list[dict[str, Any]]
    #: Sealed top-level metadata the fold must not lose (PR 359 review).
    session_id: str | None = None
    final_metrics: dict[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class _Entry:
    """A catalog entry: a public name and how to reach the bytes behind it."""

    name: str
    kind: str
    #: Directory the file lives in, and the directory chain from the trial dir
    #: (or the job dir) used to reach it with descriptor-relative opens.
    root: Path
    segments: tuple[str, ...]
    filename: str


@dataclass(frozen=True, slots=True)
class ArtifactDownload:
    """One artifact as a stream of scrubbed text, plus what to call the file."""

    name: str
    kind: str
    media_type: str
    filename: str
    chunks: Iterator[str | bytes]


@dataclass(frozen=True, slots=True)
class ResolvedTrialArtifacts:
    trial_id: UUID
    trial_dir: Path
    job_dir: Path
    agent_name: str
    cache_root: Path | None = None
    snapshot_digest: str | None = None
    snapshot_lease: SnapshotLease | None = None

    def close(self) -> None:
        if self.snapshot_lease is not None:
            self.snapshot_lease.close()

    @contextmanager
    def cache_lease(self) -> Iterator[None]:
        if self.snapshot_lease is not None:
            with self.snapshot_lease.hold():
                yield
            return
        with _retained_snapshot_lease(self):
            yield


@dataclass(slots=True)
class SnapshotLease:
    handle: Any = field(repr=False)
    depth: int = field(default=0, init=False, repr=False)

    @contextmanager
    def hold(self) -> Iterator[None]:
        if self.handle.closed:
            raise RuntimeError("snapshot lease is already released")
        self.depth += 1
        try:
            yield
        finally:
            self.depth -= 1
            if self.depth == 0:
                self.close()

    def close(self) -> None:
        if self.handle.closed or self.depth > 0:
            return
        fcntl.flock(self.handle.fileno(), fcntl.LOCK_UN)
        self.handle.close()


async def resolve_retained_output_dir(
    output_dir: Path | str,
    *,
    storage: ObjectStorage | None = None,
    artifact_cache_root: Path | None = None,
    before_recovery: Callable[[], Awaitable[None]] | None = None,
    max_snapshot_bytes: int = DEFAULT_ARTIFACT_SNAPSHOT_MAX_BYTES,
    max_cache_bytes: int = DEFAULT_ARTIFACT_CACHE_MAX_BYTES,
    max_snapshot_files: int = DEFAULT_ARTIFACT_SNAPSHOT_MAX_FILES,
    max_cache_files: int = DEFAULT_ARTIFACT_CACHE_MAX_FILES,
) -> Path:
    """Use local output or rebuild a retained CLI snapshot in this host's cache."""
    path = Path(output_dir)
    digest = digest_from_bundle_path(path)
    target = (
        bundle_path(artifact_cache_root, digest)
        if artifact_cache_root is not None and digest is not None
        else None
    )
    try:
        if path != target and path.is_dir() and (digest is None or any(path.iterdir())):
            return path
    except OSError:
        pass
    if storage is None or artifact_cache_root is None or digest is None:
        return path
    if before_recovery is not None:
        await before_recovery()

    async def snapshot_requirements() -> tuple[int, int] | None:
        raw_manifest = await storage.get_prefix(
            digest, _MAX_ARTIFACT_MANIFEST_BYTES + 1
        )
        if (
            len(raw_manifest) > _MAX_ARTIFACT_MANIFEST_BYTES
            or await asyncio.to_thread(digest_bytes, raw_manifest) != digest
        ):
            return None
        entries = await asyncio.to_thread(decode_layer_manifest, raw_manifest)
        logical_bytes = sum(entry.size or 0 for entry in entries)
        entry_count = len(entries)
        if (
            logical_bytes > max_snapshot_bytes
            or logical_bytes > max_cache_bytes
            or entry_count > max_snapshot_files
            or entry_count > max_cache_files
        ):
            return None
        return logical_bytes, entry_count

    try:
        recovered = await materialise_retained_bundle(
            storage,
            digest,
            artifact_cache_root,
            requirements=snapshot_requirements,
            max_cache_bytes=max_cache_bytes,
            max_cache_files=max_cache_files,
            max_snapshot_bytes=max_snapshot_bytes,
            max_snapshot_files=max_snapshot_files,
        )
        return recovered or path
    except Exception:  # noqa: BLE001 -- recovery cannot worsen a local cache miss
        logger.warning("retained snapshot recovery failed", exc_info=True)
        return path


async def materialise_retained_bundle(
    storage: ObjectStorage,
    digest: str,
    artifact_cache_root: Path,
    *,
    requirements: Callable[[], Awaitable[tuple[int, int] | None]],
    max_cache_bytes: int = DEFAULT_ARTIFACT_CACHE_MAX_BYTES,
    max_cache_files: int = DEFAULT_ARTIFACT_CACHE_MAX_FILES,
    max_snapshot_bytes: int = DEFAULT_ARTIFACT_SNAPSHOT_MAX_BYTES,
    max_snapshot_files: int = DEFAULT_ARTIFACT_SNAPSHOT_MAX_FILES,
) -> Path | None:
    """Admit and materialise one snapshot without locking unrelated downloads."""
    recovered, _lease = await _materialise_retained_bundle(
        storage,
        digest,
        artifact_cache_root,
        requirements=requirements,
        max_cache_bytes=max_cache_bytes,
        max_cache_files=max_cache_files,
        max_snapshot_bytes=max_snapshot_bytes,
        max_snapshot_files=max_snapshot_files,
        acquire_lease=False,
    )
    return recovered


async def _materialise_retained_bundle(
    storage: ObjectStorage,
    digest: str,
    artifact_cache_root: Path,
    *,
    requirements: Callable[[], Awaitable[tuple[int, int] | None]],
    max_cache_bytes: int,
    max_cache_files: int,
    max_snapshot_bytes: int,
    max_snapshot_files: int,
    acquire_lease: bool,
    source_digest: str | None = None,
    select: Callable[[LayerEntry], bool] | None = None,
) -> tuple[Path | None, SnapshotLease | None]:
    """*digest* keys the cache directory and lease; a slice (445) is rebuilt from
    *source_digest* with *select*, a whole snapshot from *digest* itself."""
    artifact_cache_root = Path(artifact_cache_root)
    target = bundle_path(artifact_cache_root, digest)
    async with _exclusive_snapshot_materialisation(
        artifact_cache_root, digest
    ) as reservation_handle:
        async with (
            _ARTIFACT_RECOVERY_LOCK,
            _exclusive_artifact_cache(artifact_cache_root),
        ):
            if _populated_directory(target):
                if not _warm_snapshot_is_admissible(
                    artifact_cache_root,
                    target,
                    digest,
                    max_snapshot_bytes=max_snapshot_bytes,
                    max_cache_bytes=max_cache_bytes,
                    max_snapshot_files=max_snapshot_files,
                    max_cache_files=max_cache_files,
                ):
                    return None, None
                lease = (
                    _acquire_snapshot_lease(artifact_cache_root, digest)
                    if acquire_lease
                    else None
                )
                return target, lease

        required = await requirements()
        if required is None:
            return None, None
        required_bytes, required_files = required
        download_root: Path | None = None
        try:
            async with (
                _ARTIFACT_RECOVERY_LOCK,
                _exclusive_artifact_cache(artifact_cache_root),
            ):
                if _populated_directory(target):
                    if not _warm_snapshot_is_admissible(
                        artifact_cache_root,
                        target,
                        digest,
                        max_snapshot_bytes=max_snapshot_bytes,
                        max_cache_bytes=max_cache_bytes,
                        max_snapshot_files=max_snapshot_files,
                        max_cache_files=max_cache_files,
                    ):
                        return None, None
                    lease = (
                        _acquire_snapshot_lease(artifact_cache_root, digest)
                        if acquire_lease
                        else None
                    )
                    return target, lease
                has_capacity = await asyncio.to_thread(
                    _artifact_cache_has_capacity,
                    artifact_cache_root,
                    required_bytes=required_bytes,
                    max_bytes=max_cache_bytes,
                    required_files=required_files,
                    max_files=max_cache_files,
                )
                if not has_capacity:
                    has_capacity = await asyncio.to_thread(
                        _evict_unleased_snapshots,
                        artifact_cache_root,
                        protected=target,
                        required_bytes=required_bytes,
                        max_bytes=max_cache_bytes,
                        required_files=required_files,
                        max_files=max_cache_files,
                    )
                if not has_capacity:
                    return None, None
                downloads = artifact_cache_root / ".downloads"
                downloads.mkdir(mode=0o700, parents=True, exist_ok=True)
                download_root = Path(
                    tempfile.mkdtemp(prefix="snapshot-", dir=downloads)
                )
                _set_artifact_cache_reservation(
                    reservation_handle,
                    required_bytes=required_bytes,
                    required_files=required_files,
                    download_name=download_root.name,
                )

            if source_digest is None:
                downloaded = await materialise_bundle(storage, digest, download_root)
            else:
                downloaded = download_root / "slice"
                await storage.materialise_dir(source_digest, downloaded, select=select)

            async with (
                _ARTIFACT_RECOVERY_LOCK,
                _exclusive_artifact_cache(artifact_cache_root),
            ):
                if not _populated_directory(target):
                    downloaded.replace(target)
                lease = (
                    _acquire_snapshot_lease(artifact_cache_root, digest)
                    if acquire_lease
                    else None
                )
                _set_artifact_cache_reservation(reservation_handle)
                return target, lease
        finally:
            if download_root is not None:
                shutil.rmtree(download_root, ignore_errors=True)


async def resolve_retained_output_lease(
    output_dir: Path | str,
    *,
    storage: ObjectStorage | None = None,
    artifact_cache_root: Path | None = None,
    before_recovery: Callable[[], Awaitable[None]] | None = None,
    max_snapshot_bytes: int = DEFAULT_ARTIFACT_SNAPSHOT_MAX_BYTES,
    max_cache_bytes: int = DEFAULT_ARTIFACT_CACHE_MAX_BYTES,
    max_snapshot_files: int = DEFAULT_ARTIFACT_SNAPSHOT_MAX_FILES,
    max_cache_files: int = DEFAULT_ARTIFACT_CACHE_MAX_FILES,
    source_digest: str | None = None,
    select: Callable[[LayerEntry], bool] | None = None,
    surface_outage: bool = False,
) -> tuple[Path, Path | None, str | None, SnapshotLease | None]:
    """Resolve output and transfer a held cache lease to its reader. With
    *surface_outage*, only "not there" is a miss; an outage raises (445 B7)."""
    path = Path(output_dir)
    digest = digest_from_bundle_path(path)
    if storage is None or artifact_cache_root is None or digest is None:
        return path, None, None, None
    target = bundle_path(artifact_cache_root, digest)
    try:
        if path != target and path.is_dir() and any(path.iterdir()):
            return path, None, None, None
    except OSError:
        pass

    async def requirements() -> tuple[int, int] | None:
        manifest = source_digest or digest
        raw = await storage.get_prefix(manifest, _MAX_ARTIFACT_MANIFEST_BYTES + 1)
        if len(raw) > _MAX_ARTIFACT_MANIFEST_BYTES:
            return None
        if await asyncio.to_thread(digest_bytes, raw) != manifest:
            # A prefix read cannot verify itself: corrupt is an outage, not a miss.
            raise ValueError("object content does not match digest")
        # A slice reserves room for what it fetches, not for the tree it skips.
        entries = selected_entries(
            await asyncio.to_thread(decode_layer_manifest, raw), select
        )
        logical_bytes = sum(entry.size or 0 for entry in entries)
        if (
            logical_bytes > max_snapshot_bytes
            or logical_bytes > max_cache_bytes
            or len(entries) > max_snapshot_files
            or len(entries) > max_cache_files
        ):
            return None
        return logical_bytes, len(entries)

    if before_recovery is not None:
        await before_recovery()
    try:
        recovered, lease = await _materialise_retained_bundle(
            storage,
            digest,
            artifact_cache_root,
            requirements=requirements,
            max_cache_bytes=max_cache_bytes,
            max_cache_files=max_cache_files,
            max_snapshot_bytes=max_snapshot_bytes,
            max_snapshot_files=max_snapshot_files,
            acquire_lease=True,
            source_digest=source_digest,
            select=select,
        )
        if recovered is None:
            return path, None, None, None
        return recovered, artifact_cache_root, digest, lease
    except Exception as exc:  # noqa: BLE001 -- recovery cannot worsen a local cache miss
        logger.warning("leased retained snapshot recovery failed", exc_info=True)
        # Adapters raise FileNotFoundError for an absent object; a corrupt one or an
        # outage is the bucket failing, never "no such trial" (review finding 2).
        if surface_outage and not isinstance(exc, FileNotFoundError):
            raise LaneOutputUnavailable(
                f"the job's bucket could not be read: {type(exc).__name__}"
            ) from exc
        return path, None, None, None


def _populated_directory(path: Path) -> bool:
    try:
        return path.is_dir() and any(path.iterdir())
    except OSError:
        return False


def _retained_snapshot_usage(path: Path) -> tuple[int, int] | None:
    """Measure one warm cache entry using layered-manifest entry semantics."""
    logical_bytes = 0
    entries = 0
    try:
        for child in path.rglob("*"):
            child_stat = child.lstat()
            if stat.S_ISLNK(child_stat.st_mode):
                return None
            if stat.S_ISREG(child_stat.st_mode):
                logical_bytes += child_stat.st_size
            elif not stat.S_ISDIR(child_stat.st_mode):
                return None
            entries += 1
    except OSError:
        return None
    return logical_bytes, entries


def _remove_unleased_snapshot(root: Path, target: Path, digest: str) -> bool:
    lease_path = _lease_path(root, digest)
    handle = lease_path.open("a+b")
    try:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        shutil.rmtree(target, ignore_errors=False)
        lease_path.unlink(missing_ok=True)
        return True
    except OSError:
        return False
    finally:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        handle.close()


def _warm_snapshot_is_admissible(
    root: Path,
    target: Path,
    digest: str,
    *,
    max_snapshot_bytes: int,
    max_cache_bytes: int,
    max_snapshot_files: int,
    max_cache_files: int,
) -> bool:
    usage = _retained_snapshot_usage(target)
    if usage is None or (
        usage[0] > max_snapshot_bytes
        or usage[0] > max_cache_bytes
        or usage[1] > max_snapshot_files
        or usage[1] > max_cache_files
    ):
        _remove_unleased_snapshot(root, target, digest)
        return False
    if _artifact_cache_has_capacity(
        root,
        required_bytes=0,
        max_bytes=max_cache_bytes,
        required_files=0,
        max_files=max_cache_files,
    ) or _evict_unleased_snapshots(
        root,
        protected=target,
        required_bytes=0,
        max_bytes=max_cache_bytes,
        required_files=0,
        max_files=max_cache_files,
    ):
        return True
    _remove_unleased_snapshot(root, target, digest)
    return False


def _set_artifact_cache_reservation(
    handle: Any,
    *,
    required_bytes: int | None = None,
    required_files: int | None = None,
    download_name: str | None = None,
) -> None:
    path = Path(handle.name)
    handle.seek(0)
    handle.truncate()
    if required_bytes is not None and required_files is not None:
        with _ARTIFACT_CACHE_RESERVATIONS_LOCK:
            _ARTIFACT_CACHE_RESERVATIONS[path] = (
                required_bytes,
                required_files,
                download_name,
            )
        handle.write(
            json.dumps(
                {
                    "bytes": required_bytes,
                    "files": required_files,
                    "download": download_name,
                },
                separators=(",", ":"),
            ).encode()
        )
    else:
        with _ARTIFACT_CACHE_RESERVATIONS_LOCK:
            _ARTIFACT_CACHE_RESERVATIONS.pop(path, None)
    handle.flush()


def _active_artifact_cache_reservations(
    root: Path,
) -> tuple[int, int, frozenset[str] | None]:
    with _ARTIFACT_CACHE_RESERVATIONS_LOCK:
        reservation_items = tuple(_ARTIFACT_CACHE_RESERVATIONS.items())
    local = {
        path: required
        for path, required in reservation_items
        if path.parent == Path(root) / ".materialisation-locks"
    }
    total_bytes = sum(required[0] for required in local.values())
    total_files = sum(required[1] for required in local.values())
    active_downloads = {required[2] for required in local.values() if required[2]}
    reservations = Path(root) / ".materialisation-locks"
    try:
        paths = tuple(reservations.iterdir())
    except OSError:
        return 0, 0, frozenset()
    for path in paths:
        if path in local:
            continue
        try:
            handle = path.open("r+b")
        except OSError:
            continue
        try:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                handle.seek(0)
                raw = handle.read()
                if not raw:
                    continue
                value = json.loads(raw)
                required_bytes = value.get("bytes")
                required_files = value.get("files")
                download_name = value.get("download")
                if not isinstance(required_bytes, int) or not isinstance(
                    required_files, int
                ):
                    raise ValueError("invalid artifact cache reservation") from None
                if download_name is not None and (
                    not isinstance(download_name, str)
                    or not download_name.startswith("snapshot-")
                    or Path(download_name).name != download_name
                ):
                    raise ValueError("invalid artifact cache reservation") from None
                total_bytes += required_bytes
                total_files += required_files
                if download_name is not None:
                    active_downloads.add(download_name)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        except (OSError, ValueError, json.JSONDecodeError):
            return 2**63 - 1, 2**63 - 1, None
        finally:
            handle.close()
    return total_bytes, total_files, frozenset(active_downloads)


def _reclaim_abandoned_downloads(root: Path, active_downloads: frozenset[str]) -> bool:
    downloads = Path(root) / ".downloads"
    try:
        candidates = tuple(downloads.iterdir())
    except OSError:
        return not downloads.exists()
    for candidate in candidates:
        if candidate.name in active_downloads:
            continue
        if (
            not candidate.name.startswith("snapshot-")
            or candidate.is_symlink()
            or not candidate.is_dir()
        ):
            return False
        shutil.rmtree(candidate, ignore_errors=True)
        if candidate.exists():
            return False
    return True


@asynccontextmanager
async def _exclusive_snapshot_materialisation(
    root: Path, digest: str
) -> AsyncIterator[Any]:
    """Singleflight a digest through a bounded cross-process lock registry."""
    locks = Path(root) / ".materialisation-locks"
    locks.mkdir(mode=0o700, parents=True, exist_ok=True)
    digest_hash = hashlib.sha256(digest.encode()).digest()
    shard = int.from_bytes(digest_hash[:4], "big") % _MATERIALISATION_LOCK_SHARDS
    handle = (locks / f"{shard:04x}").open("a+b")
    try:
        await asyncio.to_thread(fcntl.flock, handle.fileno(), fcntl.LOCK_EX)
        yield handle
    finally:
        _set_artifact_cache_reservation(handle)
        await asyncio.to_thread(fcntl.flock, handle.fileno(), fcntl.LOCK_UN)
        handle.close()


@asynccontextmanager
async def _exclusive_artifact_cache(root: Path) -> AsyncIterator[None]:
    """Serialize cache admission across API and worker processes."""
    root = Path(root)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    handle = (root / ".recovery.lock").open("a+b")
    try:
        await asyncio.to_thread(fcntl.flock, handle.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        await asyncio.to_thread(fcntl.flock, handle.fileno(), fcntl.LOCK_UN)
        handle.close()


def _artifact_cache_has_capacity(
    root: Path,
    *,
    required_bytes: int,
    max_bytes: int,
    required_files: int,
    max_files: int,
) -> bool:
    """Return whether a restore fits without deleting a snapshot being read."""
    root = Path(root)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    total = 0
    total_files = 0
    for candidate in root.iterdir():
        if candidate.name in {
            ".downloads",
            ".leases",
            ".materialisation-locks",
        }:
            continue
        if candidate.is_symlink() or not candidate.is_dir():
            continue
        try:
            entries = [
                item
                for item in candidate.rglob("*")
                if not item.is_symlink() and (item.is_file() or item.is_dir())
            ]
            size = sum(
                item.stat(follow_symlinks=False).st_size
                for item in entries
                if item.is_file()
            )
        except OSError:
            return False
        total += size
        total_files += len(entries)
    reserved_bytes, reserved_files, active_downloads = (
        _active_artifact_cache_reservations(root)
    )
    if active_downloads is None or not _reclaim_abandoned_downloads(
        root, active_downloads
    ):
        return False
    total += reserved_bytes
    total_files += reserved_files
    return (
        total + required_bytes <= max_bytes
        and total_files + required_files <= max_files
    )


def _lease_path(root: Path, digest: str) -> Path:
    leases = Path(root) / ".leases"
    leases.mkdir(mode=0o700, parents=True, exist_ok=True)
    return leases / digest.replace(":", "-")


def _acquire_snapshot_lease(root: Path, digest: str) -> SnapshotLease:
    handle = _lease_path(root, digest).open("a+b")
    fcntl.flock(handle.fileno(), fcntl.LOCK_SH)
    target = bundle_path(root, digest)
    with suppress(OSError):
        os.utime(target)
    return SnapshotLease(handle)


@contextmanager
def _exclusive_artifact_cache_sync(root: Path) -> Iterator[None]:
    root = Path(root)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    handle = (root / ".recovery.lock").open("a+b")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        handle.close()


@contextmanager
def _retained_snapshot_lease(resolved: ResolvedTrialArtifacts) -> Iterator[None]:
    if resolved.cache_root is None or resolved.snapshot_digest is None:
        yield
        return
    with _exclusive_artifact_cache_sync(resolved.cache_root):
        lease = _acquire_snapshot_lease(resolved.cache_root, resolved.snapshot_digest)
    with lease.hold():
        yield


def _lease_snapshot(function: Callable[..., Any]) -> Callable[..., Any]:
    @wraps(function)
    def wrapped(
        resolved: ResolvedTrialArtifacts,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        with resolved.cache_lease():
            return function(resolved, *args, **kwargs)

    return wrapped


def _evict_unleased_snapshots(
    root: Path,
    *,
    protected: Path,
    required_bytes: int,
    max_bytes: int,
    required_files: int,
    max_files: int,
) -> bool:
    candidates: list[tuple[int, Path, str]] = []
    try:
        for candidate in Path(root).iterdir():
            digest = digest_from_bundle_path(candidate)
            if candidate == protected or digest is None or not candidate.is_dir():
                continue
            candidates.append((candidate.stat().st_mtime_ns, candidate, digest))
    except OSError:
        return False
    for _accessed_at, candidate, digest in sorted(candidates):
        lease_path = _lease_path(root, digest)
        handle = lease_path.open("a+b")
        try:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                continue
            shutil.rmtree(candidate, ignore_errors=False)
            lease_path.unlink(missing_ok=True)
        except OSError:
            return False
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            handle.close()
        if _artifact_cache_has_capacity(
            root,
            required_bytes=required_bytes,
            max_bytes=max_bytes,
            required_files=required_files,
            max_files=max_files,
        ):
            return True
    return _artifact_cache_has_capacity(
        root,
        required_bytes=required_bytes,
        max_bytes=max_bytes,
        required_files=required_files,
        max_files=max_files,
    )


def trial_traces_visible_to(principal: Principal) -> sa.ColumnElement[bool]:
    """Traces are readable exactly where the trial is (rulings 7, 13-14;
    the old succeeded-run disjunct leaked private transcripts -- PR 102)."""
    if principal.is_admin:
        return sa.true()
    own = Trial.submitted_by == principal.user_id
    return sa.or_(own, public_task_trial_clause())


async def resolve_job_output_lease(
    session: AsyncSession,
    job: JobSubmission,
    *,
    storage: ObjectStorage | None = None,
    artifact_cache_root: Path | None = None,
    lane_output_storage: LaneOutputStorage | None = None,
    trial_name: str | None = None,
    phases: tuple[str, ...] | None = None,
    before_recovery: Callable[[], Awaitable[None]] | None = None,
    max_snapshot_bytes: int = DEFAULT_ARTIFACT_SNAPSHOT_MAX_BYTES,
    max_cache_bytes: int = DEFAULT_ARTIFACT_CACHE_MAX_BYTES,
    max_snapshot_files: int = DEFAULT_ARTIFACT_SNAPSHOT_MAX_FILES,
    max_cache_files: int = DEFAULT_ARTIFACT_CACHE_MAX_FILES,
) -> tuple[Path, Path | None, str | None, SnapshotLease | None]:
    """445: `resolve_retained_output_lease` for a job, local tree or lane bucket;
    with *trial_name*, only that trial's slice of the bucket tree is fetched."""
    located = await job_output_reference(
        session,
        job,
        default_storage=storage,
        artifact_cache_root=artifact_cache_root,
        lane_output_storage=lane_output_storage,
        trial_name=trial_name,
        trace_file_cap=MAX_SOURCE_BYTES,
        output_file_cap=MAX_OUTPUT_ARCHIVE_BYTES,
        **({"phases": phases} if phases is not None else {}),
    )
    if located is None:
        raise ValueError("job has no output directory")
    try:
        path, cache_root, digest, lease = await resolve_retained_output_lease(
            located.reference,
            storage=located.storage,
            artifact_cache_root=artifact_cache_root,
            before_recovery=before_recovery,
            max_snapshot_bytes=max_snapshot_bytes,
            max_cache_bytes=max_cache_bytes,
            max_snapshot_files=max_snapshot_files,
            max_cache_files=max_cache_files,
            source_digest=located.source_digest,
            select=located.select,
            # A lane bucket is the only copy: its outage is never "no such trial".
            surface_outage=located.owned,
        )
    finally:
        await located.close()
    return (
        (located.locate(path) if digest is not None else path),
        cache_root,
        digest,
        lease,
    )


async def resolve_trial_artifacts(
    session: AsyncSession,
    principal: Principal,
    trial_id: UUID,
    *,
    storage: ObjectStorage | None = None,
    original_storage: ObjectStorage | None = None,
    artifact_cache_root: Path | None = None,
    lane_output_storage: LaneOutputStorage | None = None,
    max_snapshot_bytes: int = DEFAULT_ARTIFACT_SNAPSHOT_MAX_BYTES,
    max_cache_bytes: int = DEFAULT_ARTIFACT_CACHE_MAX_BYTES,
    max_snapshot_files: int = DEFAULT_ARTIFACT_SNAPSHOT_MAX_FILES,
    max_cache_files: int = DEFAULT_ARTIFACT_CACHE_MAX_FILES,
) -> ResolvedTrialArtifacts | None:
    """Authorize *trial_id* and locate the directories its traces live in.

    ``None`` for "no such trial" and for "not yours" alike -- one code path and
    one status code, the same choice ``_get_visible_trial`` makes, so a
    stranger cannot probe for existence.
    """
    trial = await session.scalar(
        sa.select(Trial).where(
            Trial.trial_id == trial_id, trial_traces_visible_to(principal)
        )
    )
    if trial is None or trial.job_id is None:
        return None
    job = await session.get(JobSubmission, trial.job_id)
    if job is None or job.output_dir is None:
        return None
    # 445: a batch lane's bucket is the record; this host's disk is a cache.
    located = await job_output_reference(
        session,
        job,
        default_storage=storage,
        artifact_cache_root=artifact_cache_root,
        lane_output_storage=lane_output_storage,
        trial_name=trial.trial_name,
        trace_file_cap=MAX_SOURCE_BYTES,
        output_file_cap=MAX_OUTPUT_ARCHIVE_BYTES,
    )
    assert located is not None  # output_dir was checked above
    projection_reference = located.reference
    trial_name = trial.trial_name
    agent_name = trial.agent_name
    output_reference = projection_reference
    output_storage = located.storage
    selected_original = False
    # Previously imported numeric projections retain the complete original.
    # Serve it under the same trial authorization, without rewriting provenance.
    projection = (job.harbor_job_config or {}).get("_cli_evidence_projection")
    if (
        isinstance(projection, dict)
        and projection.get("policy") == "numeric-grading-v1"
        and storage is not None
        and artifact_cache_root is not None
    ):
        from ge_api.services.cli_evidence_storage import private_storage_scope

        original = projection.get("private_snapshot_digest")
        scope = projection.get("private_storage_scope")
        if isinstance(original, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", original):
            # Authorization and needed ORM values are retained before object I/O.
            await session.close()
            candidates = [original_storage or storage]
            if candidates[0] is not storage:
                candidates.append(storage)
            for candidate in candidates:
                if scope is not None and scope != private_storage_scope(
                    candidate, None
                ):
                    continue
                # Missing legacy scope does not identify the original's store.
                # Keep the valid projection unless the original is actually present.
                try:
                    original_exists = await candidate.exists(original)
                except Exception:  # noqa: BLE001 -- keep available projected evidence
                    logger.warning("retained original lookup failed")
                    continue
                if original_exists:
                    output_reference = str(bundle_path(artifact_cache_root, original))
                    output_storage = candidate
                    selected_original = True
                    break
    try:
        (
            output_path,
            retained_cache_root,
            retained_digest,
            snapshot_lease,
        ) = await resolve_retained_output_lease(
            output_reference,
            storage=output_storage,
            artifact_cache_root=artifact_cache_root,
            before_recovery=session.close,
            max_snapshot_bytes=max_snapshot_bytes,
            max_cache_bytes=max_cache_bytes,
            max_snapshot_files=max_snapshot_files,
            max_cache_files=max_cache_files,
            # A retained CLI original is a whole snapshot; only a lane tree is sliced.
            source_digest=None if selected_original else located.source_digest,
            select=None if selected_original else located.select,
            # 445 B7: an owned lane's outage is "unavailable", never "no artifacts".
            surface_outage=located.owned and not selected_original,
        )
        if selected_original and (
            retained_digest is None or not _populated_directory(output_path)
        ):
            # Presence does not guarantee materialization: transport/cache limits may
            # refuse the original. Release its lease before recovering the projection.
            if snapshot_lease is not None:
                snapshot_lease.close()
            selected_original = (
                False  # what follows is the projection, not the original
            )
            (
                output_path,
                retained_cache_root,
                retained_digest,
                snapshot_lease,
            ) = await resolve_retained_output_lease(
                projection_reference,
                storage=located.storage,
                artifact_cache_root=artifact_cache_root,
                before_recovery=session.close,
                max_snapshot_bytes=max_snapshot_bytes,
                max_cache_bytes=max_cache_bytes,
                max_snapshot_files=max_snapshot_files,
                max_cache_files=max_cache_files,
                source_digest=located.source_digest,
                select=located.select,
                surface_outage=located.owned,
            )
    finally:
        await located.close()
    if not selected_original and retained_digest is not None:
        output_path = located.locate(output_path)
    try:
        trial_dir = safe_trial_directory(output_path, trial_name)
    except (OSError, ValueError):
        if snapshot_lease is not None:
            snapshot_lease.close()
        return None
    # CLI snapshots store Harbor logs at the output root; runner outputs use
    # the ordinary `<job>/jobs/<id>` shape.
    try:
        output_dir = output_path.resolve()
        job_dir = (
            output_dir
            if (output_dir / "harbor.log").is_file()
            else output_dir.parent.parent
        )
    except OSError:
        if snapshot_lease is not None:
            snapshot_lease.close()
        return None
    return ResolvedTrialArtifacts(
        trial_id=trial_id,
        trial_dir=trial_dir,
        job_dir=job_dir,
        agent_name=agent_name,
        cache_root=retained_cache_root,
        snapshot_digest=retained_digest,
        snapshot_lease=snapshot_lease,
    )


def _catalog(resolved: ResolvedTrialArtifacts) -> list[_Entry]:
    """Every name this module will resolve, for this trial. Nothing else."""
    entries = [
        _Entry(
            name="agent/trajectory.json",
            kind="agent-trajectory",
            root=resolved.trial_dir,
            segments=("agent",),
            filename="trajectory.json",
        ),
        _Entry(
            name="harbor.log",
            kind="harbor-log",
            root=resolved.job_dir,
            segments=(),
            filename="harbor.log",
        ),
        _Entry(
            name="verifier/reward-details.json",
            kind="reward-details",
            root=resolved.trial_dir,
            segments=("verifier",),
            filename="reward-details.json",
        ),
    ]
    entries.extend(
        [
            _Entry(
                name="analysis.json",
                kind="analysis-report",
                root=resolved.trial_dir,
                segments=(),
                filename="analysis.json",
            ),
            _Entry(
                name="source-analysis-report.json",
                kind="analysis-report",
                root=resolved.trial_dir.parent,
                segments=(),
                filename="source-analysis-report.json",
            ),
        ]
    )
    if _AGENT_NAME.fullmatch(resolved.agent_name):
        entries.insert(
            0,
            _Entry(
                name=f"agent/{resolved.agent_name}.txt",
                kind="agent-transcript",
                root=resolved.trial_dir,
                segments=("agent",),
                filename=f"{resolved.agent_name}.txt",
            ),
        )
    return entries


def _manifest_entry(resolved: ResolvedTrialArtifacts) -> _Entry:
    return _Entry(
        name="artifacts/manifest.json",
        kind="output-manifest",
        root=resolved.trial_dir,
        segments=("artifacts",),
        filename="manifest.json",
    )


def _output_catalog(resolved: ResolvedTrialArtifacts) -> list[_Entry]:
    opened = _open_entry(_manifest_entry(resolved))
    if opened is None:
        return []
    descriptor, file_stat = opened
    try:
        if file_stat.st_size > MAX_OUTPUT_MANIFEST_BYTES:
            return []
        payload = _read_exact(descriptor, file_stat)
    finally:
        os.close(descriptor)
    if payload is None:
        return []
    try:
        manifest = json.loads(payload)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return []
    if not isinstance(manifest, list):
        return []
    entries: list[_Entry] = []
    seen: set[str] = set()
    for record in manifest:
        if not isinstance(record, dict):
            continue
        destination = record.get("destination")
        if (
            record.get("status") != "ok"
            or record.get("type") != "file"
            or not isinstance(destination, str)
        ):
            continue
        path = PurePosixPath(destination)
        if (
            path.is_absolute()
            or len(path.parts) < 2
            or path.parts[0] != "artifacts"
            or any(part in {"", ".", ".."} for part in path.parts)
            or path.as_posix() != destination
            or destination in seen
        ):
            continue
        seen.add(destination)
        kind = "output-archive" if _is_tar_archive(destination) else "output-file"
        entries.append(
            _Entry(
                name=destination,
                kind=kind,
                root=resolved.trial_dir,
                segments=tuple(path.parts[:-1]),
                filename=path.name,
            )
        )
    return entries


def _is_tar_archive(name: str) -> bool:
    lowered = name.lower()
    return lowered.endswith((".tar", ".tar.gz", ".tgz"))


def _media_type(name: str, kind: str) -> str:
    if kind in _ARTIFACT_KIND_MEDIA:
        return _ARTIFACT_KIND_MEDIA[kind]
    lowered = name.lower()
    if lowered.endswith(".md"):
        return "text/markdown"
    if lowered.endswith((".tar.gz", ".tgz")):
        return "application/gzip"
    guessed, _ = mimetypes.guess_type(name)
    return guessed or "application/octet-stream"


def _archive_members(entry: _Entry) -> tuple[TrialArtifactMemberRead, ...] | None:
    opened = _open_entry(entry)
    if opened is None:
        return None
    descriptor, file_stat = opened
    try:
        if file_stat.st_size > MAX_OUTPUT_ARCHIVE_BYTES:
            return None
        members: list[TrialArtifactMemberRead] = []
        names: set[str] = set()
        expanded = 0
        member_count = 0
        header_bytes = 0
        with (
            os.fdopen(os.dup(descriptor), "rb") as source,
            tarfile.open(fileobj=source, mode="r:*") as archive,
        ):
            for member in archive:
                member_count += 1
                member_header_bytes = member.offset_data - member.offset
                if (
                    member.size < 0
                    or member_header_bytes < 0
                    or member_count > MAX_OUTPUT_MEMBERS
                ):
                    return None
                header_bytes += member_header_bytes
                if header_bytes > MAX_OUTPUT_ARCHIVE_HEADER_BYTES:
                    return None
                if not member.isfile():
                    continue
                expanded += member.size
                if expanded > MAX_OUTPUT_EXPANDED_BYTES or member.name in names:
                    return None
                names.add(member.name)
                if (
                    member.size > MAX_OUTPUT_MEMBER_BYTES
                    or not _safe_member_name(member.name)
                    or _is_nested_archive(member.name)
                ):
                    continue
                members.append(
                    TrialArtifactMemberRead(
                        name=member.name,
                        media_type=_media_type(member.name, "output-member"),
                        size_bytes=member.size,
                    )
                )
        verified = os.fstat(descriptor)
        if (verified.st_dev, verified.st_ino, verified.st_size) != (
            file_stat.st_dev,
            file_stat.st_ino,
            file_stat.st_size,
        ):
            return None
        _safe_file(verified)
        return tuple(members)
    except (OSError, tarfile.TarError):
        return None
    finally:
        os.close(descriptor)


def _safe_member_name(name: str) -> bool:
    path = PurePosixPath(name)
    return (
        bool(name)
        and not path.is_absolute()
        and path.as_posix() == name
        and all(part not in {"", ".", ".."} for part in path.parts)
    )


def _is_nested_archive(name: str) -> bool:
    lowered = name.lower()
    return any(lowered.endswith(suffix) for suffix in _NESTED_ARCHIVE_SUFFIXES)


def _output_archive(
    resolved: ResolvedTrialArtifacts, archive_name: str
) -> _Entry | None:
    return next(
        (
            entry
            for entry in _output_catalog(resolved)
            if entry.name == archive_name and entry.kind == "output-archive"
        ),
        None,
    )


def _servable_entry(resolved: ResolvedTrialArtifacts, name: str) -> _Entry | None:
    traces = _catalog(resolved)
    outputs = [
        entry for entry in _output_catalog(resolved) if entry.kind == "output-file"
    ]
    return next((entry for entry in (*traces, *outputs) if entry.name == name), None)


def _read_output_member_bytes(
    resolved: ResolvedTrialArtifacts, archive_name: str, member_name: str
) -> tuple[TrialArtifactMemberRead, bytes] | None:
    entry = _output_archive(resolved, archive_name)
    if entry is None:
        return None
    members = _archive_members(entry)
    if members is None:
        return None
    metadata = next((item for item in members if item.name == member_name), None)
    if metadata is None:
        return None
    opened = _open_entry(entry)
    if opened is None:
        return None
    descriptor, file_stat = opened
    try:
        with (
            os.fdopen(os.dup(descriptor), "rb") as source,
            tarfile.open(fileobj=source, mode="r:*") as archive,
        ):
            member = archive.getmember(member_name)
            extracted = archive.extractfile(member)
            if extracted is None:
                return None
            with extracted:
                payload = extracted.read(metadata.size_bytes + 1)
        verified = os.fstat(descriptor)
        if (verified.st_dev, verified.st_ino, verified.st_size) != (
            file_stat.st_dev,
            file_stat.st_ino,
            file_stat.st_size,
        ):
            return None
        _safe_file(verified)
        if len(payload) != metadata.size_bytes:
            return None
        return metadata, payload
    except (KeyError, OSError, tarfile.TarError):
        return None
    finally:
        os.close(descriptor)


def _readable_output(media_type: str) -> bool:
    return media_type.startswith("text/") or media_type in {
        "application/json",
        "application/xml",
    }


@_lease_snapshot
def read_output_member(
    resolved: ResolvedTrialArtifacts, archive_name: str, member_name: str
) -> TrialOutputMemberContent | None:
    result = _read_output_member_bytes(resolved, archive_name, member_name)
    if result is None:
        return None
    metadata, payload = result
    if not _readable_output(metadata.media_type):
        return None
    truncated = len(payload) > MAX_ARTIFACT_BYTES
    return TrialOutputMemberContent(
        name=metadata.name,
        media_type=metadata.media_type,
        size_bytes=metadata.size_bytes,
        truncated=truncated,
        text=_scrubbed_output_head(payload),
    )


def _scrubbed_output_head(payload: bytes) -> str:
    """Scrub the whole bounded output, then take its head (137.5)."""
    scrubbed = scrub(payload.decode("utf-8", errors="replace")).encode("utf-8")
    head = scrubbed[:MAX_ARTIFACT_BYTES]
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    text = decoder.decode(head, final=len(scrubbed) <= MAX_ARTIFACT_BYTES)
    if len(scrubbed) <= MAX_ARTIFACT_BYTES:
        return text
    marker = text.rfind("[redacted:")
    if marker > text.rfind("]"):
        text = text[:marker]
    else:
        bracket = text.rfind("[")
        if bracket >= 0 and "[redacted:".startswith(text[bracket:]):
            text = text[:bracket]
    return text


@_lease_snapshot
def open_output_member_download(
    resolved: ResolvedTrialArtifacts, archive_name: str, member_name: str
) -> ArtifactDownload | None:
    result = _read_output_member_bytes(resolved, archive_name, member_name)
    if result is None:
        return None
    metadata, payload = result
    if _readable_output(metadata.media_type):
        scrubbed: str | bytes = scrub(payload.decode("utf-8", errors="replace"))
    else:
        scrubbed = scrub(payload.decode("latin-1")).encode("latin-1")
    return ArtifactDownload(
        name=metadata.name,
        kind="output-member",
        media_type=metadata.media_type,
        filename=download_filename(resolved.trial_id, metadata.name),
        chunks=iter((scrubbed,)),
    )


@_lease_snapshot
def list_artifacts(resolved: ResolvedTrialArtifacts) -> list[TrialArtifactRead]:
    """The trace and output entries that exist and are safe. Blocking."""
    rows: list[TrialArtifactRead] = []
    for entry in _catalog(resolved):
        stat_result = _stat_entry(entry)
        if stat_result is None:
            continue
        rows.append(
            TrialArtifactRead(
                name=entry.name,
                kind=entry.kind,
                media_type=_media_type(entry.name, entry.kind),
                size_bytes=stat_result.st_size,
                modified_at=datetime.fromtimestamp(stat_result.st_mtime, tz=UTC),
                truncated=stat_result.st_size > MAX_ARTIFACT_BYTES,
            )
        )
    for entry in _output_catalog(resolved):
        stat_result = _stat_entry(entry)
        if stat_result is None or (
            entry.kind == "output-file"
            and stat_result.st_size > MAX_OUTPUT_MEMBER_BYTES
        ):
            continue
        members: tuple[TrialArtifactMemberRead, ...] = ()
        if entry.kind == "output-archive":
            discovered = _archive_members(entry)
            if discovered is None:
                continue
            members = discovered
        rows.append(
            TrialArtifactRead(
                name=entry.name,
                kind=entry.kind,
                media_type=_media_type(entry.name, entry.kind),
                size_bytes=stat_result.st_size,
                modified_at=datetime.fromtimestamp(stat_result.st_mtime, tz=UTC),
                truncated=(
                    entry.kind == "output-file"
                    and stat_result.st_size > MAX_ARTIFACT_BYTES
                ),
                members=members,
            )
        )
    return rows


@_lease_snapshot
def read_artifact(
    resolved: ResolvedTrialArtifacts, name: str
) -> TrialArtifactContent | None:
    """One named artifact, bounded and scrubbed. Blocking.

    ``None`` covers "not in the catalog", "not on disk", and "refused by the
    safety checks" identically -- the client's remedy is the same in all three
    and distinguishing them would report on the operator's filesystem.
    """
    entry = _servable_entry(resolved, name)
    if entry is None:
        return None
    opened = _open_entry(entry)
    if opened is None:
        return None
    descriptor, file_stat = opened
    if entry.kind == "output-file" and file_stat.st_size > MAX_OUTPUT_MEMBER_BYTES:
        os.close(descriptor)
        return None
    try:
        if entry.kind == "output-file":
            payload = _read_exact(descriptor, file_stat)
            truncated = file_stat.st_size > MAX_ARTIFACT_BYTES
        else:
            payload, truncated = _read_tail(descriptor, file_stat)
    except OSError:
        return None
    finally:
        os.close(descriptor)
    if payload is None:
        return None
    return TrialArtifactContent(
        name=entry.name,
        kind=entry.kind,
        media_type=_media_type(entry.name, entry.kind),
        size_bytes=file_stat.st_size,
        modified_at=datetime.fromtimestamp(file_stat.st_mtime, tz=UTC),
        truncated=truncated,
        # Every byte, without exception. The raw transcript is whatever the
        # agent printed, and agents print their environment.
        text=(
            _scrubbed_output_head(payload)
            if entry.kind == "output-file"
            else scrub(payload.decode("utf-8", errors="replace"))
        ),
    )


def project_oversized_transcript(
    trial_dir: Path, agent_name: str
) -> ProjectedTranscriptRead | None:
    """Re-fold `agent/<name>.txt` when the sealed trajectory is one agent step of
    any size (181; goose folds every run that way); ``None`` = not eligible."""
    if not _AGENT_NAME.fullmatch(agent_name):
        return None
    if agent_name not in SAME_FILE_PROJECTED_AGENTS:
        return None
    projector = incremental_projector_for(agent_name)
    if projector is None:
        return None
    log_name = agent_log_name(agent_name)  # `cline.txt` for cline-cli (414)
    transcript = _Entry(
        name=f"agent/{log_name}",
        kind="agent-transcript",
        root=trial_dir,
        segments=("agent",),
        filename=log_name,
    )
    trajectory_identity = _entry_identity(_TRAJECTORY_ENTRY(trial_dir))
    if trajectory_identity is None:
        return None
    opened = _open_entry(transcript)
    if opened is None:
        return None
    descriptor, file_stat = opened
    cache_key = (
        str(trial_dir),
        trajectory_identity,
        (file_stat.st_size, file_stat.st_mtime_ns),
    )
    try:
        cached = _PROJECTION_CACHE.get(cache_key)
        if cached is not None:
            return cached
        # Cache miss only: the sealed document is read and parsed once per identity.
        sealed = _single_agent_step_trajectory(trial_dir)
        if sealed is None:
            return None
        if file_stat.st_size > MAX_PROJECTABLE_TRANSCRIPT_BYTES:
            return None
        payload = _read_exact(descriptor, file_stat)
    except OSError:
        return None
    finally:
        os.close(descriptor)
    if payload is None:
        return None
    try:
        text = payload.decode("utf-8")  # strict: altered evidence is no evidence
    except UnicodeDecodeError:
        return None
    # JSONL delimits on "\n" only; U+2028/2029 inside a JSON string is data.
    lines = [line for line in text.split("\n") if line]
    try:
        projection = projector.feed(lines, finalize=True)
    except (TailLimitError, ValueError, RecursionError):
        return None  # an unprojectable log keeps the tail-and-download view
    if not projection.steps:
        return None  # nothing recognized: the bounded tail beats an empty fold
    # Scrub the kilobytes that leave the server, not the megabytes read (PR 243).
    session_id = sealed.get("session_id")
    final_metrics = sealed.get("final_metrics")
    projected = ProjectedTranscriptRead(
        schema_version="ATIF-v1.7-preview",
        agent=ProjectedTranscriptAgent(**_scrub_document(projection.agent)),
        steps=[_scrub_step(step) for step in projection.steps],
        session_id=scrub(session_id) if isinstance(session_id, str) else None,
        final_metrics=(
            _scrub_document(final_metrics) if isinstance(final_metrics, dict) else None
        ),
    )
    _PROJECTION_CACHE.put(cache_key, projected)
    return projected


def _TRAJECTORY_ENTRY(trial_dir: Path) -> _Entry:
    return _Entry(
        name="agent/trajectory.json",
        kind="agent-trajectory",
        root=trial_dir,
        segments=("agent",),
        filename="trajectory.json",
    )


def _entry_identity(entry: _Entry) -> tuple[int, int] | None:
    """(size, mtime_ns) of an artifact without reading it; None when absent."""
    opened = _open_entry(entry)
    if opened is None:
        return None
    descriptor, file_stat = opened
    os.close(descriptor)
    return (file_stat.st_size, file_stat.st_mtime_ns)


def _scrub_step(step: dict[str, Any]) -> dict[str, Any]:
    """Scrub every text that can carry agent-printed secrets in one ATIF step."""
    return _scrub_document(step)


def _scrub_document(document: dict[str, Any]) -> dict[str, Any]:
    scrubbed = json.loads(scrub(json.dumps(document, ensure_ascii=False)))
    return scrubbed if isinstance(scrubbed, dict) else document


_CacheKey = tuple[str, tuple[int, int], tuple[int, int]]


#: Process-local projection cache budget, by serialized size (PR 243, Macroscope).
MAX_PROJECTION_CACHE_BYTES = 64 * 1024 * 1024


class _ProjectionCache:
    """Small process-local LRU keyed by artifact identity and bounded by bytes."""

    def __init__(
        self, capacity: int = 16, max_bytes: int = MAX_PROJECTION_CACHE_BYTES
    ) -> None:
        self._capacity = capacity
        self._max_bytes = max_bytes
        self._bytes = 0
        self._lock = threading.Lock()
        self._items: OrderedDict[_CacheKey, tuple[ProjectedTranscriptRead, int]] = (
            OrderedDict()
        )

    def get(self, key: _CacheKey) -> ProjectedTranscriptRead | None:
        with self._lock:
            hit = self._items.get(key)
            if hit is None:
                return None
            self._items.move_to_end(key)
            return hit[0]

    def put(self, key: _CacheKey, value: ProjectedTranscriptRead) -> None:
        size = len(value.model_dump_json())
        if size > self._max_bytes:
            return  # too large to be worth pinning in memory
        with self._lock:
            previous = self._items.pop(key, None)
            if previous is not None:
                self._bytes -= previous[1]
            self._items[key] = (value, size)
            self._bytes += size
            while len(self._items) > self._capacity or self._bytes > self._max_bytes:
                _, (_, evicted) = self._items.popitem(last=False)
                self._bytes -= evicted

    @property
    def size_bytes(self) -> int:
        return self._bytes

    def clear(self) -> None:
        with self._lock:
            self._items.clear()
            self._bytes = 0


_PROJECTION_CACHE = _ProjectionCache()


def _single_agent_step_trajectory(trial_dir: Path) -> dict[str, Any] | None:
    """The sealed document's top-level metadata when it is one agent step (goose's
    shape at every size); None otherwise. The parsed step itself is not retained."""
    entry = _Entry(
        name="agent/trajectory.json",
        kind="agent-trajectory",
        root=trial_dir,
        segments=("agent",),
        filename="trajectory.json",
    )
    opened = _open_entry(entry)
    if opened is None:
        return None
    descriptor, file_stat = opened
    try:
        if file_stat.st_size > MAX_PROJECTABLE_TRANSCRIPT_BYTES:
            return None  # fail closed: the shape cannot be established cheaply
        payload = _read_exact(descriptor, file_stat)
    except OSError:
        return None
    finally:
        os.close(descriptor)
    if payload is None:
        return None
    try:
        document = json.loads(payload)
    except (json.JSONDecodeError, UnicodeDecodeError, RecursionError):
        return None
    steps = document.get("steps") if isinstance(document, dict) else None
    single = (
        isinstance(steps, list)
        and len(steps) == 1
        and isinstance(steps[0], dict)
        and steps[0].get("source") == "agent"
    )
    if not single or not isinstance(document, dict):
        return None
    # Only the two small fields the fold ships; the multi-megabyte step is dropped
    # here so it is not resident while the raw transcript is read and projected.
    return {key: document.get(key) for key in ("session_id", "final_metrics")}


#: A terminal SSE fallback never ships one string past this (PR 243).
MAX_FALLBACK_STEP_CHARS = 64_000
#: Nor the whole serialized document past this; steps are elided to fit.
MAX_FALLBACK_TOTAL_CHARS = 1_000_000


def bound_trajectory(trajectory: dict[str, Any]) -> dict[str, Any]:
    """Bound every string, then the whole document, of a sealed trajectory so the
    SSE terminal event stays small when no projection is available (PR 243)."""
    bounded = _bound_value(trajectory)
    steps = bounded.get("steps")
    if not isinstance(steps, list):
        steps = []
    keep = len(steps)
    while (
        _serialized_length({**bounded, "steps": _elide(steps, keep)})
        > MAX_FALLBACK_TOTAL_CHARS
    ):
        if keep == 0:
            return {**bounded, "steps": _elide(steps, 0)[:1]}
        keep = keep // 2
    return {**bounded, "steps": _elide(steps, keep)}


def _elide(steps: list[Any], keep: int) -> list[Any]:
    if keep >= len(steps):
        return steps
    head = steps[: max(keep - 1, 0)]
    hidden = len(steps) - len(head)
    marker = {
        "step_id": (head[-1].get("step_id", 0) + 1)
        if head and isinstance(head[-1], dict)
        else 1,
        "source": "system",
        "message": f"… {hidden:,} more steps not shown; download the trace for them",
    }
    return [*head, marker]


def _serialized_length(document: dict[str, Any]) -> int:
    return len(json.dumps(document, ensure_ascii=False, separators=(",", ":")))


def _bound_value(value: Any) -> Any:
    if isinstance(value, str):
        return _cut_text(value) if len(value) > MAX_FALLBACK_STEP_CHARS else value
    if isinstance(value, dict):
        return {key: _bound_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_bound_value(item) for item in value]
    return value


def _cut_text(text: str) -> str:
    hidden = len(text) - MAX_FALLBACK_STEP_CHARS
    return (
        f"{text[:MAX_FALLBACK_STEP_CHARS]}\n… {hidden:,} more characters not shown; "
        "download the trace for the rest."
    )


def download_filename(trial_id: UUID, name: str) -> str:
    """`<trial>-agent-trajectory.json`: two trials' trajectories must not
    collide in one download directory."""
    safe_name = re.sub(r"[^A-Za-z0-9_.-]+", "-", name.replace("/", "-"))
    safe_name = re.sub(r"-+", "-", safe_name)
    return f"{trial_id}-{safe_name.strip('-') or 'artifact'}"


@_lease_snapshot
def open_artifact_download(
    resolved: ResolvedTrialArtifacts, name: str
) -> ArtifactDownload | None:
    """The FULL scrubbed artifact as a bounded-memory stream (140.C).

    No 4 MiB tail cap here -- that bound exists so one JSON response stays
    small, and the whole point of a download is the part it cuts off.
    """
    entry = _servable_entry(resolved, name)
    if entry is None:
        return None
    opened = _open_entry(entry)
    if opened is None:
        return None
    descriptor, file_stat = opened
    if entry.kind == "output-file":
        try:
            if file_stat.st_size > MAX_OUTPUT_MEMBER_BYTES:
                return None
            payload = _read_exact(descriptor, file_stat)
        finally:
            os.close(descriptor)
        if payload is None:
            return None
        media_type = _media_type(entry.name, entry.kind)
        if _readable_output(media_type):
            scrubbed: str | bytes = scrub(payload.decode("utf-8", errors="replace"))
        else:
            scrubbed = scrub(payload.decode("latin-1")).encode("latin-1")
        return ArtifactDownload(
            name=entry.name,
            kind=entry.kind,
            media_type=media_type,
            filename=download_filename(resolved.trial_id, entry.name),
            chunks=iter((scrubbed,)),
        )
    return ArtifactDownload(
        name=entry.name,
        kind=entry.kind,
        media_type=_media_type(entry.name, entry.kind),
        filename=download_filename(resolved.trial_id, entry.name),
        chunks=_scrubbed_chunks(descriptor, file_stat),
    )


# -- the run folder (451) -----------------------------------------------------

MAX_RUN_FILES = 5_000
MAX_RUN_ARCHIVE_BYTES = 1024 * 1024 * 1024
_MAX_RUN_DEPTH = 16
#: Entries looked at per listed file before the scan gives up.
_MAX_RUN_VISITS = 4
_SNIFF_BYTES = 8 * 1024
_RUN_FILE = "run-file"


class RunFolderTooLarge(ValueError):
    """The scrubbed run folder would exceed the archive cap."""


class TrialFileRead(BaseModel):
    path: str
    media_type: str
    size_bytes: int
    #: None for a manifest row: a layer manifest records no modification time.
    modified_at: datetime | None = None
    previewable: bool
    #: False for a binary too large to scrub in memory; it is never served raw.
    downloadable: bool


class TrialFileContent(TrialFileRead):
    truncated: bool
    text: str


class TrialFileListing(BaseModel):
    files: list[TrialFileRead]
    #: True when something the folder holds is not listed (a file cap, a depth
    #: cap, an unreadable subtree, or a name that is not UTF-8).
    truncated: bool
    #: 452: direct child directories, when one directory was listed.
    directories: list[str] = []


def _encodable(part: str) -> bool:
    """452: `os.scandir` yields surrogates for undecodable bytes, and a manifest
    may carry a lone escape; such a name is cut from the listing, never a 500."""
    try:
        part.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _listable(part: str) -> bool:
    """A path segment safe to list and to write into a tar on any platform."""
    return (
        part not in {"", ".", ".."}
        and _encodable(part)
        and not part.startswith(".")
        and "\\" not in part
        and not any(ord(char) < 32 or ord(char) == 127 for char in part)
        # A path is served verbatim, so it must be unchanged by the scrubber.
        and scrub(part) == part
    )


def _run_entry_at(
    resolved: ResolvedTrialArtifacts, parts: tuple[str, ...]
) -> _Entry | None:
    """The entry a run-folder path names: a job file, or a file of this trial's tree."""
    harbor_job = resolved.trial_dir.parent
    if not parts or len(parts) > _MAX_RUN_DEPTH + 2 or not all(map(_listable, parts)):
        return None
    root = harbor_job
    if len(parts) == 1:
        if parts[0] == "harbor.log" and not (harbor_job / "harbor.log").is_file():
            root = resolved.job_dir
    elif parts[0] != resolved.trial_dir.name:
        return None
    return _Entry(
        name="/".join(parts),
        kind=_RUN_FILE,
        root=root,
        segments=parts[:-1],
        filename=parts[-1],
    )


def _run_folder(
    resolved: ResolvedTrialArtifacts,
) -> tuple[list[tuple[_Entry, os.stat_result]], bool]:
    """Harbor's job folder for this trial, and whether a cap cut it short.

    Never the storage root above it (handle, attestation keys) and no dotfiles.
    """
    harbor_job = resolved.trial_dir.parent
    names: dict[tuple[str, ...], os.stat_result] = {}
    cut = False
    visited = 0

    def scan(directory: Path, prefix: tuple[str, ...], depth: int | None) -> bool:
        """Collect *directory*; False once the file cap or the visit budget is spent."""
        nonlocal cut, visited
        below: list[str] = []
        try:
            with os.scandir(directory) as listing:
                for item in listing:
                    # Every entry costs a visit, so empty directories are bounded too.
                    visited += 1
                    if visited > _MAX_RUN_VISITS * MAX_RUN_FILES:
                        cut = True
                        return False
                    if not _encodable(item.name):
                        cut = True
                        continue
                    if not _listable(item.name):
                        continue
                    if item.is_file(follow_symlinks=False):
                        names[(*prefix, item.name)] = item.stat(follow_symlinks=False)
                        if len(names) > MAX_RUN_FILES:
                            return False
                    elif depth is not None and item.is_dir(follow_symlinks=False):
                        below.append(item.name)
        except OSError:
            # An unreadable subtree is a gap in the listing, never an empty folder.
            cut = True
            return True
        for name in sorted(below):
            if depth is not None and depth >= _MAX_RUN_DEPTH:
                cut = True
            elif not scan(directory / name, (*prefix, name), (depth or 0) + 1):
                return False
        return True

    # The job's own files only: every other child of the job folder is a trial.
    more = scan(harbor_job, (), None)
    if ("harbor.log",) not in names:
        fallback = _run_entry_at(resolved, ("harbor.log",))
        root_log = None if fallback is None else _stat_entry(fallback)
        if root_log is not None:
            names[("harbor.log",)] = root_log
    if more:
        scan(resolved.trial_dir, (resolved.trial_dir.name,), 0)
    entries = [
        (entry, file_stat)
        for parts, file_stat in sorted(names.items())
        if (entry := _run_entry_at(resolved, parts)) is not None
    ]
    return entries[:MAX_RUN_FILES], cut or len(entries) > MAX_RUN_FILES


def _run_directory(
    resolved: ResolvedTrialArtifacts, directory: str
) -> tuple[list[tuple[_Entry, os.stat_result]], list[str], bool]:
    """452: one directory of the run folder -- its files, its child directory
    names, and whether a cap cut it. One scan, never the rest of the tree."""
    harbor_job = resolved.trial_dir.parent
    trial_name = resolved.trial_dir.name
    parts = tuple(directory.split("/")) if directory else ()
    if parts and (
        parts[0] != trial_name
        or len(parts) > _MAX_RUN_DEPTH + 1
        or not all(map(_listable, parts))
    ):
        return [], [], False
    target = harbor_job
    for part in parts:
        target = target / part
        if target.is_symlink():
            return [], [], False
    files: dict[str, os.stat_result] = {}
    children: list[str] = []
    cut = False
    try:
        with os.scandir(target) as listing:
            for visited, item in enumerate(listing, start=1):
                if visited > _MAX_RUN_VISITS * MAX_RUN_FILES:
                    cut = True
                    break
                if not _encodable(item.name):
                    cut = True
                elif not _listable(item.name):
                    continue
                elif item.is_file(follow_symlinks=False):
                    files[item.name] = item.stat(follow_symlinks=False)
                elif item.is_dir(follow_symlinks=False) and (
                    parts or item.name == trial_name
                ):
                    # At the job level every other directory is a sibling trial.
                    if len(parts) > _MAX_RUN_DEPTH:
                        cut = True
                    else:
                        children.append("/".join((*parts, item.name)))
    except (FileNotFoundError, NotADirectoryError):
        return [], [], False
    except OSError:
        # An unreadable directory is a gap in the listing, never an empty folder.
        cut = True
    if not parts and "harbor.log" not in files:
        fallback = _run_entry_at(resolved, ("harbor.log",))
        root_log = None if fallback is None else _stat_entry(fallback)
        if root_log is not None:
            files["harbor.log"] = root_log
    entries = [
        (entry, file_stat)
        for name, file_stat in sorted(files.items())
        if (entry := _run_entry_at(resolved, (*parts, name))) is not None
    ]
    return (
        entries[:MAX_RUN_FILES],
        sorted(children),
        cut or len(entries) > MAX_RUN_FILES,
    )


#: gzip, zip, bzip2, xz, zstd, 7z, rar: content a byte scrubber cannot see into.
_COMPRESSED_MAGIC = (
    b"\x1f\x8b",
    b"PK\x03\x04",
    b"PK\x05\x06",
    b"BZh",
    b"\xfd7zXZ\x00",
    b"\x28\xb5\x2f\xfd",
    b"7z\xbc\xaf\x27\x1c",
    b"Rar!\x1a\x07",
)


def _compressed(name: str, head: bytes) -> bool:
    """A container by its suffix or its magic bytes, or a tar by its header."""
    return (
        _is_nested_archive(name)
        or head.startswith(_COMPRESSED_MAGIC)
        or head[257:262] == b"ustar"
    )


def _previewable(head: bytes, media_type: str) -> bool:
    """Text by its declared type, or by a head that decodes and holds no NUL."""
    if _readable_output(media_type):
        return True
    if b"\x00" in head:
        return False
    try:
        codecs.getincrementaldecoder("utf-8")("strict").decode(head, final=False)
    except UnicodeDecodeError:
        return False
    return True


def _run_file_read(entry: _Entry) -> tuple[int, os.stat_result, TrialFileRead] | None:
    opened = _open_entry(entry)
    if opened is None:
        return None
    descriptor, file_stat = opened
    try:
        media_type = _media_type(entry.name, entry.kind)
        head = os.pread(descriptor, _SNIFF_BYTES, 0)
        compressed = _compressed(entry.name, head)
        previewable = not compressed and _previewable(head, media_type)
        row = TrialFileRead(
            path=entry.name,
            media_type=media_type,
            size_bytes=file_stat.st_size,
            modified_at=datetime.fromtimestamp(file_stat.st_mtime, tz=UTC),
            previewable=previewable,
            # A compressed container hides its contents from the scrubber (PR 445 T10).
            downloadable=not compressed
            and (previewable or file_stat.st_size <= MAX_OUTPUT_MEMBER_BYTES),
        )
    except OSError:
        os.close(descriptor)
        return None
    return descriptor, file_stat, row


def _run_entry(resolved: ResolvedTrialArtifacts, path: str) -> _Entry | None:
    return _run_entry_at(resolved, tuple(path.split("/")))


def _unservable_row(name: str, file_stat: os.stat_result) -> TrialFileRead:
    """452: a file the reader refuses is still named, marked not downloadable."""
    return TrialFileRead(
        path=name,
        media_type=_media_type(name, _RUN_FILE),
        size_bytes=file_stat.st_size,
        modified_at=datetime.fromtimestamp(file_stat.st_mtime, tz=UTC),
        previewable=False,
        downloadable=False,
    )


def _scoped_listing(
    rows: list[TrialFileRead], truncated: bool, directory: str | None
) -> TrialFileListing:
    """452: the whole folder, or one directory's files and child directories."""
    if directory is None:
        return TrialFileListing(files=rows, truncated=truncated)
    prefix = f"{directory}/" if directory else ""
    files: list[TrialFileRead] = []
    children: set[str] = set()
    for row in rows:
        if not row.path.startswith(prefix):
            continue
        rest = row.path[len(prefix) :]
        cut = rest.find("/")
        if cut < 0:
            files.append(row)
        else:
            children.add(prefix + rest[:cut])
    return TrialFileListing(
        files=files, truncated=truncated, directories=sorted(children)
    )


@_lease_snapshot
def list_run_files(
    resolved: ResolvedTrialArtifacts, directory: str | None = None
) -> TrialFileListing:
    """Every retained file of this trial's run folder that is safe to open. Blocking."""
    children: list[str] = []
    if directory is None:
        entries, truncated = _run_folder(resolved)
    else:
        entries, children, truncated = _run_directory(resolved, directory)
    rows: list[TrialFileRead] = []
    for entry, file_stat in entries:
        read = _run_file_read(entry)
        if read is None:
            rows.append(_unservable_row(entry.name, file_stat))
            continue
        os.close(read[0])
        rows.append(read[2])
    return TrialFileListing(files=rows, truncated=truncated, directories=children)


#: 452: suffixes the manifest listing calls text without opening the file. The
#: content route still sniffs, so a wrong guess refuses rather than serves.
_TEXT_SUFFIXES = frozenset(
    {"", ".jsonl", ".ndjson", ".log", ".out", ".err", ".yaml", ".yml", ".toml", ".ini"}
)


def _text_by_name(path: str) -> bool:
    return _readable_output(_media_type(path, _RUN_FILE)) or (
        PurePosixPath(path).suffix.lower() in _TEXT_SUFFIXES
    )


def _manifest_row(
    entry: LayerEntry, path: str, select: Callable[[LayerEntry], bool] | None
) -> TrialFileRead:
    """One listing row decided from the manifest's path and size alone (452)."""
    size = entry.size or 0
    # A file the slice refuses is what the file routes would refuse to fetch.
    servable = (select is None or select(entry)) and not _is_nested_archive(path)
    previewable = servable and _text_by_name(path)
    return TrialFileRead(
        path=path,
        media_type=_media_type(path, _RUN_FILE),
        size_bytes=size,
        previewable=previewable,
        downloadable=servable and (previewable or size <= MAX_OUTPUT_MEMBER_BYTES),
    )


def _manifest_run_rows(
    entries: tuple[LayerEntry, ...],
    *,
    job_id: object,
    trial_name: str,
    select: Callable[[LayerEntry], bool] | None,
) -> tuple[list[TrialFileRead], list[str]]:
    """The run folder `_run_folder` would walk, read from the tree's manifest,
    and the paths of this trial's entries that were cut from it."""
    job_prefix = ("jobs", str(job_id))
    rows: dict[str, TrialFileRead] = {}
    root_log: LayerEntry | None = None
    cuts: list[str] = []
    for entry in entries:
        if entry.directory:
            continue
        parts = tuple(entry.path.split("/"))
        if parts == ("harbor.log",):
            root_log = entry
            continue
        if parts[:2] != job_prefix or len(parts) < 3:
            continue
        listed = parts[2:]
        # Job-level files, then this trial's tree: a sibling trial's is not ours to cut.
        if len(listed) > 1 and listed[0] != trial_name:
            continue
        if len(listed) > _MAX_RUN_DEPTH + 2 or not all(map(_encodable, listed)):
            cuts.append("/".join(listed))
            continue
        if not all(map(_listable, listed)):
            continue
        path = "/".join(listed)
        rows[path] = _manifest_row(entry, path, select)
    if "harbor.log" not in rows and root_log is not None:
        rows["harbor.log"] = _manifest_row(root_log, "harbor.log", select)
    return [rows[path] for path in sorted(rows)], cuts


async def list_run_files_from_manifest(
    session: AsyncSession,
    trial: Trial,
    *,
    storage: ObjectStorage | None = None,
    artifact_cache_root: Path | None = None,
    lane_output_storage: LaneOutputStorage | None = None,
    directory: str | None = None,
) -> TrialFileListing | None:
    """452: the run folder listed from the shipped tree's manifest -- one small
    object read, no walk. ``None`` when the tree has no manifest."""
    job = await session.get(JobSubmission, trial.job_id) if trial.job_id else None
    if job is None or job.output_dir is None:
        return None
    located = await job_output_reference(
        session,
        job,
        default_storage=storage,
        artifact_cache_root=artifact_cache_root,
        lane_output_storage=lane_output_storage,
        trial_name=trial.trial_name,
        trace_file_cap=MAX_SOURCE_BYTES,
        output_file_cap=MAX_OUTPUT_ARCHIVE_BYTES,
    )
    if located is None or located.source_digest is None or located.storage is None:
        if located is not None:
            await located.close()
        return None
    digest = located.source_digest
    try:
        # Object I/O only from here: the pooled connection is not held across it.
        await session.close()
        raw = await located.storage.get_prefix(digest, _MAX_ARTIFACT_MANIFEST_BYTES + 1)
        if len(raw) > _MAX_ARTIFACT_MANIFEST_BYTES:
            raise ValueError("run manifest exceeds 32 MiB")
        entries = await asyncio.to_thread(_decode_run_manifest, raw, digest)
    except FileNotFoundError:
        # An absent object is a miss, as the retained-output resolver rules.
        return None
    except Exception as exc:  # noqa: BLE001 -- a lane bucket is the only copy
        raise LaneOutputUnavailable(
            f"the job's bucket could not be read: {type(exc).__name__}"
        ) from exc
    finally:
        await located.close()
    rows, cuts = await asyncio.to_thread(
        _manifest_run_rows,
        entries,
        job_id=job.job_id,
        trial_name=trial.trial_name,
        select=located.select,
    )
    # A directory is cut only by what was cut somewhere under it.
    under = f"{directory}/" if directory else ""
    truncated = any(path.startswith(under) for path in cuts)
    if directory is None and len(rows) > MAX_RUN_FILES:
        # One answer stays bounded; a directory request is as big as its directory.
        rows, truncated = rows[:MAX_RUN_FILES], True
    return _scoped_listing(rows, truncated, directory)


def _decode_run_manifest(raw: bytes, digest: str) -> tuple[LayerEntry, ...]:
    if digest_bytes(raw) != digest:
        raise ValueError("run manifest does not match its content address")
    try:
        return decode_layer_manifest(raw)
    except LayerManifestError as exc:
        raise ValueError(f"run tree is not stored as a layer manifest ({exc})") from exc


@_lease_snapshot
def read_run_file(
    resolved: ResolvedTrialArtifacts, path: str
) -> TrialFileContent | None:
    """One text file of the run folder, bounded to its tail and scrubbed. Blocking."""
    entry = _run_entry(resolved, path)
    read = _run_file_read(entry) if entry is not None else None
    if read is None:
        return None
    descriptor, file_stat, row = read
    try:
        if not row.previewable:
            return None
        payload, truncated = _read_tail(descriptor, file_stat)
    except OSError:
        return None
    finally:
        os.close(descriptor)
    if payload is None:
        return None
    return TrialFileContent(
        **row.model_dump(),
        truncated=truncated,
        text=scrub(payload.decode("utf-8", errors="replace")),
    )


def _scrubbed_run_file(
    descriptor: int, file_stat: os.stat_result, row: TrialFileRead
) -> Iterator[str | bytes] | None:
    """Scrubbed chunks that own *descriptor*; None for a file that is not served."""
    if not row.downloadable:
        os.close(descriptor)
        return None
    if row.previewable:
        return _scrubbed_chunks(descriptor, file_stat)
    try:
        payload = _read_exact(descriptor, file_stat)
    except OSError:
        return None
    finally:
        os.close(descriptor)
    if payload is None:
        return None
    return iter((scrub(payload.decode("latin-1")).encode("latin-1"),))


@_lease_snapshot
def open_run_file_download(
    resolved: ResolvedTrialArtifacts, path: str
) -> ArtifactDownload | None:
    entry = _run_entry(resolved, path)
    read = _run_file_read(entry) if entry is not None else None
    if read is None:
        return None
    descriptor, file_stat, row = read
    chunks = _scrubbed_run_file(descriptor, file_stat, row)
    if chunks is None:
        return None
    return ArtifactDownload(
        name=row.path,
        kind=_RUN_FILE,
        media_type=row.media_type,
        filename=download_filename(resolved.trial_id, row.path),
        chunks=chunks,
    )


def _archive_chunks(packed: Any) -> Iterator[bytes]:
    try:
        packed.seek(0)
        while chunk := packed.read(_DOWNLOAD_READ_BYTES):
            yield chunk
    finally:
        packed.close()


def _omission_note(omitted: list[str], truncated: bool) -> str:
    lines = []
    if truncated:
        lines.append(
            f"Only the first {MAX_RUN_FILES} files of this run folder are packed."
        )
    if omitted:
        lines.append("Not packed (compressed, too large to scrub, or unreadable):")
        lines.extend(omitted)
    return "\n".join(lines) + "\n"


def _pack_member(
    bundle: tarfile.TarFile,
    name: str,
    mtime: float,
    chunks: Iterator[str | bytes],
    budget: int,
) -> int:
    """Add one scrubbed member and return its size; refuse past *budget*."""
    size = 0
    try:
        with tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024) as member:
            for chunk in chunks:
                data = chunk.encode("utf-8") if isinstance(chunk, str) else chunk
                size += len(data)
                if size > budget:
                    raise RunFolderTooLarge("run folder exceeds the archive cap")
                member.write(data)
            info = tarfile.TarInfo(name)
            info.size, info.mtime, info.mode = size, int(mtime), 0o644
            member.seek(0)
            bundle.addfile(info, member)
    finally:
        # A generator abandoned mid-file still owns an open descriptor.
        getattr(chunks, "close", lambda: None)()
    return size


@_lease_snapshot
def open_run_folder_archive(resolved: ResolvedTrialArtifacts) -> ArtifactDownload:
    """The whole run folder as one scrubbed tar.gz, built on disk. Blocking."""
    folder = re.sub(r"[^A-Za-z0-9_.-]+", "-", resolved.trial_dir.parent.name) or "run"
    entries, truncated = _run_folder(resolved)
    total = 0
    omitted: list[str] = []
    packed = tempfile.TemporaryFile()  # noqa: SIM115 - _archive_chunks closes it
    try:
        with tarfile.open(fileobj=packed, mode="w:gz") as bundle:
            for entry, _file_stat in entries:
                read = _run_file_read(entry)
                if read is None:
                    omitted.append(entry.name)
                    continue
                descriptor, file_stat, row = read
                chunks = _scrubbed_run_file(descriptor, file_stat, row)
                if chunks is None:
                    omitted.append(row.path)
                    continue
                total += _pack_member(
                    bundle,
                    f"{folder}/{row.path}",
                    file_stat.st_mtime,
                    chunks,
                    MAX_RUN_ARCHIVE_BYTES - total,
                )
            if omitted or truncated:
                # Never a silent gap: the archive says what it does not hold.
                _pack_member(
                    bundle,
                    f"{folder}/OMITTED.txt",
                    datetime.now(tz=UTC).timestamp(),
                    iter((_omission_note(omitted, truncated),)),
                    MAX_RUN_ARCHIVE_BYTES - total,
                )
    except BaseException:
        packed.close()
        raise
    return ArtifactDownload(
        name=folder,
        kind="run-folder",
        media_type="application/gzip",
        filename=f"{folder}-run-folder.tar.gz",
        chunks=_archive_chunks(packed),
    )


def _scrubbed_chunks(descriptor: int, file_stat: os.stat_result) -> Iterator[str]:
    """Read the file forwards, scrubbing each buffered window before it leaves.

    Blocking; `StreamingResponse` iterates a sync generator in a threadpool.
    """
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    size = file_stat.st_size
    buffer = ""
    offset = 0
    try:
        while offset < size:
            chunk = os.pread(
                descriptor, min(_DOWNLOAD_READ_BYTES, size - offset), offset
            )
            if not chunk:
                break
            offset += len(chunk)
            buffer += decoder.decode(chunk)
            if len(buffer) < _FLUSH_CHARS:
                continue
            cut = _safe_cut(buffer)
            if cut is None:
                if len(buffer) < _MAX_BUFFER_CHARS:
                    continue
                cut = len(buffer)
            yield scrub(buffer[:cut])
            buffer = buffer[cut:]
        buffer += decoder.decode(b"", final=True)
        if buffer:
            yield scrub(buffer)
    finally:
        os.close(descriptor)


def _safe_cut(buffer: str) -> int | None:
    """The largest newline no scrubber pattern can straddle, or ``None``.

    Only `bearer` (whitespace-separated) and PEM blocks (`[\\s\\S]*?`) span
    lines, so a newline outside both is a cut point a secret cannot cross.
    """
    end = len(buffer)
    for _ in range(4):
        index = buffer.rfind("\n", 0, end)
        if index < 0:
            return None
        head = buffer[: index + 1]
        if head.count("-----BEGIN ") != head.count("-----END "):
            return None
        if not _DANGLING_BEARER.search(head[-16:]):
            return index + 1
        end = index
    return None


# -- the hardened reader ----------------------------------------------------


def _require_descriptor_traversal() -> None:
    if (
        not hasattr(os, "O_DIRECTORY")
        or not hasattr(os, "O_NOFOLLOW")
        or not hasattr(os, "O_NONBLOCK")
        or os.open not in os.supports_dir_fd
    ):
        raise OSError("descriptor-relative artifact traversal is unavailable")


def _directory_flags() -> int:
    return os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)


def _file_flags() -> int:
    return os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)


def _safe_directory(descriptor: int) -> None:
    """Owner-checked, mode-tolerant: Harbor's mounted trees are ``0777``."""
    directory_stat = os.fstat(descriptor)
    if (
        not stat.S_ISDIR(directory_stat.st_mode)
        or directory_stat.st_uid != os.geteuid()
    ):
        raise OSError("trial artifact is not in a safe directory")


def _safe_file(file_stat: os.stat_result) -> None:
    if (
        not stat.S_ISREG(file_stat.st_mode)
        or file_stat.st_uid != os.geteuid()
        or file_stat.st_nlink != 1
        or stat.S_IMODE(file_stat.st_mode) & 0o022
        or file_stat.st_size > MAX_SOURCE_BYTES
    ):
        raise OSError("trial artifact is not a safe regular file")


def _open_entry(entry: _Entry) -> tuple[int, os.stat_result] | None:
    """Open one catalog entry, or ``None`` when it is absent or unsafe."""
    try:
        _require_descriptor_traversal()
    except OSError:
        return None
    roots: list[int] = []
    try:
        try:
            current = os.open(entry.root, _directory_flags())
        except (FileNotFoundError, NotADirectoryError):
            return None
        roots.append(current)
        _safe_directory(current)
        for segment in entry.segments:
            try:
                current = os.open(segment, _directory_flags(), dir_fd=current)
            except (FileNotFoundError, NotADirectoryError):
                return None
            roots.append(current)
            _safe_directory(current)
        try:
            descriptor = os.open(entry.filename, _file_flags(), dir_fd=current)
        except (FileNotFoundError, IsADirectoryError, NotADirectoryError):
            return None
        try:
            file_stat = os.fstat(descriptor)
            _safe_file(file_stat)
        except BaseException:
            os.close(descriptor)
            raise
        return descriptor, file_stat
    except OSError:
        return None
    finally:
        for root in reversed(roots):
            os.close(root)


def _stat_entry(entry: _Entry) -> os.stat_result | None:
    opened = _open_entry(entry)
    if opened is None:
        return None
    descriptor, file_stat = opened
    os.close(descriptor)
    return file_stat


def _read_tail(descriptor: int, file_stat: os.stat_result) -> tuple[bytes | None, bool]:
    """Read at most ``MAX_ARTIFACT_BYTES`` from the end of an open file.

    Re-``fstat`` afterwards: a file whose identity or size moved under the read
    is refused rather than served half of one document and half of another.
    """
    size = file_stat.st_size
    truncated = size > MAX_ARTIFACT_BYTES
    start = size - MAX_ARTIFACT_BYTES if truncated else 0
    payload = bytearray()
    while len(payload) < size - start:
        chunk = os.pread(
            descriptor,
            min(1024 * 1024, size - start - len(payload)),
            start + len(payload),
        )
        if not chunk:
            break
        payload.extend(chunk)
    verified = os.fstat(descriptor)
    if (verified.st_dev, verified.st_ino) != (file_stat.st_dev, file_stat.st_ino):
        return None, truncated
    _safe_file(verified)
    if len(payload) != size - start:
        return None, truncated
    if truncated:
        # A cut in the middle of a code point would decode to a replacement
        # character at the head of every tail; drop the partial prefix instead.
        payload = bytearray(_drop_partial_prefix(bytes(payload)))
    return bytes(payload), truncated


def _read_exact(descriptor: int, file_stat: os.stat_result) -> bytes | None:
    payload = bytearray()
    while len(payload) < file_stat.st_size:
        chunk = os.pread(
            descriptor,
            min(1024 * 1024, file_stat.st_size - len(payload)),
            len(payload),
        )
        if not chunk:
            break
        payload.extend(chunk)
    verified = os.fstat(descriptor)
    if (verified.st_dev, verified.st_ino, verified.st_size) != (
        file_stat.st_dev,
        file_stat.st_ino,
        file_stat.st_size,
    ):
        return None
    _safe_file(verified)
    return bytes(payload) if len(payload) == file_stat.st_size else None


def _drop_partial_prefix(payload: bytes) -> bytes:
    for offset in range(min(4, len(payload))):
        if payload[offset] & 0xC0 != 0x80:
            return payload[offset:]
    return payload


@_lease_snapshot
def read_retained_reward_details(
    resolved: ResolvedTrialArtifacts,
    *,
    validate: Callable[[], bool] | None = None,
) -> dict[str, Any] | None:
    """Read bounded root/step evidence; refuse incomplete or unsafe collections."""
    collected: dict[str, Any] = {}
    remaining = MAX_ARTIFACT_BYTES
    identities: dict[tuple[str, ...], tuple[int, ...]] = {}

    def identity(info: os.stat_result) -> tuple[int, ...]:
        return (
            info.st_dev,
            info.st_ino,
            info.st_mode,
            info.st_nlink,
            info.st_size,
            info.st_mtime_ns,
            info.st_ctime_ns,
        )

    @contextmanager
    def open_directory(parent: int | None, name: str | Path) -> Iterator[int]:
        descriptor = os.open(name, _directory_flags(), dir_fd=parent)
        try:
            _safe_directory(descriptor)
            yield descriptor
        finally:
            os.close(descriptor)

    def read_detail(parent: int, prefix: str | None, *, optional: bool) -> None:
        nonlocal remaining
        try:
            with open_directory(parent, "verifier") as verifier:
                descriptor = os.open(
                    "reward-details.json", _file_flags(), dir_fd=verifier
                )
        except FileNotFoundError:
            if optional:
                return
            raise
        try:
            file_stat = os.fstat(descriptor)
            _safe_file(file_stat)
            if file_stat.st_size > remaining:
                raise ValueError("reward details exceed the collection limit")
            payload = _read_exact(descriptor, file_stat)
        finally:
            os.close(descriptor)
        if payload is None:
            raise ValueError("reward details changed while reading")
        segments = ("steps", prefix, "verifier") if prefix else ("verifier",)
        identities[segments] = identity(file_stat)
        remaining -= len(payload)
        document = json.loads(scrub(payload.decode("utf-8")))
        if not isinstance(document, dict):
            raise ValueError("reward details must be an object")
        merge_reward_detail_document(collected, document, prefix)

    def finish(root: int) -> dict[str, Any] | None:
        if validate is not None and not validate():
            return None
        for segments, expected in identities.items():
            with ExitStack() as stack:
                parent = root
                for segment in segments:
                    parent = stack.enter_context(open_directory(parent, segment))
                descriptor = os.open(
                    "reward-details.json", _file_flags(), dir_fd=parent
                )
                try:
                    if identity(os.fstat(descriptor)) != expected:
                        return None
                finally:
                    os.close(descriptor)
        return collected or None

    try:
        _require_descriptor_traversal()
        with open_directory(None, resolved.trial_dir) as root:
            read_detail(root, None, optional=True)
            try:
                steps = os.open("steps", _directory_flags(), dir_fd=root)
            except FileNotFoundError:
                return finish(root)
            try:
                _safe_directory(steps)
                names: list[str] = []
                with os.scandir(steps) as entries:
                    for entry in entries:
                        if len(names) >= 1_000 or not entry.is_dir(
                            follow_symlinks=False
                        ):
                            raise ValueError("unsafe or oversized step directory")
                        names.append(entry.name)
                for name in sorted(names):
                    with open_directory(steps, name) as step:
                        read_detail(step, name, optional=False)
            finally:
                os.close(steps)
            return finish(root)
    except (OSError, ValueError, RecursionError):
        return None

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

**A stored tree is read by digest** (SN-U7): each file is bounded by its manifest
size and checked against its content address; nothing is written to this host.

**Every byte served passes ``ge_cli_core.scrubber.scrub``.** The raw transcript is
whatever the agent printed, which routinely includes its own environment.
Publication without the scrubber would widen the secret-leak surface that the
worker's own preview path is careful to close.

**Visibility is the trial's visibility, exactly** (rulings 7, 13-14) --
one shared public-task clause; see :func:`trial_traces_visible_to`.
"""

from __future__ import annotations

import codecs
import hashlib
import io
import json
import logging
import os
import re
import stat
import tarfile
import threading
import tomllib
from bisect import insort
from collections import deque
from collections.abc import (
    Awaitable,
    Callable,
    Generator,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from functools import partial
from itertools import chain
from pathlib import Path, PurePath, PurePosixPath
from typing import IO, Any, Literal
from uuid import UUID

import sqlalchemy as sa
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import raiseload

from ge_api.db.base import uuid_array
from ge_api.db.tables import (
    JobProviderPhase,
    JobSubmission,
    Task,
    Trial,
    TrialTeamMember,
)
from ge_api.performance import measure_stage, record_output_counts
from ge_api.services.display_limits import bounded_json_size
from ge_api.services.job_logs import (
    SCRUBBER_JOB_OPTIONS,
    build_run_scrubber_for_job,
)
from ge_api.services.run_outputs import (
    LIVE_RELAY_PHASE,
    JobOutputReference,
    LaneOutputStorage,
    LaneOutputUnavailable,
    StoredTree,
    job_output_reference,
    load_stored_tree,
    phase_output_digests,
)
from ge_api.services.task_storage import TaskStorageUnreachable
from ge_cli_core.codex_projection import Projection, TailLimitError
from ge_cli_core.file_scrub import (
    FLUSH_CHARS as _FLUSH_CHARS,
)
from ge_cli_core.file_scrub import (
    MAX_BUFFER_CHARS as _MAX_BUFFER_CHARS,
)
from ge_cli_core.file_scrub import (
    MAX_OUTPUT_MEMBER_BYTES,
    classify,
    media_type_of,
    scrubbed_text_chunks,
)
from ge_cli_core.file_scrub import (
    READ_BYTES as _DOWNLOAD_READ_BYTES,
)
from ge_cli_core.file_scrub import (
    SNIFF_BYTES as _SNIFF_BYTES,
)
from ge_cli_core.file_scrub import (
    is_archive as _is_nested_archive,
)
from ge_cli_core.file_scrub import (
    readable_media as _readable_output,
)
from ge_cli_core.harbor.task_instruction import is_step_name
from ge_cli_core.native_projection_registry import (
    SAME_FILE_PROJECTED_AGENTS,
    IncrementalProjector,
    agent_log_name,
    incremental_projector_for,
)
from ge_cli_core.scrubber import (
    canonical_json_length,
    credential_key_name,
    is_sensitive_key,
    scrub,
    scrub_structure,
)
from ge_cli_core.team import TEAM_HARNESS, is_seat_trace
from ge_core.bundle import task_reference_digest
from ge_core.harbor.reward_details import (
    merge_reward_detail_document,
)
from ge_core.harbor.trajectory_metrics import combine_trajectories
from ge_core.harbor.verifier_details import MAX_DETAILS_BYTES, VERIFIER_DETAIL_FORMATS
from ge_core.layer_manifest import LayerEntry, LayerManifestError
from ge_core.live.publisher import MAX_AUTHORITATIVE_BYTES, read_trajectory_source
from ge_core.live.task_log import task_live_log
from ge_core.live_trajectory import (
    LIVE_CONTROL_CAPS,
    LIVE_DIR,
    parse_authoritative,
    safe_trial_directory,
    validate_trial_name,
)
from ge_core.ports.identity import Principal
from ge_core.ports.secrets import SecretStore
from ge_core.ports.storage import ObjectStorage
from ge_core.storage_stream import CorruptObject, ReadBudget, TooLarge, read_exactly
from ge_core.tar_stream import TarMemberSizeMismatch, tar_gz

logger = logging.getLogger(__name__)

#: The same shape ``ge_worker.native_tail`` accepts for an agent transcript.
_AGENT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")

#: The run-folder `phase` that reads the job's agent tree instead of the grader's.
AGENT_PHASE = LIVE_RELAY_PHASE
#: The log a task image build writes beside its trial (`image-build-<role>.jsonl`).
IMAGE_BUILD_LOG = re.compile(r"image-build-[^/]+")

#: The preview window one JSON read returns, so no request holds a whole file.
#: A trace past it is read whole through the streaming `/download` route.
MAX_ARTIFACT_BYTES = 4 * 1024 * 1024

#: A file larger than this is not a trace we are willing to stat, open, and
#: seek through on an API worker thread.
MAX_SOURCE_BYTES = 512 * 1024 * 1024

#: A CLI import's snapshot budget (`store_cli_trial_artifacts`).
DEFAULT_ARTIFACT_SNAPSHOT_MAX_BYTES = 2 * 1024**3
DEFAULT_ARTIFACT_SNAPSHOT_MAX_FILES = 100_000

MAX_OUTPUT_MANIFEST_BYTES = 1024 * 1024
MAX_OUTPUT_ARCHIVE_BYTES = 256 * 1024 * 1024
MAX_OUTPUT_EXPANDED_BYTES = 1024 * 1024 * 1024
MAX_OUTPUT_MEMBERS = 10_000
MAX_OUTPUT_ARCHIVE_HEADER_BYTES = 16 * 1024 * 1024

MAX_TRAJECTORY_STRUCTURE = 100_000
_MAX_TRAJECTORY_DEPTH = 64
_TRAJECTORY_DOWNLOAD_SLOTS = threading.BoundedSemaphore(2)
_JSON_STRUCTURE = re.compile(rb'"(?:[^"\\]++|\\.)*+(?:"|$)|[{}\[\],:]|[^"{}\[\],:]++')

_ARTIFACT_KIND_MEDIA = {
    "agent-transcript": "text/plain",
    "agent-trajectory": "application/json",
    "harbor-log": "text/plain",
    "reward-details": "application/json",
    "task-log": "text/plain",
}


class TrialArtifactMemberRead(BaseModel):
    name: str
    media_type: str
    size_bytes: int
    #: False for a member listed but never served: over the cap, or named as an archive.
    downloadable: bool = True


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
    #: None for a stored tree's file: a layer manifest records no modification time.
    modified_at: datetime | None = None
    #: True when ``size_bytes`` exceeds what one fetch returns, so a client can
    #: say "tail of" rather than presenting a cut file as the whole thing.
    truncated: bool
    members: tuple[TrialArtifactMemberRead, ...] = ()
    #: False for an output these routes do not serve: a binary or compressed file over
    #: the cap, a file past its read bound, or a refused archive, with no member listed.
    downloadable: bool = True
    #: False for a loose output over the cap, or a file past its read bound: no preview.
    previewable: bool = True


class TrialArtifactContent(TrialArtifactRead):
    """Scrubbed text: a trace whole, a retained output's head when truncated."""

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
    root: PurePath
    segments: tuple[str, ...]
    filename: str
    #: The stored tree the entry is read from; None for this host's tree.
    tree: StoredTree | None = None

    @property
    def stored_path(self) -> str:
        """The entry's path inside its stored tree."""
        return PurePosixPath(self.root, *self.segments, self.filename).as_posix()


@dataclass(frozen=True, slots=True)
class ArtifactDownload:
    """One artifact as a stream of scrubbed text, plus what to call the file."""

    name: str
    kind: str
    media_type: str
    filename: str
    chunks: Iterator[str | bytes]
    #: True only for the combined multi-step trace, whose parse holds a process slot.
    deadline: bool = False


class RunCredentialsUnmaskable(RuntimeError):
    """The run's credentials cannot be masked by value, so its files are withheld."""


@dataclass(frozen=True, slots=True)
class ResolvedTrialArtifacts:
    """Where one trial's files are read: this host's tree, or (`tree` set) its
    stored tree, whose `trial_dir` and `job_dir` are paths inside it."""

    trial_id: UUID
    trial_dir: PurePath
    job_dir: PurePath
    agent_name: str
    tree: StoredTree | None = None
    #: The lane bucket client the resolve opened; `aclose` releases it.
    reference: JobOutputReference | None = None
    #: Masks what is served: the run's exact credential scrubber when resolved with a
    #: secret store (TM-03), else the shape-only `scrub`.
    scrubber: Callable[[str], str] = scrub
    #: The owning job's purge fact when it was loaded; a purged tree still resolves.
    purged: bool = False
    #: Whether per-seat team traces (`agent/<seat>/trajectory.json` and steps) resolve.
    team_members_enabled: bool = False
    #: The log its task names (ADR-0097), for a request that asks for it, and the tree
    #: that holds it: the agent phase's, or the run a regrade graded; None for this one.
    task_log: str | None = None
    log_run: ResolvedTrialArtifacts | None = None
    #: Outage from locating the optional second tree for `task_log`; omitted from
    #: listings, raised on direct read or download of that named log.
    task_log_unavailable: tuple[str, LaneOutputUnavailable] | None = None

    async def aclose(self) -> None:
        """Release both bucket clients; an error on the first never skips the second."""
        second = (
            None
            if self.log_run is None or self.log_run.reference is self.reference
            else self.log_run.reference
        )
        try:
            if self.reference is not None:
                await self.reference.close()
        finally:
            if second is not None:
                await second.close()


#: Resolves one trial's artifacts for a backfill: an admin read with the stores wired.
Resolve = Callable[[UUID], Awaitable[ResolvedTrialArtifacts | None]]


class _LocalFile:
    """A descriptor-safe open file of this host's tree (see `_open_local`)."""

    def __init__(self, descriptor: int, file_stat: os.stat_result) -> None:
        """Hold the open descriptor and its stat."""
        self.descriptor = descriptor
        self.stat = file_stat
        self.size = file_stat.st_size
        self.modified_at: datetime | None = datetime.fromtimestamp(
            file_stat.st_mtime, tz=UTC
        )

    def __enter__(self) -> _LocalFile:
        """This file, for `with`."""
        return self

    def __exit__(self, *_exc: object) -> None:
        """Close the descriptor."""
        self.close()

    def close(self) -> None:
        """Close the descriptor; a second close is a no-op."""
        if self.descriptor >= 0:
            os.close(self.descriptor)
            self.descriptor = -1

    def read_exact(self) -> bytes | None:
        """The whole file, or None when it changed while being read."""
        return _read_exact(self.descriptor, self.stat)

    def read_tail(self) -> tuple[bytes | None, bool]:
        """At most `MAX_ARTIFACT_BYTES` from the end, and whether it was cut."""
        return _read_tail(self.descriptor, self.stat)

    def head(self, size: int) -> bytes:
        """The first *size* bytes, for sniffing."""
        return os.pread(self.descriptor, size, 0)

    def chunks(self) -> Iterator[bytes]:
        """The file forwards, up to the size it had when opened."""
        offset = 0
        while offset < self.size:
            chunk = os.pread(
                self.descriptor, min(_DOWNLOAD_READ_BYTES, self.size - offset), offset
            )
            if not chunk:
                return
            offset += len(chunk)
            yield chunk

    def reader(self) -> IO[bytes]:
        """A forward stream of the file that the caller closes."""
        return os.fdopen(os.dup(self.descriptor), "rb")

    def unchanged(self) -> bool:
        """Whether the file is still the one that was opened, and still safe."""
        verified = os.fstat(self.descriptor)
        if (verified.st_dev, verified.st_ino, verified.st_size) != (
            self.stat.st_dev,
            self.stat.st_ino,
            self.stat.st_size,
        ):
            return False
        _safe_file(verified)
        return True


class _CorruptStoredFile(OSError):
    """A stored file's bytes do not match its digest: readers treat it as unreadable."""


class _OutageGuard(io.RawIOBase):
    """A stored object's reads: a store fault is `LaneOutputUnavailable`, a digest
    mismatch `_CorruptStoredFile`, and a missing object stays `FileNotFoundError`."""

    def __init__(self, raw: IO[bytes]) -> None:
        """Guard the stream *raw*."""
        super().__init__()
        self._raw = raw

    def readable(self) -> bool:
        """This reader only reads."""
        return True

    def readinto(self, target: bytearray | memoryview) -> int:  # type: ignore[override]
        """Fill *target* from the stored object."""
        try:
            return self._raw.readinto(target)  # type: ignore[attr-defined]
        except FileNotFoundError:
            raise
        except CorruptObject as exc:
            logger.warning("stored trial file failed its digest: %s", exc)
            raise _CorruptStoredFile(str(exc)) from exc
        except Exception as exc:
            raise LaneOutputUnavailable("a stored file could not be read") from exc


class _StoredFile:
    """A stored tree's file, read by digest: bounded by the manifest's size and
    checked against the content address whenever it is read to the end."""

    modified_at: datetime | None = None

    def __init__(self, storage: ObjectStorage, entry: LayerEntry) -> None:
        """A stored file read by *entry*'s digest and size."""
        assert entry.digest is not None
        self.storage = storage
        self.digest = entry.digest
        self.size = entry.size or 0

    def __enter__(self) -> _StoredFile:
        """This file, for `with`."""
        return self

    def __exit__(self, *_exc: object) -> None:
        """Nothing to release."""
        self.close()

    def close(self) -> None:
        """Nothing is held between reads."""

    def reader(self) -> IO[bytes]:
        """A verifying forward stream: `CorruptObject` at end of a bad object."""
        raw = self.storage.open_reader(self.digest, expected_size=self.size)
        return io.BufferedReader(_OutageGuard(raw), buffer_size=_DOWNLOAD_READ_BYTES)

    def read_exact(self) -> bytes:
        """The whole object, verified."""
        with self.reader() as source:
            try:
                return read_exactly(source, self.size)
            except CorruptObject as exc:
                raise _CorruptStoredFile(str(exc)) from exc

    def read_tail(self) -> tuple[bytes, bool]:
        """The object's last `MAX_ARTIFACT_BYTES`: one ranged read, unverified,
        like `head` (a preview window, never a download)."""
        if self.size <= MAX_ARTIFACT_BYTES:
            return self.read_exact(), False
        try:
            window = self.storage.read_range(
                self.digest, self.size - MAX_ARTIFACT_BYTES, self.size - 1
            )
        except FileNotFoundError:
            raise
        except Exception as exc:
            raise LaneOutputUnavailable("a stored file could not be read") from exc
        return _drop_partial_prefix(window), True

    def head(self, size: int) -> bytes:
        """The first *size* bytes, for sniffing; one ranged read, not verified."""
        count = min(size, self.size)
        if count == 0:
            return b""
        raw = self.storage.open_reader(
            self.digest, expected_size=self.size, chunk_bytes=count
        )
        with _OutageGuard(raw) as source:
            return source.read(count)

    def chunks(self) -> Iterator[bytes]:
        """The object forwards, verified once the last chunk is read."""
        with self.reader() as source:
            while chunk := source.read(_DOWNLOAD_READ_BYTES):
                yield chunk

    def unchanged(self) -> bool:
        """A stored object cannot change; reading it to the end verified it."""
        return True


_Opened = _LocalFile | _StoredFile


def trial_traces_visible_to(principal: Principal) -> sa.ColumnElement[bool]:
    """Authorize traces while leaving purged jobs to the reader's empty response."""
    from ge_api.services.visibility import trial_readable_to

    return trial_readable_to(principal)


async def open_job_trial(
    located: JobOutputReference,
    *,
    trial_id: UUID,
    trial_name: str,
    agent_name: str,
    before_io: Callable[[], Awaitable[None]] | None = None,
    absent: Path | None = None,
) -> ResolvedTrialArtifacts | None:
    """Open *trial_name* in *located*, this host's tree or the stored one; an absent
    stored tree is a miss, an owned lane's outage raises (445 B7)."""
    try:
        validate_trial_name(trial_name)
    except ValueError:
        await located.close()
        return None
    if located.local is not None:
        try:
            trial_dir = safe_trial_directory(located.local, trial_name)
            output = located.local.resolve()
            # CLI snapshots store Harbor logs at the output root; runner outputs
            # use the ordinary `<job>/jobs/<id>` shape.
            job_dir = (
                output if (output / "harbor.log").is_file() else output.parent.parent
            )
        except (OSError, ValueError):
            return None
        return ResolvedTrialArtifacts(trial_id, trial_dir, job_dir, agent_name)
    if before_io is not None:
        # Object I/O only from here: the pooled connection is not held across it.
        await before_io()
    try:
        tree = await load_stored_tree(located)
    except FileNotFoundError:
        await located.close()
        if absent is None:
            return None
        return await open_job_trial(
            JobOutputReference(absent, None),
            trial_id=trial_id,
            trial_name=trial_name,
            agent_name=agent_name,
        )
    except (CorruptObject, LayerManifestError, TooLarge) as exc:
        await located.close()
        if located.owned:
            raise LaneOutputUnavailable(
                f"the job's bucket could not be read: {type(exc).__name__}"
            ) from exc
        logger.warning("stored trial tree manifest was refused", exc_info=True)
        return None
    except Exception as exc:  # noqa: BLE001 -- a store read fault is an outage
        await located.close()
        raise LaneOutputUnavailable(
            f"the job's bucket could not be read: {type(exc).__name__}"
        ) from exc
    if tree is None:
        return None  # a stored tree with no store configured to read it from
    output_path = PurePosixPath(located.subpath or ".")
    has_log = tree.file((output_path / "harbor.log").as_posix()) is not None
    return ResolvedTrialArtifacts(
        trial_id=trial_id,
        trial_dir=output_path / trial_name,
        job_dir=output_path if has_log else output_path.parent.parent,
        agent_name=agent_name,
        tree=tree,
        reference=located,
    )


async def resolve_job_trial(
    session: AsyncSession,
    job: JobSubmission,
    *,
    trial_id: UUID,
    trial_name: str,
    agent_name: str,
    storage: ObjectStorage | None = None,
    lane_output_storage: LaneOutputStorage | None = None,
    phases: tuple[str, ...] | None = None,
    phase_rows: list[tuple[str, str | None]] | None = None,
    before_io: Callable[[], Awaitable[None]] | None = None,
    output_dir_copy: bool = True,
) -> ResolvedTrialArtifacts | None:
    """445: one trial of *job*, local tree or lane bucket, sliced and read lazily; a
    missing stored tree falls back to `output_dir` only with *output_dir_copy*."""
    located = await job_output_reference(
        session,
        job,
        default_storage=storage,
        lane_output_storage=lane_output_storage,
        trial_name=trial_name,
        trace_file_cap=MAX_SOURCE_BYTES,
        output_file_cap=MAX_OUTPUT_ARCHIVE_BYTES,
        phase_rows=phase_rows,
        **({"phases": phases} if phases is not None else {}),
    )
    if located is None:
        return None
    return await open_job_trial(
        located,
        trial_id=trial_id,
        trial_name=trial_name,
        agent_name=agent_name,
        before_io=before_io,
        absent=Path(job.output_dir) if job.output_dir and output_dir_copy else None,
    )


async def owned_run_folder_trial(
    session: AsyncSession, principal: Principal, trial_id: UUID
) -> Trial | None:
    """The trial when *principal* may read its run folder (its submitter or an admin,
    and not foreign private skill evidence); None otherwise."""
    from ge_api.services.visibility import trial_readable_to, viewer_owns

    trial = await session.scalar(
        sa.select(Trial).where(Trial.trial_id == trial_id, trial_readable_to(principal))
    )
    return trial if trial is not None and viewer_owns(trial, principal) else None


async def resolve_trial_artifacts(
    session: AsyncSession,
    principal: Principal,
    trial_id: UUID,
    *,
    trial: Trial | None = None,
    storage: ObjectStorage | None = None,
    original_storage: ObjectStorage | None = None,
    lane_output_storage: LaneOutputStorage | None = None,
    secrets: SecretStore | None,
    phase: str | None = None,
    task_storage: ObjectStorage | None = None,
) -> ResolvedTrialArtifacts | None:
    """Authorize *trial_id* (or reuse *trial*), locate its tree, mask with its run's
    credentials, and add its task's log given *task_storage*; None if absent."""
    if trial is None:
        trial = (
            await owned_run_folder_trial(session, principal, trial_id)
            if phase is not None
            else await session.scalar(
                sa.select(Trial).where(
                    Trial.trial_id == trial_id, trial_traces_visible_to(principal)
                )
            )
        )
    if trial is None or trial.job_id is None:
        return None
    locate = partial(
        locate_trial_artifacts,
        session,
        storage=storage,
        original_storage=original_storage,
        lane_output_storage=lane_output_storage,
    )
    if secrets is None:
        log_trial: Trial | None = None
        task_log: str | None = None
        if task_storage is not None:
            log_trial = await _log_trial(session, principal, trial)
            if log_trial is not None:
                task_log = await trial_task_log(session, log_trial, task_storage)
        resolved = await locate(trial, phase=phase)
        if resolved is None:
            return None
        try:
            if task_log is not None and log_trial is not None:
                resolved = await _attach_task_log(
                    resolved,
                    trial=trial,
                    log_trial=log_trial,
                    task_log=task_log,
                    locate_agent=partial(locate, log_trial, phase=AGENT_PHASE),
                    locate_root=partial(locate, log_trial),
                )
        except BaseException:
            await resolved.aclose()
            raise
        return resolved
    # Load once with only the two relationships the scrubber walks.
    job = await session.get(
        JobSubmission,
        trial.job_id,
        populate_existing=True,
        options=SCRUBBER_JOB_OPTIONS,
    )
    if job is None or job.output_dir is None:
        return None
    purged = job.purged_at is not None
    log_trial, task_log = None, None
    if task_storage is not None:
        log_trial = await _log_trial(session, principal, trial, job=job)
        if log_trial is not None:
            task_log = await trial_task_log(
                session,
                log_trial,
                task_storage,
                job=job if log_trial is trial else None,
            )
    located = await _locate_job_trial(
        session,
        trial,
        job,
        storage=storage,
        original_storage=original_storage,
        lane_output_storage=lane_output_storage,
        phase=phase,
    )
    if located is None:
        return None
    resolved = replace(located, purged=purged)
    try:
        if task_log is not None and log_trial is not None:
            locate_agent = (
                partial(
                    _locate_job_trial,
                    session,
                    trial,
                    job,
                    storage=storage,
                    original_storage=original_storage,
                    lane_output_storage=lane_output_storage,
                    phase=AGENT_PHASE,
                )
                if log_trial is trial
                else partial(locate, log_trial, phase=AGENT_PHASE)
            )
            resolved = await _attach_task_log(
                resolved,
                trial=trial,
                log_trial=log_trial,
                task_log=task_log,
                locate_agent=locate_agent,
                locate_root=partial(locate, log_trial),
            )
        # Review (STA-1624, a regrade's log misses its run's keys), shown invalid: this
        # joins those of `source_agent_job_id`, which `retry_grading_job` always sets.
        scrubber = await build_run_scrubber_for_job(
            session, secrets, job, before_io=session.close
        )
        # Review (PR 1899), shown invalid: a local tree keeps the session, as on `main`,
        # where `open_job_trial` releases it only before object I/O. No production lane
        # keeps a trial on this host (`okf/architectures/lane-contract.md`).
        if scrubber is not None and (
            resolved.tree is not None
            or (resolved.log_run is not None and resolved.log_run.tree is not None)
        ):
            # Close again in case a rare SecretNotFound or legacy capture fallback
            # re-opened the session during masking.
            await session.close()
    except BaseException:
        # A cancelled request leaves here too, and the tree's store is already open.
        await resolved.aclose()
        raise
    if scrubber is None:
        # Review (2026-11-15), shown invalid: withholding a run whose keys were revoked
        # is the rule the log and transcript routes already keep; pattern-only text
        # would serve a revoked key with no known prefix as written.
        await resolved.aclose()
        raise RunCredentialsUnmaskable(
            "files withheld: the run's credentials cannot be masked"
        )
    return replace(resolved, scrubber=scrubber)


async def _attach_task_log(
    resolved: ResolvedTrialArtifacts,
    *,
    trial: Trial,
    log_trial: Trial,
    task_log: str,
    locate_agent: Callable[[], Awaitable[ResolvedTrialArtifacts | None]],
    locate_root: Callable[[], Awaitable[ResolvedTrialArtifacts | None]],
) -> ResolvedTrialArtifacts:
    """Attach *task_log* from its optional second tree; record a lane outage on that
    tree instead of falling back to *resolved* or failing listings."""
    try:
        # A remote grader copies no log; the agent phase tree holds it.
        log_run = await locate_agent()
        if log_run is None and log_trial is not trial:
            log_run = await locate_root()
    except LaneOutputUnavailable as exc:
        logger.warning(
            "task log tree for trial %s unavailable: %s", trial.trial_id, exc
        )
        return replace(resolved, task_log_unavailable=(task_log, exc))
    if log_run is not None or log_trial is trial:
        return replace(resolved, task_log=task_log, log_run=log_run)
    return resolved


async def _readable_log_trial(
    session: AsyncSession,
    principal: Principal,
    trial_id: UUID,
    job_id: UUID | None,
) -> Trial | None:
    """Return *trial_id* of *job_id* only when *principal* passes trial privacy and
    the run-log ACL (`job_logs_readable_to`), never board or public-task grants."""
    from ge_api.services.visibility import job_logs_readable_to, trial_evidence_allowed

    if job_id is None:
        return None
    asked = sa.select(sa.cast(sa.literal(job_id), sa.Uuid()).label("job_id"))
    return await session.scalar(
        sa.select(Trial)
        .join(JobSubmission, JobSubmission.job_id == Trial.job_id)
        .where(
            Trial.trial_id == trial_id,
            Trial.job_id == job_id,
            trial_evidence_allowed(principal),
            job_logs_readable_to(principal, asked),
        )
    )


def _external_ref_has_regrade_source(external_ref: str | None) -> bool:
    """Whether *external_ref* names a regrade source job on its own."""
    if not external_ref:
        return False
    try:
        parsed = json.loads(external_ref)
    except (ValueError, TypeError):
        return False
    return isinstance(parsed, dict) and bool(parsed.get("regrade_source_job_id"))


async def _proven_log_trial(
    session: AsyncSession,
    principal: Principal,
    trial: Trial,
    source_job_id: UUID,
    provenance: Mapping[str, Any] | None,
    *,
    root_trial: Trial | None = None,
) -> Trial | None:
    """Return the persisted source trial proven by *provenance* when *principal* may
    read that exact `(source_job_id, trial_id)` run's logs, else None."""
    from ge_api.services.regrade import proven_source_identity

    identity = proven_source_identity(source_job_id, provenance)
    if identity is None:
        return None
    proven_job_id, proven_trial_id = identity
    excluded = (trial,) if root_trial is None else (trial, root_trial)
    if any(
        proven_job_id == other.job_id or proven_trial_id == other.trial_id
        for other in excluded
    ):
        return None
    return await _readable_log_trial(session, principal, proven_trial_id, proven_job_id)


async def _log_trial(
    session: AsyncSession,
    principal: Principal,
    trial: Trial,
    *,
    job: JobSubmission | None = None,
) -> Trial | None:
    """The trial whose run wrote *trial*'s log: a regrade's graded root or proven
    source trial when *principal* may read both runs, else *trial* for a direct run."""
    from ge_api.services.regrade import proven_source_identity, resolve_regrade_roots

    if (
        await _readable_log_trial(session, principal, trial.trial_id, trial.job_id)
        is None
    ):
        return None
    if job is not None and job.job_id == trial.job_id:
        graded = job.retry_of_trial_id
        source_job_id = job.source_agent_job_id
        provenance = job.source_agent_provenance
        external_ref = job.external_ref
    else:
        row = (
            await session.execute(
                sa.select(
                    JobSubmission.retry_of_trial_id,
                    JobSubmission.source_agent_job_id,
                    JobSubmission.source_agent_provenance,
                    JobSubmission.external_ref,
                ).where(JobSubmission.job_id == trial.job_id)
            )
        ).one_or_none()
        if row is None:
            return None
        graded, source_job_id, provenance, external_ref = row
    if graded is None:
        if source_job_id is not None:
            return await _proven_log_trial(
                session, principal, trial, source_job_id, provenance
            )
        if _external_ref_has_regrade_source(external_ref):
            return None
        return trial
    roots = await resolve_regrade_roots(session, [trial], check_source=False)
    root = roots[trial.trial_id]
    if root.cyclic:
        return None
    root_trial = root.trial
    if root.source_agent_job_id is not None:
        # Only return an original log that `build_run_scrubber_for_job` also scrubs.
        if source_job_id != root.source_agent_job_id:
            return None
        root_provenance = (
            provenance
            if root_trial.trial_id == trial.trial_id
            else await session.scalar(
                sa.select(JobSubmission.source_agent_provenance).where(
                    JobSubmission.job_id == root_trial.job_id
                )
            )
        )
        if provenance is not None and proven_source_identity(
            source_job_id, provenance
        ) != proven_source_identity(root.source_agent_job_id, root_provenance):
            return None
        return await _proven_log_trial(
            session,
            principal,
            trial,
            root.source_agent_job_id,
            root_provenance,
            root_trial=root_trial,
        )
    if root_trial.trial_id == trial.trial_id:
        return None
    return await _readable_log_trial(
        session, principal, root_trial.trial_id, root_trial.job_id
    )


async def trial_task_log(
    session: AsyncSession,
    trial: Trial,
    storage: ObjectStorage,
    *,
    job: JobSubmission | None = None,
) -> str | None:
    """The log the version *trial* ran names, or None. An import whose version is
    unknown, or a version that cannot be read, names none."""
    from ge_api.services.imported_runs import run_version
    from ge_api.services.regrade import RegradeEligibilityUnavailable, stored_task_toml
    from ge_api.services.task_display import stored_task_display

    if trial.task_id is None:
        return None
    if trial.job_id is not None and job is not None and job.job_id == trial.job_id:
        imported = job.imported_history
    elif trial.job_id is not None:
        imported = await session.scalar(
            sa.select(JobSubmission.imported_history).where(
                JobSubmission.job_id == trial.job_id
            )
        )
    else:
        imported = None
    if run_version(imported, 1) is None:
        return None
    task = await session.get(Task, trial.task_id, options=[raiseload("*")])
    if task is None:
        return None
    display = await stored_task_display(session, task)
    if display is not None:
        text: str | None = display[1]
    else:
        await session.close()  # The bundle is object I/O.
        try:
            text = await stored_task_toml(task, storage=storage)
        except (TaskStorageUnreachable, RegradeEligibilityUnavailable) as error:
            logger.warning("live log name of trial %s: %s", trial.trial_id, error)
            return None
    try:
        return task_live_log(tomllib.loads(text or ""))
    except (tomllib.TOMLDecodeError, RecursionError):
        return None


def regraded_source(trial: Trial) -> str | None:
    """The folder name of the trial Harbor regraded into *trial* (its own
    `config.source_trial.path`), or None for a trial no regrade produced."""
    config = (trial.harbor_payload or {}).get("config")
    source = config.get("source_trial") if isinstance(config, dict) else None
    path = source.get("path") if isinstance(source, dict) else None
    return PurePosixPath(path).name or None if isinstance(path, str) else None


async def _agent_phase_rows(
    session: AsyncSession, trial: Trial, job: JobSubmission | None
) -> tuple[str | None, list[tuple[str, str | None]]]:
    """Return the regraded agent-tree folder name and its fetched phase rows."""
    name = regraded_source(trial)
    if name is None or job is None or job.output_dir is None:
        return None, []
    rows = await session.execute(
        sa.select(JobProviderPhase.phase, JobProviderPhase.output_digest).where(
            JobProviderPhase.job_id == job.job_id
        )
    )
    phase_rows = list(rows.tuples())
    digests = phase_output_digests(job, phase_rows)
    return (name if digests.get(AGENT_PHASE) else None), phase_rows


async def agent_phase_source(
    session: AsyncSession, trial: Trial, job: JobSubmission | None
) -> str | None:
    """#2281: the agent-tree folder *trial*'s grader regraded, when *job* shipped
    that agent tree; a failed image build leaves its log only there."""
    source, _ = await _agent_phase_rows(session, trial, job)
    return source


def _cli_evidence_projection(job: JobSubmission) -> dict[str, Any] | None:
    """The configuration for a CLI import that retained a private original."""
    projection = (job.harbor_job_config or {}).get("_cli_evidence_projection")
    if (
        isinstance(projection, dict)
        and projection.get("policy") == "numeric-grading-v1"
    ):
        return projection
    return None


def has_trial_snapshot_reference(job: JobSubmission) -> bool:
    """Whether the job names a CLI snapshot or a retained original."""
    return (
        task_reference_digest(job.output_dir or "") is not None
        or _cli_evidence_projection(job) is not None
    )


async def locate_trial_artifacts(
    session: AsyncSession,
    trial: Trial,
    *,
    storage: ObjectStorage | None = None,
    original_storage: ObjectStorage | None = None,
    lane_output_storage: LaneOutputStorage | None = None,
    phase: str | None = None,
) -> ResolvedTrialArtifacts | None:
    """Locate an already authorized trial's trace tree, or with *phase* `agent` the
    agent-tree folder its grader regraded; the caller checks access."""
    if trial.job_id is None:
        return None
    # Finding files reads no side table of the job, and each one costs a query.
    # Review (2026-12-24, the slim job stays for later loads), shown invalid: a session
    # holds rows weakly and this one is not returned, so a later `get` loads it whole.
    job = await session.get(JobSubmission, trial.job_id, options=[raiseload("*")])
    if job is None or job.output_dir is None:
        return None
    # Read now: the locate below closes the session before any object I/O.
    purged = job.purged_at is not None
    located = await _locate_job_trial(
        session,
        trial,
        job,
        storage=storage,
        original_storage=original_storage,
        lane_output_storage=lane_output_storage,
        phase=phase,
    )
    return None if located is None else replace(located, purged=purged)


def trial_has_team_members_sql(
    trial_id: sa.SQLColumnExpression[UUID] | UUID,
) -> sa.ColumnElement[bool]:
    """Whether *trial_id* has `TrialTeamMember` rows, correlated to `Trial`."""
    stmt = sa.exists().where(TrialTeamMember.trial_id == trial_id)
    return stmt.correlate(Trial) if not isinstance(trial_id, UUID) else stmt


async def trial_is_team(session: AsyncSession, trial: Trial) -> bool:
    """True for `team-harness` or any persisted `TrialTeamMember` row."""
    if trial.agent_name == TEAM_HARNESS:
        return True
    return bool(
        await session.scalar(sa.select(trial_has_team_members_sql(trial.trial_id)))
    )


async def trials_with_team_members(
    session: AsyncSession, trial_ids: Sequence[UUID]
) -> set[UUID]:
    """Subset of *trial_ids* with persisted `TrialTeamMember` rows, in one bind."""
    if not trial_ids:
        return set()
    return set(
        await session.scalars(
            sa.select(TrialTeamMember.trial_id)
            .where(TrialTeamMember.trial_id == sa.any_(uuid_array(trial_ids)))
            .distinct()
        )
    )


async def team_member_inventory(
    session: AsyncSession, trial_ids: Sequence[UUID]
) -> dict[UUID, tuple[TrialTeamMember, ...]]:
    """Persisted `TrialTeamMember` rows per trial in one UUID-array bind."""
    if not trial_ids:
        return {}
    rows = await session.scalars(
        sa.select(TrialTeamMember)
        .where(TrialTeamMember.trial_id == sa.any_(uuid_array(trial_ids)))
        .order_by(TrialTeamMember.trial_id, TrialTeamMember.seat_name)
    )
    grouped: dict[UUID, list[TrialTeamMember]] = {}
    for row in rows:
        grouped.setdefault(row.trial_id, []).append(row)
    return {trial_id: tuple(items) for trial_id, items in grouped.items()}


def _team_members_enabled(resolved: ResolvedTrialArtifacts) -> bool:
    """Whether *resolved* serves per-seat team traces."""
    return resolved.team_members_enabled or resolved.agent_name == TEAM_HARNESS


async def _locate_job_trial(
    session: AsyncSession,
    trial: Trial,
    job: JobSubmission,
    *,
    storage: ObjectStorage | None,
    original_storage: ObjectStorage | None,
    lane_output_storage: LaneOutputStorage | None,
    phase: str | None,
) -> ResolvedTrialArtifacts | None:
    """Open *trial*'s tree in its loaded *job*: the agent phase, a retained CLI
    original, or the job's own output."""
    trial_id = trial.trial_id
    team_enabled = await trial_is_team(session, trial)

    def _with_team(
        resolved: ResolvedTrialArtifacts | None,
    ) -> ResolvedTrialArtifacts | None:
        """Set `team_members_enabled` on *resolved* when this trial has team traces."""
        if resolved is None or not team_enabled or resolved.team_members_enabled:
            return resolved
        return replace(resolved, team_members_enabled=True)

    if phase is not None:
        source, phase_rows = await _agent_phase_rows(session, trial, job)
        if phase != AGENT_PHASE or source is None:
            return None
        return _with_team(
            await resolve_job_trial(
                session,
                job,
                trial_id=trial_id,
                trial_name=source,
                agent_name=trial.agent_name,
                storage=storage,
                lane_output_storage=lane_output_storage,
                phases=(AGENT_PHASE,),
                phase_rows=phase_rows,
                before_io=session.close,
                # A split job's `output_dir` is the grader tree, never this agent tree.
                output_dir_copy=False,
            )
        )
    trial_name = trial.trial_name
    agent_name = trial.agent_name
    # Previously imported numeric projections retain the complete original.
    # Serve it under the same trial authorization, without rewriting provenance.
    projection = _cli_evidence_projection(job)
    if projection is not None and storage is not None:
        if job.purged_at is not None:
            return None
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
                    # A retained CLI original is a whole snapshot, never a slice;
                    # one that cannot be read falls back to the projection.
                    try:
                        opened = await open_job_trial(
                            JobOutputReference(None, candidate, original),
                            trial_id=trial_id,
                            trial_name=trial_name,
                            agent_name=agent_name,
                        )
                    except LaneOutputUnavailable:
                        logger.warning(
                            "retained original could not be read", exc_info=True
                        )
                        break
                    if opened is not None:
                        return _with_team(opened)
                    break
    return _with_team(
        await resolve_job_trial(
            session,
            job,
            trial_id=trial_id,
            trial_name=trial_name,
            agent_name=agent_name,
            storage=storage,
            lane_output_storage=lane_output_storage,
            before_io=session.close,
        )
    )


def trial_present(resolved: ResolvedTrialArtifacts) -> bool:
    """Whether the trial's directory exists in its tree. Blocking."""
    if resolved.tree is None:
        return Path(resolved.trial_dir).is_dir()
    prefix = f"{resolved.trial_dir.as_posix()}/"
    return any(path.startswith(prefix) for path in resolved.tree.entries)


def _agent_trajectory_entries(
    resolved: ResolvedTrialArtifacts,
    *,
    mode: Literal["combined", "list", "first"] = "combined",
) -> list[_Entry]:
    """Bound combined reads while keeping individual step files discoverable."""
    names: set[str] = set()
    if resolved.tree is not None:
        prefix = f"{resolved.trial_dir.as_posix()}/steps/"
        for path in resolved.tree.entries:
            if path.startswith(prefix):
                names.add(path[len(prefix) :].split("/")[0])
                if mode == "first":
                    break
                if mode == "combined" and len(names) > 1_000:
                    return []
    else:
        with (
            suppress(OSError),
            os.scandir(Path(resolved.trial_dir) / "steps") as entries,
        ):
            # Count raw entries before filtering for a combined read.
            for index, entry in enumerate(entries):
                if mode == "combined" and index >= 1_000:
                    return []
                if entry.is_dir(follow_symlinks=False):
                    names.add(entry.name)
                    if mode == "first":
                        break
    return _step_entries(resolved, names)


def _step_entries(resolved: ResolvedTrialArtifacts, names: set[str]) -> list[_Entry]:
    """Build the root or sequential trajectories from the discovered step names."""
    directories = (
        [f"steps/{name}/agent" for name in sorted(names)] if names else ["agent"]
    )
    return [
        _Entry(
            name=f"{directory}/trajectory.json",
            kind="agent-trajectory",
            root=resolved.trial_dir,
            segments=tuple(directory.split("/")),
            filename="trajectory.json",
            tree=resolved.tree,
        )
        for directory in directories
    ]


#: What listing a folder and each name in it count as: 20 us and 0.8, where 1 KiB of a
#: session takes 76 (2026-12-30).
LIST_FOLDER_BYTES, LIST_NAME_BYTES = 512, 16


def agent_paths(
    resolved: ResolvedTrialArtifacts,
    budget: ReadBudget | None = None,
    homes: Iterable[tuple[str, ...]] = (("agent",), ("steps",)),
) -> Iterator[str]:
    """The path in the trial of each file under `agent/` and `steps/`, or on disk under
    *homes* alone, following no link and charged to *budget*. Blocking."""
    if resolved.tree is not None:
        base = PurePosixPath(resolved.trial_dir).as_posix() + "/"
        for path in resolved.tree.entries:
            if path.startswith((f"{base}agent/", f"{base}steps/")):
                if budget is not None:
                    budget.take(LIST_NAME_BYTES)
                yield path.removeprefix(base)
        return
    for home in homes:
        opened: list[int] = []
        with suppress(OSError):
            try:
                opened.append(os.open(resolved.trial_dir, _directory_flags()))
                for name in home:
                    folder = os.open(name, _directory_flags(), dir_fd=opened[-1])
                    opened.append(folder)
                if budget is not None:
                    budget.take(LIST_FOLDER_BYTES)
                yield from _folder_paths(opened[-1], "/".join(home), budget)
            finally:
                for folder in opened:
                    os.close(folder)


def _folder_paths(opened: int, folder: str, budget: ReadBudget | None) -> Iterator[str]:
    """The path of each file under the *opened* folder. Each entry is charged before the
    next one is read, a folder that is listed too also for that."""
    below: list[str] = []
    deeper = folder.count("/") + 1 < _MAX_RUN_DEPTH
    with os.scandir(opened) as entries:
        for entry in entries:
            nested = entry.is_dir(follow_symlinks=False)
            if budget is not None:
                listed = nested and deeper
                budget.take(LIST_NAME_BYTES + LIST_FOLDER_BYTES * listed)
            if not nested:
                yield f"{folder}/{entry.name}"
            elif deeper:
                below.append(entry.name)
    for name in below:
        with suppress(OSError):
            inner = os.open(name, _directory_flags(), dir_fd=opened)
            try:
                yield from _folder_paths(inner, f"{folder}/{name}", budget)
            finally:
                os.close(inner)


def agent_files(
    resolved: ResolvedTrialArtifacts,
    step_names: list[str] | None,
    pattern: re.Pattern[str],
    suffixes: tuple[str, ...],
    max_bytes: int,
) -> Iterator[list[bytes]]:
    """Read each file whose path under a step's `agent/`, or the root one, matches
    *pattern*, once per suffix; an absent or unsafe one is empty. Blocking."""
    homes: list[tuple[str, ...]]
    if step_names:
        homes = [("steps", name, "agent") for name in step_names if is_step_name(name)]
    else:
        homes = [entry.segments for entry in _agent_trajectory_entries(resolved)]
    found: dict[tuple[str, ...], list[str]] = {home: [] for home in homes}
    depth = max(map(len, found), default=0)
    for path in agent_paths(resolved, homes=found):
        *folders, file = path.split("/", depth)
        if tuple(folders) in found and pattern.fullmatch(file):
            found[tuple(folders)].append(file)
    for home, files in found.items():
        yield from _read_agent_files(resolved, home, files, suffixes, max_bytes)


def _read_agent_files(
    resolved: ResolvedTrialArtifacts,
    home: tuple[str, ...],
    files: Iterable[str],
    suffixes: tuple[str, ...],
    max_bytes: int,
    budget: ReadBudget | None = None,
) -> Iterator[list[bytes]]:
    """The bytes of each of *files* under *home*, once per suffix."""
    for file in files:
        *folders, filename = file.split("/")
        entry = _Entry(
            name="/".join((*home, file)),
            kind="agent-session",
            root=resolved.trial_dir,
            segments=(*home, *folders),
            filename=filename,
            tree=resolved.tree,
        )
        yield [
            _read_whole(replace(entry, filename=filename + suffix), max_bytes, budget)
            for suffix in suffixes
        ]


def _read_whole(
    entry: _Entry, max_bytes: int, budget: ReadBudget | None = None
) -> bytes:
    """An entry's bytes, empty when it is absent or unsafe; a ValueError when it is
    over *max_bytes* or the *budget*, or changed during the read."""
    if (opened := _open_entry(entry)) is None:
        return b""
    with opened:
        if opened.size > max_bytes:
            raise TooLarge("agent_file_limit")
        if budget is not None:
            budget.take(max(opened.size, budget.least))
        data = opened.read_exact()
    if data is None:
        raise ValueError("agent file changed while it was read")
    return data


def _team_entry(resolved: ResolvedTrialArtifacts, path: str) -> _Entry | None:
    """Look up one visible member without enumerating the trial tree."""
    if not _team_members_enabled(resolved) or not _unmasked(resolved, path):
        return None
    entry = _member_candidate(resolved, path)
    if (
        entry
        and resolved.tree is not None
        and resolved.tree.file(entry.stored_path) is None
    ):
        return None
    return entry


def _member_candidate(resolved: ResolvedTrialArtifacts, path: str) -> _Entry | None:
    """Build a trace candidate. Listing and direct readers check visibility."""
    if not is_seat_trace(path):
        return None
    return _Entry(
        name=path,
        kind="agent-trajectory",
        root=resolved.trial_dir,
        segments=tuple(path.split("/")[:-1]),
        filename="trajectory.json",
        tree=resolved.tree,
    )


def _team_entries(
    resolved: ResolvedTrialArtifacts, record_step: Callable[[str], None] | None = None
) -> Iterator[_Entry]:
    """Stream member candidates alongside step discovery for a stored tree."""
    members_enabled = _team_members_enabled(resolved)
    if resolved.tree is not None:
        prefix = f"{resolved.trial_dir.as_posix()}/"
        agents = prefix + "agent/"
        step_prefix = prefix + "steps/"
        for path in resolved.tree.entries:
            in_step = path.startswith(step_prefix)
            if record_step is not None and in_step:
                record_step(path[len(step_prefix) :].split("/", 1)[0])
            if (
                members_enabled
                and (in_step or path.startswith(agents))
                and path.endswith("/trajectory.json")
                and (entry := _member_candidate(resolved, path[len(prefix) :]))
            ):
                yield entry
        return
    if not members_enabled:
        return
    trial_dir = Path(resolved.trial_dir)
    homes = ("agent", *(f"steps/{name}/agent" for name in _local_steps(trial_dir)))
    for home in homes:
        with suppress(OSError), os.scandir(trial_dir / home) as members:
            for member in members:
                if member.is_dir(follow_symlinks=False) and (
                    entry := _member_candidate(
                        resolved, f"{home}/{member.name}/trajectory.json"
                    )
                ):
                    yield entry


def _local_steps(trial_dir: Path) -> Iterator[str]:
    """Stream the names of a local trial's own step folders, never a linked one."""
    with suppress(OSError), os.scandir(trial_dir / "steps") as entries:
        for entry in entries:
            if entry.is_dir(follow_symlinks=False):
                yield entry.name


def _listed_entries(resolved: ResolvedTrialArtifacts) -> Iterator[_Entry]:
    """Discover members only for listings and display preparation."""
    if resolved.tree is not None and _team_members_enabled(resolved):
        steps: set[str] = set()
        yield from _team_entries(resolved, steps.add)
        trajectories = _step_entries(resolved, steps)
        yield from _catalog(resolved, trajectories)
    else:
        yield from _catalog(resolved, _agent_trajectory_entries(resolved, mode="list"))
        yield from _team_entries(resolved)


def _catalog(
    resolved: ResolvedTrialArtifacts,
    trajectories: list[_Entry],
    *,
    sequential: bool = False,
) -> list[_Entry]:
    """Non-member traces and reports for this trial."""
    entries = [
        *trajectories,
        _Entry(
            name="harbor.log",
            kind="harbor-log",
            root=resolved.job_dir,
            segments=(),
            filename="harbor.log",
            tree=resolved.tree,
        ),
    ]
    if sequential or any(entry.segments != ("agent",) for entry in trajectories):
        entries.append(
            _Entry(
                name="agent/root-trajectory.json",
                kind="agent-trajectory",
                root=resolved.trial_dir,
                segments=("agent",),
                filename="trajectory.json",
                tree=resolved.tree,
            )
        )
    entries.extend(
        _report_entries(
            resolved,
            (
                entry.segments[1]
                for entry in trajectories
                if entry.segments[0] == "steps"
            ),
        )
    )
    entries.extend(
        [
            _Entry(
                name="artifacts/analysis.json",
                kind="analysis-report",
                root=resolved.trial_dir,
                segments=("artifacts",),
                filename="analysis.json",
                tree=resolved.tree,
            ),
            _Entry(
                name="analysis.json",
                kind="analysis-report",
                root=resolved.trial_dir,
                segments=(),
                filename="analysis.json",
                tree=resolved.tree,
            ),
            _Entry(
                name="source-analysis-report.json",
                kind="analysis-report",
                root=resolved.trial_dir.parent,
                segments=(),
                filename="source-analysis-report.json",
                tree=resolved.tree,
            ),
        ]
    )
    if _AGENT_NAME.fullmatch(resolved.agent_name):
        for trajectory in trajectories:
            filename = agent_log_name(resolved.agent_name)
            entries.insert(
                0,
                _Entry(
                    name="/".join((*trajectory.segments, filename)),
                    kind="agent-transcript",
                    root=resolved.trial_dir,
                    segments=trajectory.segments,
                    filename=filename,
                    tree=resolved.tree,
                ),
            )
    if resolved.task_log is None:
        return entries
    # A log that is the raw agent output takes its row; any other trace keeps its own.
    # Review finding (a trajectory named as the log is not shown as one), shown invalid:
    # that file is the agent's transcript, which the pages show, and its JSON is no log.
    kept = [
        entry
        for entry in entries
        if entry.name != resolved.task_log or entry.kind != "agent-transcript"
    ]
    if any(entry.name == resolved.task_log for entry in kept):
        return kept
    holder = resolved.log_run or resolved
    folder, _, filename = resolved.task_log.partition("/")
    return [
        *kept,
        _Entry(
            name=resolved.task_log,
            kind="task-log",
            root=holder.trial_dir,
            segments=(folder,),
            filename=filename,
            tree=holder.tree,
        ),
    ]


def _manifest_entry(resolved: ResolvedTrialArtifacts) -> _Entry:
    """The catalog entry for the trial's output manifest."""
    return _Entry(
        name="artifacts/manifest.json",
        kind="output-manifest",
        root=resolved.trial_dir,
        segments=("artifacts",),
        filename="manifest.json",
        tree=resolved.tree,
    )


def _output_declaration(record: object) -> tuple[str, str] | None:
    """The accepted output kind and normalized destination, or no declaration."""
    if not isinstance(record, dict):
        return None
    destination = record.get("destination")
    kind = record.get("type")
    if (
        record.get("status") != "ok"
        or kind not in ("file", "directory")
        or not isinstance(destination, str)
    ):
        return None
    path = PurePosixPath(destination)
    if (
        path.is_absolute()
        or len(path.parts) < 2
        or path.parts[0] != "artifacts"
        or any(part in {"", ".", ".."} for part in path.parts)
        or path.as_posix() != destination
    ):
        return None
    return kind, destination


def _output_catalog(
    resolved: ResolvedTrialArtifacts,
    refused: list[tuple[_Entry, int]] | None = None,
    *,
    wanted: str | None = None,
) -> list[_Entry]:
    """The manifest's openable output files and archives; *refused* collects those too
    large to serve, with sizes. A lookup of *wanted* sniffs no other large file."""
    with measure_stage("outputs_manifest_ms"):
        opened = _open_entry(_manifest_entry(resolved))
        if opened is None:
            return []
        with opened:
            if opened.size > MAX_OUTPUT_MANIFEST_BYTES:
                return []
            try:
                payload = opened.read_exact()
            except OSError:
                return []
        if payload is None:
            return []
        try:
            manifest = json.loads(payload)
        except (json.JSONDecodeError, UnicodeDecodeError):
            return []
        if not isinstance(manifest, list):
            return []
    declarations = [
        declaration
        for record in manifest
        if (declaration := _output_declaration(record)) is not None
    ]
    directory_prefixes = frozenset(
        (resolved.trial_dir.name, *PurePosixPath(destination).parts)
        for kind, destination in declarations
        if kind == "directory"
    )
    entries: list[_Entry] = []
    seen: set[str] = set()
    expanded_directories: set[str] = set()
    directory_files: dict[str, list[str]] | None = None
    for kind, destination in declarations:
        if destination in seen:
            continue
        destinations = [destination]
        if kind == "directory":
            if destination in expanded_directories:
                continue
            expanded_directories.add(destination)
            if directory_files is None:
                with measure_stage("outputs_dir_ms"):
                    folder, _ = _run_folder(
                        resolved,
                        outputs_only=True,
                        output_directories=directory_prefixes,
                    )
                prefix = resolved.trial_dir.name + "/"
                directory_files = {}
                for entry, _ in folder:
                    if not entry.name.startswith(prefix):
                        continue
                    name = entry.name.removeprefix(prefix)
                    for parent in PurePosixPath(name).parents:
                        directory_files.setdefault(parent.as_posix(), []).append(name)
            destinations = directory_files.get(destination, [])
        for name in destinations:
            if name in seen:
                continue
            seen.add(name)
            member = PurePosixPath(name)
            entry = _Entry(
                name=name,
                kind="output-archive" if _is_tar_archive(name) else "output-file",
                root=resolved.trial_dir,
                segments=tuple(member.parts[:-1]),
                filename=member.name,
                tree=resolved.tree,
            )
            found = _stat_entry(entry)
            if found is None or (
                entry.kind == "output-file"
                and found[0] > MAX_OUTPUT_MEMBER_BYTES
                # Past the cap only text is served, streamed as the run folder does.
                and not (wanted in (None, name) and _run_serves(entry))
            ):
                # Review finding shown invalid: no incident, so no cap (Code rule
                # 12). Sparse local files use no disk: 12,000 such rows listed in
                # under 3 s (2026-12-25).
                if refused is not None and (size := _recorded_size(entry)) is not None:
                    refused.append((entry, size))
                continue
            entries.append(entry)
            if len(entries) >= MAX_OUTPUT_MEMBERS:
                return entries
    return entries


def _recorded_size(entry: _Entry) -> int | None:
    """A file's size, also one too large to open; None when absent or unsafe."""
    if entry.tree is None:
        opened = _open_local(entry, _owned_file)
        if opened is None:
            return None
        os.close(opened[0])
        return opened[1].st_size
    stored = entry.tree.entries.get(entry.stored_path)
    return None if stored is None or stored.digest is None else stored.size or 0


def _run_serves(entry: _Entry) -> bool:
    """Whether the run folder's rule serves *entry*, sniffed from its head."""
    with measure_stage("outputs_sniff_ms"):
        read = _run_file_read(entry)
        if read is None:
            return False
        read[0].close()
        return read[1].downloadable


def _is_tar_archive(name: str) -> bool:
    lowered = name.lower()
    return lowered.endswith((".tar", ".tar.gz", ".tgz"))


def _media_type(name: str, kind: str) -> str:
    """The media type a file is served as: its artifact kind's, else its name's."""
    if kind in _ARTIFACT_KIND_MEDIA:
        return _ARTIFACT_KIND_MEDIA[kind]
    return media_type_of(name)


def _scan_archive(
    entry: _Entry, wanted: str | None = None
) -> tuple[tuple[TrialArtifactMemberRead, ...], bytes | None] | None:
    """One streamed pass over a retained archive: its safely named members, plus
    *wanted*'s bytes when it is one that can be served; None when refused."""
    with measure_stage("archive_scan_ms"):
        opened = _open_entry(entry)
        if opened is None:
            return None
        with opened:
            if opened.size > MAX_OUTPUT_ARCHIVE_BYTES:
                return None
            try:
                with opened.reader() as source:
                    scanned = _archive_pass(source, wanted)
                    if scanned is None:
                        return None
                    # Read to EOF so a stored archive is checked against its digest.
                    while source.read(_DOWNLOAD_READ_BYTES):
                        pass
                return scanned if opened.unchanged() else None
            except (OSError, tarfile.TarError):
                return None


def _archive_pass(
    source: IO[bytes], wanted: str | None
) -> tuple[tuple[TrialArtifactMemberRead, ...], bytes | None] | None:
    """One streaming pass over a tar, under the member, header and expansion caps."""
    members: list[TrialArtifactMemberRead] = []
    names: set[str] = set()
    expanded = 0
    member_count = 0
    header_bytes = 0
    payload: bytes | None = None
    with tarfile.open(fileobj=source, mode="r|*") as archive:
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
            if not _safe_member_name(member.name):
                continue
            servable = (
                member.size <= MAX_OUTPUT_MEMBER_BYTES
                and not _is_nested_archive(member.name)
            )
            members.append(
                TrialArtifactMemberRead(
                    name=member.name,
                    media_type=_media_type(member.name, "output-member"),
                    size_bytes=member.size,
                    downloadable=servable,
                )
            )
            if servable and member.name == wanted:
                extracted = archive.extractfile(member)
                if extracted is None:
                    return None
                with extracted:
                    payload = extracted.read(member.size + 1)
    return tuple(members), payload


def _archive_members(entry: _Entry) -> tuple[TrialArtifactMemberRead, ...] | None:
    """The members of an output archive, or None when unreadable."""
    scanned = _scan_archive(entry)
    return None if scanned is None else scanned[0]


def _safe_member_name(name: str) -> bool:
    path = PurePosixPath(name)
    return (
        bool(name)
        and not path.is_absolute()
        and path.as_posix() == name
        and all(part not in {"", ".", ".."} for part in path.parts)
    )


def _output_archive(
    resolved: ResolvedTrialArtifacts, archive_name: str
) -> _Entry | None:
    return next(
        (
            entry
            for entry in _output_catalog(resolved, wanted=archive_name)
            if entry.name == archive_name
            and entry.kind == "output-archive"
            and _unmasked(resolved, archive_name)
        ),
        None,
    )


def _servable_entry(resolved: ResolvedTrialArtifacts, name: str) -> _Entry | None:
    """The trace or output file named *name*; only an `artifacts/` name reads the
    output manifest. None for a name the run's scrubber masks."""
    if not _unmasked(resolved, name):
        return None
    if is_seat_trace(name):
        return _team_entry(resolved, name)
    trajectories = []
    if name.startswith("steps/"):
        step = name.split("/", 2)[1]
        if not is_step_name(step):
            return None
        trajectories = _step_entries(resolved, {step})
    elif name.startswith("agent/"):
        # A single step distinguishes the preserved root from a solo trace.
        trajectories = _agent_trajectory_entries(resolved, mode="first")
    trace = next(
        (entry for entry in _catalog(resolved, trajectories) if entry.name == name),
        None,
    )
    if (
        resolved.task_log_unavailable is not None
        and name == resolved.task_log_unavailable[0]
        and (trace is None or trace.kind == "agent-transcript")
    ):
        raise resolved.task_log_unavailable[1]
    if trace is not None or not name.startswith("artifacts/"):
        return trace
    return next(
        (
            entry
            for entry in _output_catalog(resolved, wanted=name)
            if entry.kind == "output-file" and entry.name == name
        ),
        None,
    )


def _read_output_member_bytes(
    resolved: ResolvedTrialArtifacts, archive_name: str, member_name: str
) -> tuple[TrialArtifactMemberRead, bytes] | None:
    """One archive member's metadata and bytes, or None."""
    entry = _output_archive(resolved, archive_name)
    if entry is None or not _unmasked(resolved, member_name):
        return None
    scanned = _scan_archive(entry, member_name)
    if scanned is None:
        return None
    members, payload = scanned
    metadata = next((item for item in members if item.name == member_name), None)
    if metadata is None or payload is None or len(payload) != metadata.size_bytes:
        return None
    return metadata, payload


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
        text=_scrubbed_output_head(payload, resolved.scrubber),
    )


#: The bytes that only ever continue a UTF-8 character.
_UTF8_CONTINUATION_BYTES = bytes(range(0x80, 0xC0))


def _scrubbed_tail(
    payload: bytes, truncated: bool, scrubber: Callable[[str], str]
) -> str:
    """A tail window's text, scrubbed; a cut one first drops the end of a registered
    secret it opens on, which no exact match would see."""
    if truncated:
        # A cut inside a character leaves its last bytes, which decode to no part of
        # a key and would hide the key's end from the match below.
        payload = payload.lstrip(_UTF8_CONTINUATION_BYTES)
    text = payload.decode("utf-8", errors="replace")
    cut_head = getattr(scrubber, "cut_head", None)
    if truncated and callable(cut_head):
        text = text[cut_head(text) :]
    return scrubber(text)


def _scrubbed_output_head(payload: bytes, scrubber: Callable[[str], str]) -> str:
    """Scrub the whole bounded output, then take its head (137.5)."""
    scrubbed = scrubber(payload.decode("utf-8", errors="replace")).encode("utf-8")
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


def open_output_member_download(
    resolved: ResolvedTrialArtifacts, archive_name: str, member_name: str
) -> ArtifactDownload | None:
    result = _read_output_member_bytes(resolved, archive_name, member_name)
    if result is None:
        return None
    metadata, payload = result
    if _readable_output(metadata.media_type):
        scrubbed: str | bytes = resolved.scrubber(
            payload.decode("utf-8", errors="replace")
        )
    else:
        scrubbed = resolved.scrubber(payload.decode("latin-1")).encode("latin-1")
    return ArtifactDownload(
        name=metadata.name,
        kind="output-member",
        media_type=metadata.media_type,
        filename=download_filename(resolved.trial_id, metadata.name),
        chunks=iter((scrubbed,)),
    )


def _report_entries(
    resolved: ResolvedTrialArtifacts, steps: Iterable[str]
) -> Iterator[_Entry]:
    """Yield registered files for each step and the trial's own verifier."""
    for segments in chain(
        (("steps", step, "verifier") for step in steps), [("verifier",)]
    ):
        for row in VERIFIER_DETAIL_FORMATS:
            yield _Entry(
                name="/".join((*segments, row.filename)),
                kind="reward-details",
                root=resolved.trial_dir,
                segments=segments,
                filename=row.filename,
                tree=resolved.tree,
            )


def _report_steps(resolved: ResolvedTrialArtifacts) -> Iterator[str]:
    """Inspect only report candidates in a retained tree, or stream local steps."""
    if resolved.tree is None:
        yield from _local_steps(Path(resolved.trial_dir))
        return
    prefix = f"{resolved.trial_dir.as_posix()}/steps/"
    suffixes = tuple(f"/verifier/{row.filename}" for row in VERIFIER_DETAIL_FORMATS)
    names = set()
    for path in resolved.tree.entries:
        if path.endswith(suffixes) and path.startswith(prefix):
            step, _, rest = path[len(prefix) :].partition("/")
            if f"/{rest}" in suffixes and is_step_name(step):
                names.add(step)
    yield from sorted(names)


def list_grading_reports(resolved: ResolvedTrialArtifacts) -> dict[str, int]:
    """List registered grading reports without inspecting unrelated output archives."""
    return {
        entry.name: found[0]
        for entry in _report_entries(resolved, _report_steps(resolved))
        if _unmasked(resolved, entry.name) and (found := _stat_entry(entry)) is not None
    }


# 2026-12-17: listing 10,000 steps allocated 25 MB per request. Page at
# the original 1,000-step inventory budget and keep each step's files together.
_ARTIFACT_PAGE_SIZE = 1_000


def artifact_page(
    resolved: ResolvedTrialArtifacts, cursor: str, outputs: bool = True
) -> tuple[list[TrialArtifactRead], str | None]:
    """Select the next step and member groups without retaining the whole inventory."""
    keys: list[str] = []
    groups: dict[str, str | _Entry] = {}
    has_steps = False

    def offer(group: str | _Entry) -> None:
        """Keep one page plus a lookahead in stable order without exposing raw names."""
        nonlocal has_steps
        if isinstance(group, str):
            has_steps = True
            path = f"steps/{group}"
        else:
            path = group.name
        key = hashlib.sha256(path.encode("utf-8", "surrogateescape")).hexdigest()
        if key <= cursor or key in groups:
            return
        if len(keys) > _ARTIFACT_PAGE_SIZE:
            if key > keys[-1]:
                return
            del groups[keys.pop()]
        insort(keys, key)
        groups[key] = group

    for member in _team_entries(resolved, offer):
        offer(member)
    if resolved.tree is None:
        for name in _local_steps(Path(resolved.trial_dir)):
            offer(name)
    more = len(keys) > _ARTIFACT_PAGE_SIZE
    if more:
        del groups[keys.pop()]
    steps = {group for group in groups.values() if isinstance(group, str)}
    members = sorted(
        (group for group in groups.values() if isinstance(group, _Entry)),
        key=lambda entry: entry.name,
    )
    trajectories = _step_entries(resolved, steps) if steps or not has_steps else []
    catalog = _catalog(resolved, trajectories, sequential=has_steps)
    if cursor:
        catalog = [entry for entry in catalog if entry.name.startswith("steps/")]
    rows = list_artifacts(
        resolved, chain(members, catalog), outputs=outputs and not cursor
    )
    return rows, keys[-1] if more else None


def list_artifacts(
    resolved: ResolvedTrialArtifacts,
    entries: Iterable[_Entry] | None = None,
    *,
    outputs: bool = True,
) -> list[TrialArtifactRead]:
    """The selected trace and output entries that exist and are safe. Blocking."""
    rows: list[TrialArtifactRead] = []
    for entry in _listed_entries(resolved) if entries is None else entries:
        found = _stat_entry(entry) if _unmasked(resolved, entry.name) else None
        if found is None:
            continue
        size, modified_at = found
        rows.append(
            TrialArtifactRead(
                name=entry.name,
                kind=entry.kind,
                media_type=_media_type(entry.name, entry.kind),
                size_bytes=size,
                modified_at=modified_at,
                truncated=size
                > (
                    MAX_DETAILS_BYTES
                    if entry.kind == "reward-details"
                    else MAX_ARTIFACT_BYTES
                ),
            )
        )
    if not outputs:
        return rows
    refused: list[tuple[_Entry, int]] = []
    output_files = 0
    output_archives = 0
    output_archive_bytes = 0
    output_refused = 0
    try:
        for entry in _output_catalog(resolved, refused):
            found = _stat_entry(entry) if _unmasked(resolved, entry.name) else None
            if found is None:
                continue
            size, modified_at = found
            members: tuple[TrialArtifactMemberRead, ...] = ()
            discovered = None
            if entry.kind == "output-archive":
                output_archives += 1
                output_archive_bytes += size
                discovered = _archive_members(entry)
                members = tuple(
                    member
                    for member in discovered or ()
                    if _unmasked(resolved, member.name)
                )
            else:
                output_files += 1
            rows.append(
                TrialArtifactRead(
                    name=entry.name,
                    kind=entry.kind,
                    media_type=_media_type(entry.name, entry.kind),
                    size_bytes=size,
                    modified_at=modified_at,
                    truncated=(
                        entry.kind == "output-file" and size > MAX_ARTIFACT_BYTES
                    ),
                    members=members,
                    # Review finding shown invalid: `/artifacts/{name}/download` takes
                    # only `output-file` entries from this catalog, so a refused tar
                    # cannot leave through it.
                    downloadable=(
                        entry.kind != "output-archive" or discovered is not None
                    ),
                    previewable=not (
                        entry.kind == "output-file" and size > MAX_OUTPUT_MEMBER_BYTES
                    ),
                )
            )
        unmasked_refused = [
            (entry, size) for entry, size in refused if _unmasked(resolved, entry.name)
        ]
        output_refused = len(unmasked_refused)
        rows.extend(
            TrialArtifactRead(
                name=entry.name,
                kind=entry.kind,
                media_type=_media_type(entry.name, entry.kind),
                size_bytes=size,
                truncated=False,
                downloadable=False,
                previewable=False,
            )
            for entry, size in unmasked_refused
        )
    finally:
        record_output_counts(
            files=output_files,
            archives=output_archives,
            archive_bytes=output_archive_bytes,
            refused=output_refused,
        )
    return rows


def trajectory_paths(resolved: ResolvedTrialArtifacts) -> list[str]:
    """The agent trajectory files *resolved*'s trial tree holds, from the trace catalog
    alone so no output archive is scanned. Blocking."""
    return [
        entry.name
        for entry in _listed_entries(resolved)
        if entry.kind == "agent-trajectory"
        and _unmasked(resolved, entry.name)
        and _stat_entry(entry) is not None
    ]


async def with_agent_tree(
    resolved: ResolvedTrialArtifacts,
    locate_agent_tree: Callable[[], Awaitable[ResolvedTrialArtifacts | None]],
) -> tuple[ResolvedTrialArtifacts, list[str]]:
    """*resolved* and its trajectory paths, or the agent phase's tree when *resolved*
    holds none: a grader refusing a regrade never copies the agent's files (STA-170)."""
    from ge_api.services.transcript_projection import run_in_projection_slot

    paths = await run_in_projection_slot(partial(trajectory_paths, resolved))
    if paths:
        return resolved, paths
    agent_tree = await locate_agent_tree()
    if agent_tree is None:
        return resolved, paths
    try:
        agent_paths = await run_in_projection_slot(
            partial(trajectory_paths, agent_tree)
        )
    except BaseException:
        await agent_tree.aclose()
        raise
    if not agent_paths:
        await agent_tree.aclose()
        return resolved, paths
    await resolved.aclose()
    return agent_tree, agent_paths


def read_artifact(
    resolved: ResolvedTrialArtifacts, name: str, *, max_bytes: int | None = None
) -> TrialArtifactContent | None:
    """One named artifact, bounded and scrubbed. Blocking.

    ``None`` covers "not in the catalog", "not on disk", and "refused by the
    safety checks" identically -- the client's remedy is the same in all three
    and distinguishing them would report on the operator's filesystem.
    """
    if name == "agent/trajectory.json" and any(
        entry.segments != ("agent",) for entry in _agent_trajectory_entries(resolved)
    ):
        document = read_sealed_trajectory(resolved)
        if document is None:
            return None
        # A preview window: only the last MAX_ARTIFACT_BYTES stay resident. The web
        # reads a cut trace whole through the streaming `/download` route.
        tail = b""
        size = 0
        for chunk in _scrubbed_json_chunks(document, resolved.scrubber):
            encoded = chunk.encode("utf-8")
            size += len(encoded)
            tail = (tail + encoded)[-MAX_ARTIFACT_BYTES:]
        if max_bytes is not None and size > max_bytes:
            return None
        return TrialArtifactContent(
            name=name,
            kind="agent-trajectory",
            media_type="application/json",
            size_bytes=size,
            modified_at=None,
            truncated=size > MAX_ARTIFACT_BYTES,
            text=tail.decode("utf-8", errors="ignore"),
        )
    entry = _servable_entry(resolved, name)
    if entry is None:
        return None
    opened = _open_entry(entry)
    if opened is None:
        return None
    with opened:
        if max_bytes is not None and opened.size > max_bytes:
            return None
        if entry.kind == "output-file" and opened.size > MAX_OUTPUT_MEMBER_BYTES:
            return None
        try:
            if entry.kind == "reward-details":
                if opened.size > MAX_DETAILS_BYTES:
                    payload, truncated = opened.read_tail()
                else:
                    payload = opened.read_exact()
                    truncated = False
            elif entry.kind == "output-file":
                payload = opened.read_exact()
                truncated = opened.size > MAX_ARTIFACT_BYTES
            else:
                payload, truncated = opened.read_tail()
        except OSError:
            return None
    if payload is None:
        return None
    return TrialArtifactContent(
        name=entry.name,
        kind=entry.kind,
        media_type=_media_type(entry.name, entry.kind),
        size_bytes=opened.size,
        modified_at=opened.modified_at,
        truncated=truncated,
        # Every byte, without exception. The raw transcript is whatever the
        # agent printed, and agents print their environment.
        text=(
            _scrubbed_output_head(payload, resolved.scrubber)
            if entry.kind == "output-file"
            else _scrubbed_tail(payload, truncated, resolved.scrubber)
        ),
    )


def projection_eligible(agent_name: str | None) -> bool:
    """Whether the agent folds its whole run into one trajectory step (181)."""
    return (
        agent_name is not None
        and _AGENT_NAME.fullmatch(agent_name) is not None
        and agent_name in SAME_FILE_PROJECTED_AGENTS
    )


def project_single_step_transcript(
    trial_dir: PurePath,
    agent_name: str,
    tree: StoredTree | None = None,
    *,
    max_bytes: int | None = None,
    raise_on_limit: bool = False,
) -> ProjectedTranscriptRead | None:
    """Fold and scrub native playback for the retained-artifact response."""
    try:
        document = read_single_step_transcript_source(
            trial_dir, agent_name, tree, max_bytes=max_bytes
        )
    except TooLarge:
        if raise_on_limit:
            raise
        return None
    if document is None:
        return None
    session_id = document.get("session_id")
    final_metrics = document.get("final_metrics")
    return ProjectedTranscriptRead(
        schema_version=document["schema_version"],
        agent=ProjectedTranscriptAgent(**_scrub_document(document["agent"])),
        steps=[_scrub_step(step) for step in document["steps"]],
        session_id=scrub(session_id) if isinstance(session_id, str) else None,
        final_metrics=(
            _scrub_document(final_metrics) if isinstance(final_metrics, dict) else None
        ),
    )


def read_single_step_transcript_source(
    trial_dir: PurePath,
    agent_name: str,
    tree: StoredTree | None = None,
    *,
    max_bytes: int | None = None,
) -> dict[str, Any] | None:
    """Read an unsanitized native fold, optionally bounding its source and output."""
    if not projection_eligible(agent_name):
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
        tree=tree,
    )
    opened = _open_entry(transcript)
    if opened is None:
        return None
    with opened:
        if max_bytes is not None and opened.size > max_bytes:
            raise TooLarge("transcript_source_limit")
        sealed = _single_agent_step_trajectory(trial_dir, tree, max_bytes=max_bytes)
        if sealed is None:
            return None
        try:
            folded = _fold_stream(projector, opened, max_bytes=max_bytes)
        except TooLarge:
            raise
        except (OSError, TailLimitError, ValueError, RecursionError):
            return None  # an unprojectable log keeps the tail-and-download view
    if folded is None:
        return None
    projection, steps = folded
    if not steps:
        return None  # nothing recognized: the raw transcript beats an empty fold
    return {
        "schema_version": "ATIF-v1.7-preview",
        "agent": projection.agent,
        "steps": steps,
        "session_id": sealed.get("session_id"),
        "final_metrics": sealed.get("final_metrics"),
    }


#: Lines fed to a projector per call; only the batch is resident, not the file.
_FOLD_BATCH_LINES = 256


def _fold_stream(
    projector: IncrementalProjector, opened: _Opened, *, max_bytes: int | None = None
) -> tuple[Projection, list[dict[str, Any]]] | None:
    """Fold a raw transcript line by line (181); None when the file changed.
    Prepared display is budgeted; the projected endpoint is the any-size path."""
    # Legacy artifact responses retain whole steps; prepared reads supply a byte cap.
    steps: list[dict[str, Any]] = []
    batch: list[str] = []
    total = 0

    def append_steps(additions: list[dict[str, Any]]) -> None:
        """Refuse oversized prepared folds before retaining another batch of steps."""
        nonlocal total
        if max_bytes is not None:
            for step in additions:
                total += bounded_json_size(step, max_bytes - total)
        steps.extend(additions)

    with opened.reader() as source:
        for raw in _snapshot_lines(source, opened.size):
            line = raw.decode("utf-8").rstrip("\n")
            batch.append(line)
            if len(batch) >= _FOLD_BATCH_LINES:
                append_steps(projector.feed(batch).steps)
                batch = []
    if not opened.unchanged():
        return None
    projection = projector.feed(batch, finalize=True)
    append_steps(projection.steps)
    return projection, steps


def _snapshot_lines(source: IO[bytes], size: int) -> Iterator[bytes]:
    """The lines of *source* within its first *size* bytes, then one read past them so a
    stored object verifies its digest; growth after the open is never read."""
    left = size
    while left > 0:
        line = source.readline(left)
        if not line:
            return
        left -= len(line)
        yield line
    source.read(1)


def _trajectory_entry(trial_dir: PurePath, tree: StoredTree | None) -> _Entry:
    """The catalog entry for a trial's `agent/trajectory.json`."""
    return _Entry(
        name="agent/trajectory.json",
        kind="agent-trajectory",
        root=trial_dir,
        segments=("agent",),
        filename="trajectory.json",
        tree=tree,
    )


def read_live_control(resolved: ResolvedTrialArtifacts, name: str) -> bytes | None:
    """One `.ge-live` control file of a stored trial, under its cap; None when
    absent, too large or corrupt. Blocking."""
    entry = _Entry(
        name=f"{LIVE_DIR}/{name}",
        kind="live-control",
        root=resolved.trial_dir,
        segments=(LIVE_DIR,),
        filename=name,
        tree=resolved.tree,
    )
    opened = _open_entry(entry) if resolved.tree is not None else None
    if not isinstance(opened, _StoredFile) or opened.size > LIVE_CONTROL_CAPS[name]:
        return None
    try:
        return opened.read_exact()
    except _CorruptStoredFile:
        return None


def read_agent_file(resolved: ResolvedTrialArtifacts, filename: str) -> bytes | None:
    """One whole file of the trial's `agent/` directory, on this host or stored; None
    when absent or unsafe. Blocking; a stored file that fails its digest raises."""
    opened = _open_entry(
        _Entry(
            name=f"agent/{filename}",
            kind="agent-log",
            root=resolved.trial_dir,
            segments=("agent",),
            filename=filename,
            tree=resolved.tree,
        )
    )
    if opened is None:
        return None
    with opened:
        return opened.read_exact()


@dataclass(frozen=True)
class TrajectoryMetricsSource:
    """A bounded trajectory and original per-source final metrics, including gaps."""

    document: dict[str, Any] | None
    source_final_metrics: tuple[dict[str, Any] | None, ...]
    readable_source_names: tuple[str, ...] = ()
    terminal_refusal: bool = False


def _trajectory_metrics_source(
    document: dict[str, Any] | None,
    sources: list[tuple[str, dict[str, Any] | None]],
    *,
    terminal_refusal: bool = False,
) -> TrajectoryMetricsSource | None:
    """Keep original final metrics separate from synthesized playback totals."""
    if document is None and not terminal_refusal:
        return None
    return TrajectoryMetricsSource(
        document,
        tuple(
            source["final_metrics"]
            if source is not None and isinstance(source.get("final_metrics"), dict)
            else None
            for _, source in sources
        ),
        tuple(
            name.removeprefix("steps/")
            for name, source in sources
            if source is not None
        ),
        terminal_refusal,
    )


def read_sealed_trajectory(
    resolved: ResolvedTrialArtifacts,
    *,
    stream_ref: str | None = None,
    step_names: list[str] | None = None,
    max_bytes: int | None = None,
) -> dict[str, Any] | None:
    """Read bounded root/live or combined step playback as a document."""
    entries = _agent_trajectory_entries(resolved)
    if (
        not step_names
        and max_bytes is None
        and len(entries) == 1
        and entries[0].segments == ("agent",)
        and resolved.tree is None
    ):
        return read_trajectory_source(Path(resolved.trial_dir))
    source = read_trajectory_metrics_source(
        resolved, stream_ref=stream_ref, step_names=step_names, max_bytes=max_bytes
    )
    return source.document if source is not None else None


def read_root_trajectory_source(
    resolved: ResolvedTrialArtifacts, *, max_bytes: int | None = None
) -> TrajectoryMetricsSource | None:
    """Read only the retained root trajectory without synthesizing combined steps."""
    if resolved.tree is None and max_bytes is None:
        document = read_trajectory_source(Path(resolved.trial_dir))
        return _trajectory_metrics_source(document, [("root", document)])
    return _read_bounded_trajectories(
        [_trajectory_entry(resolved.trial_dir, resolved.tree)], max_bytes=max_bytes
    )


def read_trajectory_metrics_source(
    resolved: ResolvedTrialArtifacts,
    *,
    stream_ref: str | None = None,
    step_names: list[str] | None = None,
    member_path: str | None = None,
    max_bytes: int | None = None,
    report_empty: bool = False,
) -> TrajectoryMetricsSource | None:
    """Read root/live or selected step trajectories. With report_empty, distinguish
    a stored tree with no usable document from a file that failed to read."""
    if member_path is not None:
        member = _team_entry(resolved, member_path)
        if member is None:
            return None
        entries = [member]
    elif step_names:
        if len(step_names) > 1000 or any(not is_step_name(name) for name in step_names):
            return None
        entries = [
            _Entry(
                name=f"steps/{name}/agent/trajectory.json",
                kind="agent-trajectory",
                root=resolved.trial_dir,
                segments=("steps", name, "agent"),
                filename="trajectory.json",
                tree=resolved.tree,
            )
            for name in step_names
        ]
    else:
        entries = _agent_trajectory_entries(resolved)
    root_only = len(entries) == 1 and entries[0].segments == ("agent",)
    raw = (
        read_live_control(resolved, "trajectory.json")
        if stream_ref and root_only
        else None
    )
    if raw is not None and stream_ref is not None:
        authoritative = parse_authoritative(raw, stream_ref=stream_ref)
        if authoritative is not None:
            return _trajectory_metrics_source(authoritative, [("root", authoritative)])
    if report_empty and entries and resolved.tree is not None:
        return _read_bounded_trajectories(
            entries, max_bytes=max_bytes, report_empty=True
        )
    return _read_bounded_trajectories(entries, max_bytes=max_bytes)


def _read_bounded_trajectories(
    entries: list[_Entry], *, max_bytes: int | None = None, report_empty: bool = False
) -> TrajectoryMetricsSource | None:
    """Bound allocations and classify sealed refusals separately from retryable I/O."""
    documents = []
    source_limit = (
        MAX_AUTHORITATIVE_BYTES
        if max_bytes is None
        else min(max_bytes, MAX_AUTHORITATIVE_BYTES)
    )
    remaining = source_limit
    structure_remaining = MAX_TRAJECTORY_STRUCTURE
    refused = retryable = False
    for entry in entries:
        opened = _open_entry(entry)
        value = None
        if opened is None:
            if (
                report_empty
                and entry.tree is not None
                and entry.stored_path in entry.tree.entries
            ):
                report_empty = False
            retryable = True
        else:
            with opened:
                if opened.size > remaining:
                    if max_bytes is not None:
                        raise TooLarge("trajectory_source_limit")
                    return TrajectoryMetricsSource(None, (), terminal_refusal=True)
                remaining -= opened.size
                try:
                    payload = opened.read_exact()
                except (OSError, ValueError):
                    payload = None
                if payload is None:
                    report_empty = False
                    retryable = True
                else:
                    structure_remaining = trajectory_structure_budget(
                        payload, structure_remaining
                    )
                    if structure_remaining < 0:
                        return TrajectoryMetricsSource(None, (), terminal_refusal=True)
                    try:
                        parsed = json.loads(payload)
                        value = parsed if isinstance(parsed, dict) else None
                    except (ValueError, RecursionError):
                        value = None
                    refused |= value is None
        documents.append(("/".join(entry.segments[:-1]) or "root", value))
    terminal_refusal = refused and not retryable
    if (
        report_empty
        and not terminal_refusal
        and not any(value is not None for _, value in documents)
    ):
        return TrajectoryMetricsSource(None, ())
    # `steps/<step>/agent` alone is a step to combine; a seat's trace stays as written.
    if len(documents) == 1 and len(entries[0].segments) != 3:
        return _trajectory_metrics_source(
            documents[0][1], documents, terminal_refusal=terminal_refusal
        )
    if not _combined_growth_fits(
        documents, source_limit - remaining, structure_remaining
    ):
        return TrajectoryMetricsSource(None, (), terminal_refusal=True)
    combined = combine_trajectories(documents)
    if combined is not None and _bounded_json_size(combined) is None:
        return TrajectoryMetricsSource(None, (), terminal_refusal=True)
    return _trajectory_metrics_source(
        combined, documents, terminal_refusal=terminal_refusal
    )


def trajectory_structure_budget(payload: bytes, remaining: int) -> int:
    """Count containers and members outside strings before allocating JSON objects."""
    depth = 0
    for match in _JSON_STRUCTURE.finditer(payload):
        token = payload[match.start() : match.start() + 1]
        if token[:1] == b'"':
            continue
        if token in (b"{", b"["):
            depth += 1
            remaining -= 1
        elif token in (b"}", b"]"):
            depth -= 1
        elif token in (b",", b":"):
            remaining -= 1
        if remaining < 0 or depth > _MAX_TRAJECTORY_DEPTH:
            return -1
    return remaining


def _bounded_json_size(value: Any) -> int | None:
    """Count encoded JSON bytes without allocating the complete serialization."""
    size = 0
    try:
        for chunk in json.JSONEncoder(ensure_ascii=False).iterencode(value):
            size += len(chunk.encode("utf-8"))
            if size > MAX_AUTHORITATIVE_BYTES:
                return None
    except (ValueError, TypeError, UnicodeError, RecursionError):
        return None
    return size


def _combined_growth_fits(
    documents: list[tuple[str, dict[str, Any] | None]],
    source_bytes: int,
    structure_remaining: int,
) -> bool:
    """Budget repeated source labels and call IDs before playback duplicates them."""
    remaining = MAX_AUTHORITATIVE_BYTES - source_bytes
    for name, document in documents:
        if document is None:
            continue
        name_size = _bounded_json_size(name)
        if name_size is None:
            return False
        steps = document.get("steps")
        for step in steps if isinstance(steps, list) else []:
            if not isinstance(step, Mapping):
                continue
            original_id_size = _bounded_json_size(step.get("step_id"))
            if original_id_size is None:
                return False
            remaining -= name_size + original_id_size + 128
            observation = step.get("observation")
            encoded_observation = isinstance(observation, str)
            if isinstance(observation, str):
                structure_remaining = trajectory_structure_budget(
                    observation.encode("utf-8", errors="surrogatepass"),
                    structure_remaining,
                )
                if structure_remaining < 0:
                    return False
                try:
                    observation = json.loads(observation)
                except (ValueError, RecursionError):
                    observation = None
            fields = (
                (step.get("tool_calls"), "tool_call_id", 1),
                (step.get("observation"), "source_call_id", 1),
                (
                    observation.get("results")
                    if isinstance(observation, Mapping)
                    else None,
                    "source_call_id",
                    2 if encoded_observation else 1,
                ),
            )
            for entries, key, copies in fields:
                candidates = entries if isinstance(entries, list) else (entries,)
                for entry in candidates:
                    if isinstance(entry, Mapping) and entry.get(key):
                        remaining -= copies * (name_size + 2)
                        if remaining < 0:
                            return False
            if remaining < 0:
                return False
    return True


def _scrub_step(step: dict[str, Any]) -> dict[str, Any]:
    """Scrub every text that can carry agent-printed secrets in one ATIF step."""
    return _scrub_document(step)


def _scrub_document(document: dict[str, Any]) -> dict[str, Any]:
    scrubbed = json.loads(scrub(json.dumps(document, ensure_ascii=False)))
    return scrubbed if isinstance(scrubbed, dict) else document


def _single_agent_step_trajectory(
    trial_dir: PurePath, tree: StoredTree | None, *, max_bytes: int | None = None
) -> dict[str, Any] | None:
    """The sealed document's top-level metadata when it is one agent step (goose's
    shape at every size); None otherwise. The parsed step itself is not retained."""
    opened = _open_entry(_trajectory_entry(trial_dir, tree))
    if opened is None:
        return None
    with opened:
        if max_bytes is not None and opened.size > max_bytes:
            raise TooLarge("transcript_source_limit")
        try:
            return _sealed_metadata(_json_events(_JsonTokens(_decoded_chunks(opened))))
        except (OSError, ValueError, RecursionError):
            return None


#: One `_json_events` event: (role, raw token, decoded key or scalar).
_JsonEvent = tuple[str, str, Any]


def _sealed_metadata(events: Iterator[_JsonEvent]) -> dict[str, Any] | None:
    """`session_id` and `final_metrics` of a document whose steps are one agent step,
    read as a stream so the step itself is never held; None for any other shape."""
    # A discarded string is still built whole, for json.loads-level validation; this
    # check returns before the transcript fold begins, so its strings are freed first
    # and peak memory is the larger of the two, never their sum.
    first = next(events, None)
    if first is None or first[1] != "{":
        return None
    kept: dict[str, Any] = {"session_id": None, "final_metrics": None}
    single_agent_step = False
    for role, _token, key in events:
        if role == "close":
            break
        if role != "key":
            continue
        next(events)  # the member's ":"
        if key in kept:
            # Kept whole like every field: the file stops at MAX_SOURCE_BYTES, which
            # the former whole-document `json.loads` also read; no size was measured.
            value = _value_events(events, next(events))
            kept[key] = json.loads("".join(token for _role, token, _ in value))
        elif key == "steps":
            single_agent_step = _is_one_agent_step(events)
        else:
            _skip(_value_events(events, next(events)))
    _skip(events)  # `_json_events` checks the rest of the document is empty
    return kept if single_agent_step else None


def trajectory_parts(chunks: Iterable[str]) -> Iterator[tuple[str, Any]]:
    """A trajectory's top-level members in file order, its steps one ("step", step) at a
    time so no reader holds it whole. Blocking; a non-trajectory raises ValueError."""
    # Review note (PR 1363): a repeated `steps` key is not handled, since Harbor writes
    # one Trajectory model and a file never holds two; all 429 V9 trajectories have one.
    events = _json_events(_JsonTokens(chunks))
    first = next(events, None)
    if first is None or first[1] != "{":
        raise ValueError("a trajectory is a JSON object")
    has_steps = False
    for role, _token, key in events:
        if role == "close":
            break
        if role != "key":
            continue
        next(events)  # the member's ":"
        start = next(events)
        if key != "steps":
            yield key, _value(_value_events(events, start))
            continue
        if start[1] != "[":
            raise ValueError("a trajectory's steps are an array")
        has_steps = True
        for event in events:
            if event[0] == "close":
                break
            if event[0] == ",":
                continue
            step = _value(_value_events(events, event))
            if not isinstance(step, dict):
                raise ValueError("a trajectory step is an object")
            yield "step", step
    _skip(events)  # `_json_events` checks the rest of the document is empty
    if not has_steps:
        raise ValueError("a trajectory has a steps array")


def _value(events: Iterator[_JsonEvent]) -> Any:
    """The JSON value *events* spell."""
    return json.loads("".join(token for _role, token, _ in events))


def _value_events(
    events: Iterator[_JsonEvent], first: _JsonEvent
) -> Iterator[_JsonEvent]:
    """The events of the value *first* starts, through its matching close."""
    yield first
    depth = int(first[0] == "open")
    while depth:
        event = next(events)
        yield event
        depth += event[0] == "open"
        depth -= event[0] == "close"


def _skip(events: Iterator[_JsonEvent]) -> None:
    """Consume *events*, so `_json_events` validates them without keeping any."""
    for _ in events:
        pass


def _is_one_agent_step(events: Iterator[_JsonEvent]) -> bool:
    """Consume a `steps` value; True when it is exactly one `source: agent` object."""
    first = next(events)
    if first[1] != "[":
        _skip(_value_events(events, first))
        return False
    agent = False
    count = 0
    for event in events:
        if event[0] == "close":
            break
        if event[0] == ",":
            continue
        count += 1
        if count == 1 and event[1] == "{":
            agent = _object_source_is_agent(events)
        else:
            _skip(_value_events(events, event))
    return agent and count == 1


def _object_source_is_agent(events: Iterator[_JsonEvent]) -> bool:
    """Read an object's events (after its `{`); True when its last top-level `source`
    is "agent", as `json.loads` keeps a repeated key's last value."""
    key = None
    agent = False
    for event in events:
        role, token, value = event
        if role == "close":
            return agent
        if role == "key":
            key = value
        elif role in ("value", "open"):
            if key == "source":
                agent = role == "value" and token[:1] == '"' and value == "agent"
            if role == "open":
                _skip(_value_events(events, event))
    raise ValueError("unterminated JSON object")


def download_filename(trial_id: UUID, name: str) -> str:
    """`<trial>-agent-trajectory.json`: two trials' trajectories must not
    collide in one download directory."""
    safe_name = re.sub(r"[^A-Za-z0-9_.-]+", "-", name.replace("/", "-"))
    safe_name = re.sub(r"-+", "-", safe_name)
    return f"{trial_id}-{safe_name.strip('-') or 'artifact'}"


def open_artifact_download(
    resolved: ResolvedTrialArtifacts, name: str
) -> ArtifactDownload | None:
    """The FULL scrubbed artifact as a bounded-memory stream (140.C).

    No 4 MiB tail cap here -- that bound exists so one JSON response stays
    small, and the whole point of a download is the part it cuts off.
    """
    if name == "agent/trajectory.json" and any(
        entry.segments != ("agent",) for entry in _agent_trajectory_entries(resolved)
    ):
        return _open_trajectory_download(resolved, name)
    entry = _servable_entry(resolved, name)
    if entry is None:
        return None
    opened = _open_entry(entry)
    if opened is None:
        return None
    if entry.kind == "agent-trajectory":
        # No slot or deadline: it holds one JSON value or a container as big as a saved
        # JSON login, the file stops at MAX_SOURCE_BYTES, a limit would cut messages.
        return ArtifactDownload(
            name=entry.name,
            kind=entry.kind,
            media_type="application/json",
            filename=download_filename(resolved.trial_id, entry.name),
            chunks=_FileChunks(
                opened,
                _scrubbed_json_file_chunks(
                    opened, resolved.scrubber, preserve_atif_structure=True
                ),
            ),
        )
    if entry.kind == "output-file":
        if opened.size > MAX_OUTPUT_MEMBER_BYTES:
            opened.close()
            return _run_entry_download(resolved, entry)
        with opened:
            payload = opened.read_exact()
        if payload is None:
            return None
        media_type = _media_type(entry.name, entry.kind)
        if _readable_output(media_type):
            scrubbed: str | bytes = resolved.scrubber(
                payload.decode("utf-8", errors="replace")
            )
        else:
            scrubbed = resolved.scrubber(payload.decode("latin-1")).encode("latin-1")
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
        chunks=_FileChunks(opened, _scrubbed_chunks(opened, resolved.scrubber)),
    )


class _TrajectoryDownloadChunks(Iterator[str]):
    """Own one parsed trajectory and its admission slot until closed or exhausted."""

    def __init__(
        self, document: dict[str, Any], scrubber: Callable[[str], str]
    ) -> None:
        """Transfer an already acquired download slot to this iterator."""
        self._chunks: Generator[str, None, None] | None = _scrubbed_json_chunks(
            document, scrubber
        )
        self._slots = _TRAJECTORY_DOWNLOAD_SLOTS
        self._lock = threading.RLock()

    def __next__(self) -> str:
        """Release the document and slot on completion or a serialization failure."""
        with self._lock:
            if self._chunks is None:
                raise StopIteration
            try:
                return next(self._chunks)
            except BaseException:
                self.close()
                raise

    def close(self) -> None:
        """Release an unstarted or suspended stream exactly once."""
        with self._lock:
            chunks, self._chunks = self._chunks, None
            if chunks is not None:
                try:
                    chunks.close()
                finally:
                    self._slots.release()

    def __del__(self) -> None:
        """Release streams abandoned by non-HTTP readers."""
        self.close()


def _open_trajectory_download(
    resolved: ResolvedTrialArtifacts, name: str
) -> ArtifactDownload | None:
    """Reserve response memory before combining a multi-step trial's step traces."""
    if not _TRAJECTORY_DOWNLOAD_SLOTS.acquire(blocking=False):
        return None
    transferred = False
    try:
        document = read_sealed_trajectory(resolved)
        if document is None:
            return None
        chunks = _TrajectoryDownloadChunks(document, resolved.scrubber)
        transferred = True
        return ArtifactDownload(
            name=name,
            kind="agent-trajectory",
            media_type="application/json",
            filename=download_filename(resolved.trial_id, name),
            chunks=chunks,
            deadline=True,
        )
    finally:
        if not transferred:
            _TRAJECTORY_DOWNLOAD_SLOTS.release()


# -- the run folder (451) -----------------------------------------------------

MAX_RUN_FILES = 5_000
MAX_RUN_ARCHIVE_BYTES = 1024 * 1024 * 1024
_MAX_RUN_DEPTH = 16
#: Entries looked at per listed file before the scan gives up.
_MAX_RUN_VISITS = 4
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


#: A listed file's size and modification time (None for a stored tree's file).
_Stat = tuple[int, datetime | None]


def _local_stat(file_stat: os.stat_result) -> _Stat:
    """Size and mtime of a host file."""
    return file_stat.st_size, datetime.fromtimestamp(file_stat.st_mtime, tz=UTC)


def _has_file(resolved: ResolvedTrialArtifacts, path: PurePath) -> bool:
    """Whether *path* is a file in the stored or host tree."""
    if resolved.tree is not None:
        return resolved.tree.file(PurePosixPath(path).as_posix()) is not None
    return Path(path).is_file()


def _run_entry_at(
    resolved: ResolvedTrialArtifacts, parts: tuple[str, ...]
) -> _Entry | None:
    """The entry a run-folder path names: a job file, or a file of this trial's tree."""
    harbor_job = resolved.trial_dir.parent
    if not parts or len(parts) > _MAX_RUN_DEPTH + 2 or not all(map(_listable, parts)):
        return None
    root = harbor_job
    if len(parts) == 1:
        if parts[0] == "harbor.log" and not _has_file(
            resolved, harbor_job / "harbor.log"
        ):
            root = resolved.job_dir
    elif parts[0] != resolved.trial_dir.name:
        return None
    return _Entry(
        name="/".join(parts),
        kind=_RUN_FILE,
        root=root,
        segments=parts[:-1],
        filename=parts[-1],
        tree=resolved.tree,
    )


def _run_folder(
    resolved: ResolvedTrialArtifacts,
    *,
    outputs_only: bool = False,
    output_directories: frozenset[tuple[str, ...]] | None = None,
) -> tuple[list[tuple[_Entry, _Stat]], bool]:
    """Safe capped run files or output candidates under traversal/manifest bounds.
    Never the storage root above the job, sibling trials or dotfiles."""
    limit = MAX_OUTPUT_MEMBERS if outputs_only else MAX_RUN_FILES
    output_prefix = resolved.trial_dir.name + "/artifacts/"

    def matches_output(parts: tuple[str, ...]) -> bool:
        """Match whole directory ancestors before charging the output member quota."""
        return output_directories is None or any(
            parts[:end] in output_directories for end in range(2, len(parts))
        )

    if resolved.tree is not None:
        rows, cuts = _manifest_run_rows(resolved)
        stored: list[tuple[_Entry, _Stat]] = [
            (entry, (row.size_bytes, None))
            for row in rows
            if not outputs_only
            or (
                row.path.startswith(output_prefix)
                and row.path != output_prefix + "manifest.json"
            )
            if (entry := _run_entry_at(resolved, tuple(row.path.split("/"))))
            is not None
            if not outputs_only or matches_output(tuple(row.path.split("/")))
        ]
        return (stored if outputs_only else stored[:limit]), bool(cuts) or (
            not outputs_only and len(stored) > limit
        )
    harbor_job = Path(resolved.trial_dir.parent)
    names: dict[tuple[str, ...], _Stat] = {}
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
                    if visited > _MAX_RUN_VISITS * limit:
                        cut = True
                        return False
                    if not _encodable(item.name):
                        cut = True
                        continue
                    if not _listable(item.name):
                        continue
                    if outputs_only and (*prefix, item.name) == (
                        resolved.trial_dir.name,
                        "artifacts",
                        "manifest.json",
                    ):
                        continue
                    if item.is_file(follow_symlinks=False):
                        if outputs_only and not matches_output((*prefix, item.name)):
                            continue
                        names[(*prefix, item.name)] = _local_stat(
                            item.stat(follow_symlinks=False)
                        )
                        if len(names) > limit and not outputs_only:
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
    more = True if outputs_only else scan(harbor_job, (), None)
    if not outputs_only and ("harbor.log",) not in names:
        fallback = _run_entry_at(resolved, ("harbor.log",))
        root_log = None if fallback is None else _stat_entry(fallback)
        if root_log is not None:
            names[("harbor.log",)] = root_log
    if more:
        target = Path(resolved.trial_dir)
        prefix: tuple[str, ...] = (resolved.trial_dir.name,)
        if outputs_only:
            target /= "artifacts"
            prefix += ("artifacts",)
        scan(target, prefix, len(prefix) - 1)
    entries = [
        (entry, file_stat)
        for parts, file_stat in sorted(names.items())
        if (entry := _run_entry_at(resolved, parts)) is not None
    ]
    return (entries if outputs_only else entries[:limit]), cut or (
        not outputs_only and len(entries) > limit
    )


def _run_directory(
    resolved: ResolvedTrialArtifacts, directory: str
) -> tuple[list[tuple[_Entry, _Stat]], list[str], bool]:
    """452: one directory of this host's run folder -- its files, its child
    directory names, and whether a cap cut it. One scan, never the rest."""
    harbor_job = Path(resolved.trial_dir.parent)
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
    files: dict[str, _Stat] = {}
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
                    files[item.name] = _local_stat(item.stat(follow_symlinks=False))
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


def _run_file_read(entry: _Entry) -> tuple[_Opened, TrialFileRead] | None:
    """A run-folder file opened and classified, or None when unservable."""
    opened = _open_entry(entry)
    if opened is None:
        return None
    try:
        media_type = _media_type(entry.name, entry.kind)
        previewable, downloadable = classify(
            entry.name,
            opened.head(_SNIFF_BYTES),
            opened.size,
            media_type=media_type,
            member_bytes=MAX_OUTPUT_MEMBER_BYTES,
        )
        row = TrialFileRead(
            path=entry.name,
            media_type=media_type,
            size_bytes=opened.size,
            modified_at=opened.modified_at,
            previewable=previewable,
            downloadable=downloadable,
        )
    except OSError:
        opened.close()
        return None
    return opened, row


def _run_entry(resolved: ResolvedTrialArtifacts, path: str) -> _Entry | None:
    """The run-folder entry at *path*; None for a name the run's scrubber masks,
    which the listing leaves out too."""
    if not _unmasked(resolved, path):
        return None
    return _run_entry_at(resolved, tuple(path.split("/")))


def _unservable_row(name: str, file_stat: _Stat) -> TrialFileRead:
    """452: a file the reader refuses is still named, marked not downloadable."""
    return TrialFileRead(
        path=name,
        media_type=_media_type(name, _RUN_FILE),
        size_bytes=file_stat[0],
        modified_at=file_stat[1],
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


def run_file_pages(
    resolved: ResolvedTrialArtifacts,
) -> Callable[[str | None], TrialFileListing]:
    """`list_run_files` for any directory of one resolve; a stored tree's manifest is
    read once for all of them, since each read scrubs every path in it. Blocking."""
    if resolved.tree is None:
        return partial(list_run_files, resolved)
    return partial(_stored_listing, *_manifest_run_rows(resolved))


def _stored_listing(
    rows: list[TrialFileRead], cuts: list[str], directory: str | None
) -> TrialFileListing:
    """A stored tree's listing of *directory* from its manifest *rows* and *cuts*."""
    # A directory is cut only by what was cut somewhere under it.
    under = f"{directory}/" if directory else ""
    truncated = any(path.startswith(under) for path in cuts)
    if directory is None and len(rows) > MAX_RUN_FILES:
        # One answer stays bounded; a directory request is as big as its directory.
        rows, truncated = rows[:MAX_RUN_FILES], True
    return _scoped_listing(rows, truncated, directory)


def list_run_files(
    resolved: ResolvedTrialArtifacts, directory: str | None = None
) -> TrialFileListing:
    """Every retained file of this trial's run folder that is safe to open; a
    stored tree is listed from its manifest, never fetched (452). Blocking."""
    if resolved.tree is not None:
        return _stored_listing(*_manifest_run_rows(resolved), directory)
    children: list[str] = []
    if directory is None:
        entries, truncated = _run_folder(resolved)
    else:
        entries, children, truncated = _run_directory(resolved, directory)
    listed: list[TrialFileRead] = []
    for entry, file_stat in entries:
        read = _run_file_read(entry)
        if read is None:
            listed.append(_unservable_row(entry.name, file_stat))
            continue
        read[0].close()
        listed.append(read[1])
    listing = TrialFileListing(files=listed, truncated=truncated, directories=children)
    return _without_masked_names(resolved, listing)


class TrialBuildLogRead(BaseModel):
    """#2281: one image build log of a trial's run folder, and the tree it sits in."""

    #: The run-folder routes' `phase` that serves it; None for the trial's own tree.
    phase: str | None
    path: str
    size_bytes: int


def build_logs(
    resolved: ResolvedTrialArtifacts, phase: str | None = None
) -> list[TrialBuildLogRead]:
    """The image build logs beside the trial in *resolved*, from one listing of its
    folder, each tagged with *phase*, the run-folder choice that serves it. Blocking."""
    listing = run_file_pages(resolved)(resolved.trial_dir.name)
    return [
        TrialBuildLogRead(phase=phase, path=row.path, size_bytes=row.size_bytes)
        for row in listing.files
        if row.downloadable and IMAGE_BUILD_LOG.fullmatch(PurePosixPath(row.path).name)
    ]


def _unmasked(resolved: ResolvedTrialArtifacts, name: str) -> bool:
    """Whether *name*, served verbatim, holds none of the run's credentials."""
    return resolved.scrubber(name) == name


# Review (PR 1899), shown invalid: the masking helpers stay in this module. `CLAUDE.md`
# sets no file length, the module was 3,270 lines before this PR, and each helper
# reads this module's own resolve and catalog types.
def _without_masked_names(
    resolved: ResolvedTrialArtifacts, listing: TrialFileListing
) -> TrialFileListing:
    """*listing* without the files and folders whose names the run's scrubber masks."""
    return listing.model_copy(
        update={
            "files": [row for row in listing.files if _unmasked(resolved, row.path)],
            "directories": [
                path for path in listing.directories if _unmasked(resolved, path)
            ],
        }
    )


#: 452: suffixes the manifest listing calls text without opening the file. The
#: content route still sniffs, so a wrong guess refuses rather than serves.
_TEXT_SUFFIXES = frozenset(
    {
        "",
        ".jsonl",
        ".ndjson",
        ".log",
        ".out",
        ".err",
        ".yaml",
        ".yml",
        ".toml",
        ".ini",
        ".patch",
        ".diff",
        ".sql",
    }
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
    resolved: ResolvedTrialArtifacts,
) -> tuple[list[TrialFileRead], list[str]]:
    """The run folder `_run_folder` would walk, read from the stored tree's
    manifest, and the paths of this trial's entries that were cut from it."""
    tree = resolved.tree
    assert tree is not None
    base = resolved.trial_dir.parent
    job_prefix = () if base.as_posix() == "." else base.parts
    trial_name = resolved.trial_dir.name
    rows: dict[str, TrialFileRead] = {}
    root_log: LayerEntry | None = None
    cuts: list[str] = []
    for entry in tree.entries.values():
        if entry.directory:
            continue
        parts = tuple(entry.path.split("/"))
        if job_prefix and parts == ("harbor.log",):
            root_log = entry
            continue
        if parts[: len(job_prefix)] != job_prefix or len(parts) <= len(job_prefix):
            continue
        listed = parts[len(job_prefix) :]
        # Job-level files, then this trial's tree: a sibling trial's is not ours to cut.
        if len(listed) > 1 and listed[0] != trial_name:
            continue
        if len(listed) > _MAX_RUN_DEPTH + 2 or not all(map(_encodable, listed)):
            cuts.append("/".join(listed))
            continue
        path = "/".join(listed)
        # Every reader of these rows serves or records the path, so one named after
        # a saved key is left out here, for the route and the paged lister alike.
        if not all(map(_listable, listed)) or not _unmasked(resolved, path):
            continue
        rows[path] = _manifest_row(entry, path, tree.select)
    if (
        "harbor.log" not in rows
        and root_log is not None
        and _unmasked(resolved, "harbor.log")
    ):
        rows["harbor.log"] = _manifest_row(root_log, "harbor.log", tree.select)
    return [rows[path] for path in sorted(rows)], cuts


def read_run_file(
    resolved: ResolvedTrialArtifacts, path: str
) -> TrialFileContent | None:
    """One text file of the run folder, bounded to its tail and scrubbed. Blocking."""
    entry = _run_entry(resolved, path)
    read = _run_file_read(entry) if entry is not None else None
    if read is None:
        return None
    opened, row = read
    with opened:
        if not row.previewable:
            return None
        try:
            payload, truncated = opened.read_tail()
        except OSError:
            return None
    if payload is None:
        return None
    return TrialFileContent(
        **row.model_dump(),
        truncated=truncated,
        text=_scrubbed_tail(payload, truncated, resolved.scrubber),
    )


def _scrubbed_run_file(
    opened: _Opened, row: TrialFileRead, scrubber: Callable[[str], str]
) -> Iterator[str | bytes] | None:
    """Scrubbed chunks that own *opened*; None for a file that is not served."""
    if not row.downloadable:
        opened.close()
        return None
    if row.previewable:
        return _FileChunks(opened, _scrubbed_chunks(opened, scrubber))
    with opened:
        try:
            payload = opened.read_exact()
        except OSError:
            return None
    if payload is None:
        return None
    return iter((scrubber(payload.decode("latin-1")).encode("latin-1"),))


def _run_entry_download(
    resolved: ResolvedTrialArtifacts, entry: _Entry
) -> ArtifactDownload | None:
    """*entry* classified and scrubbed as a run file; None when it is not served."""
    read = _run_file_read(entry)
    if read is None:
        return None
    opened, row = read
    chunks = _scrubbed_run_file(opened, row, resolved.scrubber)
    if chunks is None:
        return None
    return ArtifactDownload(
        name=row.path,
        kind=entry.kind,
        media_type=row.media_type,
        filename=download_filename(resolved.trial_id, row.path),
        chunks=chunks,
    )


def open_run_file_download(
    resolved: ResolvedTrialArtifacts, path: str
) -> ArtifactDownload | None:
    """One run-folder file, scrubbed, as a download; None when not served."""
    entry = _run_entry(resolved, path)
    return None if entry is None else _run_entry_download(resolved, entry)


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


def _encoded(chunks: Iterator[str | bytes]) -> Iterator[bytes]:
    """Scrubbed chunks as bytes, closing the source however iteration ends."""
    try:
        for chunk in chunks:
            yield chunk.encode("utf-8") if isinstance(chunk, str) else chunk
    finally:
        # A generator abandoned mid-file still owns an open descriptor.
        getattr(chunks, "close", lambda: None)()


def _scrubbed_size(
    entry: _Entry, budget: int, scrubber: Callable[[str], str]
) -> tuple[str, int, float, TrialFileRead] | None:
    """A member's path, scrubbed size, mtime and row from one pass that discards
    the output; None for a file that is not packed. Refuses past *budget*."""
    read = _run_file_read(entry)
    if read is None:
        return None
    opened, row = read
    chunks = _scrubbed_run_file(opened, row, scrubber)
    if chunks is None:
        return None
    size = 0
    for data in _encoded(chunks):
        size += len(data)
        if size > budget:
            raise RunFolderTooLarge("run folder exceeds the archive cap")
    mtime = row.modified_at or datetime.now(tz=UTC)
    return row.path, size, mtime.timestamp(), row


class _Packed:
    """A member planned by the sizing pass: written by the second, which must
    produce exactly the bytes the first counted (the scrubber is deterministic)."""

    def __init__(
        self,
        info: tarfile.TarInfo,
        entry: _Entry | None,
        note: bytes = b"",
        row: TrialFileRead | None = None,
        scrubber: Callable[[str], str] = scrub,
    ):
        """Pack *entry* as classified by *row*, or the literal *note*."""
        self.info = info
        self.entry = entry
        self.note = note
        self.row = row
        self.scrubber = scrubber

    def chunks(self) -> Generator[bytes]:
        """The member's scrubbed bytes, read again from the tree."""
        if self.entry is None:
            yield self.note
            return
        assert self.row is not None
        opened = _open_entry(self.entry)
        chunks = (
            None
            if opened is None
            else _scrubbed_run_file(opened, self.row, self.scrubber)
        )
        if chunks is None:
            raise OSError("run folder changed while it was packed")
        yield from _encoded(chunks)


def _tar_gz(members: list[_Packed]) -> Generator[bytes]:
    """Frame the scrubbed run members and preserve the run-specific size error."""
    try:
        yield from tar_gz((member.info, member.chunks()) for member in members)
    except TarMemberSizeMismatch as exc:
        raise OSError("run folder changed while it was packed") from exc


def open_run_folder_archive(resolved: ResolvedTrialArtifacts) -> ArtifactDownload:
    """The whole run folder as one scrubbed tar.gz, streamed: a sizing pass now
    (so the cap refuses before a byte is sent), a writing pass as it is read."""
    folder = re.sub(r"[^A-Za-z0-9_.-]+", "-", resolved.trial_dir.parent.name) or "run"
    entries, truncated = _run_folder(resolved)
    total = 0
    omitted: list[str] = []
    members: list[_Packed] = []
    # Review (PR 1899), shown invalid as a cap request: a scrub is linear in saved keys
    # (0.07 s/MiB at 200, 0.54 s/MiB at 5,000, measured 2026-11-15) and no account or
    # incident is near that, so no archive gate or key limit is added (Code rule 12).
    for entry, _file_stat in entries:
        named = _unmasked(resolved, entry.name)
        sized = (
            _scrubbed_size(entry, MAX_RUN_ARCHIVE_BYTES - total, resolved.scrubber)
            if named
            else None
        )
        if sized is None:
            omitted.append(resolved.scrubber(entry.name))
            continue
        path, size, mtime, row = sized
        total += size
        info = tarfile.TarInfo(f"{folder}/{path}")
        info.size, info.mtime, info.mode = size, int(mtime), 0o644
        members.append(_Packed(info, entry, row=row, scrubber=resolved.scrubber))
    if omitted or truncated:
        # Never a silent gap: the archive says what it does not hold.
        note = _omission_note(omitted, truncated).encode("utf-8")
        if len(note) > MAX_RUN_ARCHIVE_BYTES - total:
            raise RunFolderTooLarge("run folder exceeds the archive cap")
        info = tarfile.TarInfo(f"{folder}/OMITTED.txt")
        info.size = len(note)
        info.mtime, info.mode = int(datetime.now(tz=UTC).timestamp()), 0o644
        members.append(_Packed(info, None, note))
    return ArtifactDownload(
        name=folder,
        kind="run-folder",
        media_type="application/gzip",
        filename=f"{folder}-run-folder.tar.gz",
        chunks=_tar_gz(members),
    )


class _FileChunks(Iterator[str]):
    """Chunks that own their open file: closing them closes it, even before the first
    chunk, when a generator's own ``finally`` never runs."""

    def __init__(self, opened: _Opened, chunks: Generator[str, None, None]) -> None:
        """Hold the file and the generator reading it."""
        self._opened = opened
        self._chunks = chunks

    def __next__(self) -> str:
        """The next chunk."""
        return next(self._chunks)

    def close(self) -> None:
        """Close the generator, then the file; both are safe to close twice."""
        try:
            self._chunks.close()
        finally:
            self._opened.close()


def _scrubbed_chunks(
    opened: _Opened, scrubber: Callable[[str], str]
) -> Generator[str, None, None]:
    """Read the file forwards, scrubbing each buffered window before it leaves.

    Blocking; `StreamingResponse` iterates a sync generator in a threadpool.
    """
    try:
        yield from _scrubbed_text_chunks(
            _decoded_chunks(opened, document=False), scrubber
        )
    finally:
        opened.close()


def _decoded_chunks(opened: _Opened, *, document: bool = True) -> Iterator[str]:
    """The file's chunks as text, never splitting a UTF-8 sequence. A JSON document
    decodes strictly and raises ``OSError`` when a local file changed while read."""
    decoder = codecs.getincrementaldecoder("utf-8")("strict" if document else "replace")
    for chunk in opened.chunks():
        yield decoder.decode(chunk)
    if document and not opened.unchanged():
        raise OSError("the file changed while it was read")
    yield decoder.decode(b"", final=True)


def _scrubbed_json_file_chunks(
    opened: _Opened,
    scrubber: Callable[[str], str],
    *,
    preserve_atif_structure: bool = False,
) -> Generator[str, None, None]:
    """Stream one JSON file through the structured scrub, holding one value at a time.

    Blocking; a malformed document ends the stream with ``ValueError``."""
    try:
        pending: list[str] = []
        size = 0
        lengths_of = getattr(scrubber, "composite_lengths", None)
        schema_drafts = (
            _draft3_schema_flags(opened)
            if preserve_atif_structure and callable(lengths_of) and lengths_of()
            else None
        )
        tokens = _JsonTokens(_decoded_chunks(opened))
        for piece in _scrubbed_json_tokens(
            tokens,
            scrubber,
            preserve_atif_structure=preserve_atif_structure,
            schema_drafts=schema_drafts,
        ):
            pending.append(piece)
            size += len(piece)
            if size >= _FLUSH_CHARS:
                yield "".join(pending)
                pending, size = [], 0
        if pending:
            yield "".join(pending)
    finally:
        opened.close()


class _JsonTokens:
    """JSON tokens read from text chunks: punctuation, raw strings and raw literals."""

    _PLAIN = re.compile(r'[^"\\]*')
    # JSON's whitespace is exactly space, tab, CR and LF; any other space is malformed.
    _LITERAL = re.compile(r'[^ \t\r\n,:\[\]{}"]+')
    _SPACE = re.compile(r"[ \t\r\n]*")

    def __init__(self, chunks: Iterable[str]) -> None:
        """Read *chunks* lazily; only the current token stays buffered."""
        self._chunks = iter(chunks)
        self._buffer = ""
        self._pos = 0

    def _end(self, pattern: re.Pattern[str], start: int) -> int:
        """Where *pattern*'s run from *start* ends; *start* when nothing matches."""
        match = pattern.match(self._buffer, start)
        return match.end() if match else start

    def _refill(self, keep_from: int) -> bool:
        """Keep the buffer from *keep_from* and append a chunk; False at the end."""
        for chunk in self._chunks:
            if chunk:
                self._buffer = self._buffer[keep_from:] + chunk
                self._pos -= keep_from
                return True
        return False

    def __iter__(self) -> Iterator[str]:
        """Yield each token's raw text in document order."""
        while True:
            self._pos = self._end(self._SPACE, self._pos)
            if self._pos == len(self._buffer):
                if not self._refill(self._pos):
                    return
                continue
            first = self._buffer[self._pos]
            if first in "{}[],:":
                self._pos += 1
                yield first
            elif first == '"':
                yield self._string()
            else:
                yield self._literal()

    def _string(self) -> str:
        """One quoted string, joined from parts so a long message is copied once."""
        # Held whole because the scrubber matches secrets across a string; everything
        # between strings streams, and a direct download has no size refusal or slot.
        parts: list[str] = []
        start = self._pos
        index = start + 1
        while True:
            index = self._end(self._PLAIN, index)
            if index < len(self._buffer) and self._buffer[index] == '"':
                parts.append(self._buffer[start : index + 1])
                self._pos = index + 1
                return "".join(parts)
            if index + 1 < len(self._buffer):  # an escape and the character it names
                index += 2
                continue
            parts.append(self._buffer[start:index])
            self._pos = index
            if not self._refill(index):
                raise ValueError("unterminated JSON string")
            start, index = 0, 0

    def _literal(self) -> str:
        """One number, ``true``, ``false`` or ``null``, joined across chunks."""
        parts: list[str] = []
        while True:
            end = self._end(self._LITERAL, self._pos)
            if end < len(self._buffer):
                parts.append(self._buffer[self._pos : end])
                self._pos = end
                return "".join(parts)
            parts.append(self._buffer[self._pos :])
            self._pos = len(self._buffer)
            if not self._refill(self._pos):
                return "".join(parts)


_PUNCTUATION = frozenset("{}[],:")
#: Under the nesting `json.loads` read (about 10,000), which these downloads used before
#: streaming; a 200 KB file nested 100,000 deep measured 30 MB of parser frames.
MAX_JSON_DEPTH = 9_000


def _json_events(tokens: Iterable[str]) -> Iterator[tuple[str, str, Any]]:
    """Each token as (role, raw text, decoded key or scalar), checked against JSON
    grammar to the end of the document; anything else raises ``ValueError``."""
    objects: list[bool] = []  # per open container: is it an object
    expect = "value"
    for token in tokens:
        value: Any = None
        if token in ("{", "[") and expect in ("value", "value-or-close"):
            if len(objects) >= MAX_JSON_DEPTH:
                raise ValueError("JSON nested deeper than json.loads reads")
            objects.append(token == "{")
            role = "open"
            expect = "key-or-close" if token == "{" else "value-or-close"
        elif (
            token in ("}", "]")
            and objects
            and objects[-1] == (token == "}")
            and expect
            in ("separator", "key-or-close" if token == "}" else "value-or-close")
        ):
            objects.pop()
            role, expect = "close", "separator" if objects else "end"
        elif token == "," and expect == "separator":
            role, expect = ",", "key" if objects[-1] else "value"
        elif token == ":" and expect == "colon":
            role, expect = ":", "value"
        elif token[:1] == '"' and expect in ("key", "key-or-close"):
            role, expect, value = "key", "colon", json.loads(token)
        elif token not in _PUNCTUATION and expect in ("value", "value-or-close"):
            role, value = "value", json.loads(token)
            expect = "separator" if objects else "end"
        else:
            raise ValueError(f"unexpected JSON token where a {expect} belongs")
        yield role, token, value
    if expect != "end":
        raise ValueError("unterminated JSON document")


@dataclass(slots=True)
class _ScrubFrame:
    """One open container of a streamed scrub."""

    is_object: bool
    containing: str | None  # the key this container is the value of
    key: str | None = None  # an object's current member key
    safe_keys: set[str] = field(default_factory=set)  # an object's emitted keys
    next_rank: int = 1  # the first collision name not yet tried in this object


@dataclass(slots=True)
class _CompositeCandidate:
    """An open container a streamed scrub holds while it may equal a JSON credential."""

    start: int  # its opener's index among the events read
    weight: int  # the hold weight read before its opener
    length: int  # the canonical characters read before its opener
    members: dict[str, int] | None  # an object's canonical member lengths by key
    depth: int  # its depth in the JSON document
    structural: bool  # an ATIF container that cannot be a saved credential
    duplicate: bool = False
    member_start: int = 0  # the canonical characters read before its current member
    key: str | None = None  # an object's current member key


@dataclass(slots=True)
class _CompositeFrame:
    """The path, schema role, and current key for one JSON container."""

    path: tuple[str, ...] | None
    is_object: bool
    schema_kind: str | None = None
    key: str | None = None
    seen_keys: dict[str, int] | None = None
    seen_key_length: int = 0
    schema_over_span: bool = False
    schema_draft3: bool = False


_ATIF_SCHEMA_ROOT_PATHS = frozenset(
    {
        ("agent", "tool_definitions", "[]", "parameters"),
        ("agent", "tool_definitions", "[]", "function", "parameters"),
    }
)
# Code rule 12 needs a dated incident for a cap; none is recorded.
# The 8 MiB MCP catalog admits this schema size, so preserve stored ATIF metadata.
_ATIF_SCHEMA_CHILD_KINDS = {
    "$anchor": "value",
    "$comment": "value",
    "$defs": "map",
    "$dynamicAnchor": "value",
    "$dynamicRef": "value",
    "$id": "value",
    "$recursiveAnchor": "value",
    "$recursiveRef": "value",
    "$ref": "value",
    "$schema": "value",
    "$vocabulary": "value",
    "additionalItems": "schema",
    "additionalProperties": "schema",
    "allOf": "array",
    "anyOf": "array",
    "contains": "schema",
    "const": "value",
    "contentEncoding": "value",
    "contentMediaType": "value",
    "contentSchema": "schema",
    "default": "value",
    "definitions": "map",
    "dependencies": "schema_or_value_array_map",
    "dependentRequired": "value_map",
    "dependentSchemas": "map",
    "deprecated": "value",
    "description": "value",
    "else": "schema",
    "enum": "value_array",
    "example": "value",
    "examples": "value_array",
    "exclusiveMaximum": "value",
    "exclusiveMinimum": "value",
    "format": "value",
    "if": "schema",
    "items": "schema_or_array",
    "maxContains": "value",
    "maxItems": "value",
    "maxLength": "value",
    "maxProperties": "value",
    "maximum": "value",
    "minContains": "value",
    "minItems": "value",
    "minLength": "value",
    "minProperties": "value",
    "minimum": "value",
    "multipleOf": "value",
    "not": "schema",
    "nullable": "value",
    "oneOf": "array",
    "pattern": "value",
    "patternProperties": "map",
    "prefixItems": "array",
    "properties": "map",
    "propertyNames": "schema",
    "readOnly": "value",
    "required": "value_array",
    "then": "schema",
    "title": "value",
    "type": "value_array",
    "uniqueItems": "value",
    "unevaluatedItems": "schema",
    "unevaluatedProperties": "schema",
    "writeOnly": "value",
}
_ATIF_OBJECT_PATHS = (
    frozenset(
        {
            (),
            ("agent",),
            ("agent", "extra"),
            ("agent", "tool_definitions", "[]"),
            ("agent", "tool_definitions", "[]", "function"),
            ("extra",),
            ("final_metrics",),
            ("steps", "[]"),
            ("steps", "[]", "extra"),
            ("steps", "[]", "extra", "tool_call_details"),
            ("steps", "[]", "extra", "tool_call_details", "*"),
            ("steps", "[]", "metrics"),
            ("steps", "[]", "metrics", "extra"),
            ("steps", "[]", "observation"),
            ("steps", "[]", "observation", "results", "[]"),
            ("steps", "[]", "observation", "results", "[]", "extra"),
            ("steps", "[]", "tool_calls", "[]"),
            ("steps", "[]", "tool_calls", "[]", "extra"),
        }
    )
    | _ATIF_SCHEMA_ROOT_PATHS
)
_ATIF_ARRAY_PATHS = frozenset(
    {
        ("agent", "tool_definitions"),
        ("steps",),
        ("steps", "[]", "observation", "results"),
        ("steps", "[]", "tool_calls"),
    }
)
# 2026-11-21: full paths used about 257 MB for an 8,000-level,
# 16,001-byte stream; only the known ATIF path depth is retained.
_MAX_ATIF_PATH_DEPTH = max(map(len, _ATIF_OBJECT_PATHS | _ATIF_ARRAY_PATHS))
_ATIF_DRAFT_3_SCHEMA_URIS = frozenset(
    {
        "http://json-schema.org/draft-03/schema#",
        "http://json-schema.org/draft-03/schema",
    }
)


def _draft3_schema_flags(opened: _Opened) -> list[bool]:
    """Read declared Draft 3 versions at direct ATIF tool-parameter schema roots."""
    paths: list[tuple[str, ...] | None] = []
    objects: list[bool] = []
    keys: list[str | None] = []
    schema_roots: list[bool] = []
    draft3: list[bool] = []
    schema_seen: list[bool] = []
    schema_ambiguous: list[bool] = []
    flags: list[bool] = []
    events = _json_events(_JsonTokens(_decoded_chunks(opened)))
    for role, token, value in events:
        if role == "open":
            path: tuple[str, ...] | None
            if not paths:
                path = ()
            else:
                parent = paths[-1]
                if parent is None or len(parent) >= _MAX_ATIF_PATH_DEPTH:
                    path = None
                elif objects[-1]:
                    path = (*parent, keys[-1] if keys[-1] is not None else "")
                else:
                    path = (*parent, "[]")
            paths.append(path)
            objects.append(token == "{")
            keys.append(None)
            schema_roots.append(token == "{" and path in _ATIF_SCHEMA_ROOT_PATHS)
            draft3.append(False)
            schema_seen.append(False)
            schema_ambiguous.append(False)
        elif role == "key" and keys:
            keys[-1] = value
            if schema_roots[-1] and value == "$schema":
                if schema_seen[-1]:
                    schema_ambiguous[-1] = True
                schema_seen[-1] = True
                draft3[-1] = False
        elif role == "value" and keys and schema_roots[-1] and keys[-1] == "$schema":
            draft3[-1] = not schema_ambiguous[-1] and value in _ATIF_DRAFT_3_SCHEMA_URIS
        elif role == "close" and keys:
            if schema_roots.pop():
                flags.append(draft3[-1])
            paths.pop()
            objects.pop()
            keys.pop()
            draft3.pop()
            schema_seen.pop()
            schema_ambiguous.pop()
    return flags


# This single-use matcher shares `_JsonTokens` and `_json_events` with artifact readers.
# Its ATIF path policy has one caller, so it stays with this event loop.
def _composite_events(
    events: Iterator[tuple[str, str, Any]],
    scrubber: Callable[[str], str],
    *,
    preserve_atif_structure: bool = False,
    schema_drafts: list[bool] | None = None,
) -> Iterator[tuple[str, str, Any]]:
    """Match credentials and fail closed on ambiguity or over-bound candidates.
    Preserve structural ATIF containers while matching nested credentials.
    """
    lengths_of = getattr(scrubber, "composite_lengths", None)
    match = getattr(scrubber, "scrub_composite", None)
    if not callable(lengths_of) or not callable(match) or not (lengths := lengths_of()):
        yield from events
        return
    # This data-derived span is the longest registered composite credential.
    span = max(lengths)
    held: list[tuple[str, str, Any]] = []  # buffered events, indexed from held_start
    held_start = first = weight = length = 0  # absolute index of `held[0]`
    candidates: deque[_CompositeCandidate] = deque()  # open, outermost first
    masked: dict[int, tuple[int, str]] = {}  # a held match: start -> (end, marker)
    masked_starts: deque[int] = deque()  # match starts in document order
    fail_closed_marker = "[redacted:credential]"
    skip_depth = 0
    pending_duplicate_value = False
    frames: list[_CompositeFrame] = []
    schema_draft_index = 0

    def path_for_open() -> tuple[str, ...] | None:
        """The field path of the next container."""
        if not preserve_atif_structure:
            return None
        if not frames:
            return ()
        parent = frames[-1]
        if parent.path is None or len(parent.path) >= _MAX_ATIF_PATH_DEPTH:
            return None
        if parent.is_object:
            return (*parent.path, parent.key if parent.key is not None else "")
        return (*parent.path, "[]")

    def schema_draft_for_open(path: tuple[str, ...] | None, token: str) -> bool:
        """Inherit the declared dialect, or read it for a parameter schema root."""
        nonlocal schema_draft_index
        if token == "{" and path in _ATIF_SCHEMA_ROOT_PATHS:
            if schema_drafts is None:
                return False
            draft3 = (
                schema_drafts[schema_draft_index]
                if schema_draft_index < len(schema_drafts)
                else False
            )
            schema_draft_index += 1
            return draft3
        return frames[-1].schema_draft3 if frames else False

    def schema_kind_for_open(path: tuple[str, ...] | None, token: str) -> str | None:
        """Classify schema containers without assigning schema roles to data values."""
        if path in _ATIF_SCHEMA_ROOT_PATHS and token == "{":
            return "schema"
        if not frames:
            return None
        parent = frames[-1]
        if parent.schema_kind == "value_map" and parent.is_object and token == "[":
            return "value_array"
        if (
            parent.schema_kind in {"map", "schema_or_value_array_map"}
            and parent.is_object
        ):
            if token == "{":
                return "schema"
            if parent.schema_kind == "schema_or_value_array_map" and token == "[":
                return "value_array"
            return None
        if parent.schema_kind == "array" and not parent.is_object:
            return "schema" if token == "{" else None
        if parent.schema_kind != "schema" or not parent.is_object:
            return None
        kind = _ATIF_SCHEMA_CHILD_KINDS.get(parent.key or "")
        if kind == "schema_or_array":
            return {"{": "schema", "[": "array"}.get(token)
        if (
            kind in {"schema", "map", "value_map", "schema_or_value_array_map"}
            and token == "{"
        ):
            return kind
        if kind in {"array", "value_array"} and token == "[":
            return kind
        return None

    def is_atif_structure(
        token: str, path: tuple[str, ...] | None, schema_kind: str | None
    ) -> bool:
        """Whether this direct trajectory container is structural ATIF data."""
        if schema_kind is not None:
            return (
                token == "{"
                and schema_kind
                in {"map", "schema", "value_map", "schema_or_value_array_map"}
            ) or (token == "[" and schema_kind in {"array", "value_array"})
        if path is None:
            return False
        if token == "[":
            return path in _ATIF_ARRAY_PATHS
        return token == "{" and (
            path in _ATIF_OBJECT_PATHS
            or any(
                len(pattern) == len(path)
                and "*" in pattern
                and all(
                    expected == "*" or expected == actual
                    for expected, actual in zip(pattern, path, strict=True)
                )
                for pattern in _ATIF_OBJECT_PATHS
            )
        )

    def flush_before(stop: int) -> Iterator[tuple[str, str, Any]]:
        """Emit buffered events before the container being failed closed."""
        nonlocal first
        while first < stop:
            if first in masked:
                end, marker = masked.pop(first)
                masked_starts.popleft()
                yield "masked", "", marker
                first = end
            else:
                yield held[first - held_start]
                first += 1

    def clear_skipped(next_index: int) -> None:
        """Discard the skipped container's buffer and reset candidate counts."""
        nonlocal held_start, first, weight, length
        held.clear()
        candidates.clear()
        masked.clear()
        masked_starts.clear()
        held_start = first = next_index
        weight = length = 0

    def install_mask(start: int, end: int, marker: str) -> None:
        """Replace nested masks, then install a covering range in document order."""
        # A covering match supersedes nested credential matches within its range.
        while masked_starts and masked_starts[-1] > start:
            del masked[masked_starts.pop()]
        masked[start] = (end, marker)
        masked_starts.append(start)

    def end_member(top: _CompositeCandidate) -> None:
        """Count *top*'s finished member once: a repeated key keeps only its last."""
        nonlocal length
        if top.members is None or top.key is None:
            return
        size = length - top.member_start
        if (earlier := top.members.get(top.key)) is not None:
            length -= earlier + 1  # the dropped member and its comma
        top.members[top.key] = size

    def retain_duplicate_keys(candidate: _CompositeCandidate) -> None:
        """Transfer bounded member keys when a structural candidate leaves the hold."""
        if candidate.members is None or candidate.depth > len(frames):
            return
        frame = frames[candidate.depth - 1]
        if not frame.is_object:
            return
        if frame.schema_kind == "schema":
            frame.schema_over_span = True
        keys = candidate.members
        if frame.key is not None:
            keys.setdefault(frame.key, 0)
        key_length = sum(canonical_json_length(key) for key in keys)
        candidate.members = None
        if key_length <= span:
            frame.seen_keys = keys
            frame.seen_key_length = key_length

    for index, (role, token, value) in enumerate(events):
        if skip_depth:
            skip_depth += int(role == "open") - int(role == "close")
            if role == "key" and frames:
                frames[-1].key = value
            elif role == "open":
                open_path = path_for_open()
                schema_kind = schema_kind_for_open(open_path, token)
                frames.append(
                    _CompositeFrame(
                        open_path,
                        token == "{",
                        schema_kind,
                        schema_draft3=schema_draft_for_open(open_path, token),
                    )
                )
            elif role == "close" and frames:
                frames.pop()
            if skip_depth == 0:
                clear_skipped(index + 1)
            continue
        open_path = path_for_open() if role == "open" else None
        schema_kind = schema_kind_for_open(open_path, token) if role == "open" else None
        schema_draft3 = (
            schema_draft_for_open(open_path, token) if role == "open" else False
        )
        duplicate_scalar = pending_duplicate_value and role == "value"
        if pending_duplicate_value and role in ("open", "value"):
            pending_duplicate_value = False
            if role == "open":
                yield "masked", "", fail_closed_marker
                skip_depth = 1
                frames.append(
                    _CompositeFrame(
                        open_path,
                        token == "{",
                        schema_kind,
                        schema_draft3=schema_draft3,
                    )
                )
                continue
        top = candidates[-1] if candidates else None
        frame = frames[-1] if frames and frames[-1].is_object else None
        unknown_schema_scalar = (
            role == "value"
            and bool(frames)
            and frames[-1].schema_kind == "schema"
            and frames[-1].schema_over_span
            and frames[-1].key not in _ATIF_SCHEMA_CHILD_KINDS
        )
        invalid_schema_map_scalar = (
            role == "value"
            and bool(frames)
            and frames[-1].schema_kind
            in {"map", "schema_or_value_array_map", "value_map"}
            and not isinstance(value, bool)
            and not (
                frames[-1].schema_kind == "schema_or_value_array_map"
                and frames[-1].schema_draft3
                and isinstance(value, str)
            )
        )
        duplicate_key = role == "key" and (
            (top is not None and top.members is not None and value in top.members)
            or (
                frame is not None
                and frame.seen_keys is not None
                and value in frame.seen_keys
            )
        )
        if duplicate_key:
            candidate = next(
                (
                    candidate
                    for candidate in reversed(candidates)
                    if candidate.members is not None and candidate.depth == len(frames)
                ),
                None,
            )
            if candidate is None:
                pending_duplicate_value = True
            else:
                candidate.duplicate = True
        structural = role == "open" and is_atif_structure(token, open_path, schema_kind)
        if role == "key":
            size = canonical_json_length(value) if candidates else 0
        elif role == "value":
            # With no open candidate, this scalar cannot form a composite match.
            if candidates:
                try:
                    size = canonical_json_length(value)
                except (TypeError, ValueError):
                    size = span + 1  # no canonical text: no container around it matches
            else:
                size = 0
        else:
            size = 1
        if top is not None and role in (",", "close"):
            end_member(top)
        if role == "open":
            candidates.append(
                _CompositeCandidate(
                    index,
                    weight,
                    length,
                    {} if token == "{" else None,
                    len(frames) + 1,
                    structural,
                )
            )
        # Count dropped duplicate members, but use the form retained for matching.
        weight += size
        length += size
        # Kept without its raw text, which can be any length for the same value.
        held.append((role, token if role in ("open", "close") else "", value))
        if role == "key" and top is not None:
            top.key = value
        if role == "key" and frames:
            frame = frames[-1]
            frame.key = value
            if (
                frame.schema_kind == "schema"
                and value not in _ATIF_SCHEMA_CHILD_KINDS
                and candidates
                and candidates[-1].depth == len(frames)
            ):
                candidates[-1].structural = False
            if frame.seen_keys is not None and value not in frame.seen_keys:
                key_weight = canonical_json_length(value)
                if frame.seen_key_length + key_weight > span:
                    # Distinct key names alone now exceed any registered match.
                    # Nested values still open their own credential candidates.
                    frame.seen_keys = None
                    frame.seen_key_length = 0
                else:
                    frame.seen_keys[value] = 0
                    frame.seen_key_length += key_weight
        elif role in ("open", ",") and candidates:
            candidates[-1].member_start = length
        if duplicate_scalar or unknown_schema_scalar or invalid_schema_map_scalar:
            install_mask(index, index + 1, fail_closed_marker)
        if candidates and weight - candidates[0].weight > span:
            failed_closed = False
            while candidates and weight - candidates[0].weight > span:
                if candidates[0].structural and not candidates[0].duplicate:
                    retain_duplicate_keys(candidates.popleft())
                    continue
                start = candidates[0].start
                skip_depth = (
                    len(frames)
                    - candidates[0].depth
                    + 1
                    + int(role == "open")
                    - int(role == "close")
                )
                yield from flush_before(start)
                yield "masked", "", fail_closed_marker
                clear_skipped(index + 1)
                failed_closed = True
                break
            if failed_closed:
                if role == "open":
                    frames.append(
                        _CompositeFrame(
                            open_path,
                            token == "{",
                            schema_kind,
                            schema_draft3=schema_draft3,
                        )
                    )
                elif role == "close" and frames:
                    frames.pop()
                continue
        if role == "close" and candidates:
            closed = candidates.pop()
            # A nest's containers differ in length: one per length is canonicalised.
            marker = None
            if length - closed.length in lengths:
                start = closed.start - held_start
                end = index + 1 - held_start
                marker = match(_held_value(held[start:end]))
            if closed.duplicate:
                install_mask(
                    closed.start,
                    index + 1,
                    marker or fail_closed_marker,
                )
            elif marker is not None:
                install_mask(closed.start, index + 1, marker)
        limit = candidates[0].start if candidates else index + 1
        while first < limit:
            if first in masked:
                end, marker = masked.pop(first)
                masked_starts.popleft()
                yield "masked", "", marker
                first = end
            else:
                yield held[first - held_start]
                first += 1
        consumed = first - held_start
        if consumed and consumed * 2 >= len(held):
            del held[:consumed]
            held_start = first
        if role == "open":
            frames.append(
                _CompositeFrame(
                    open_path,
                    token == "{",
                    schema_kind,
                    schema_draft3=schema_draft3,
                )
            )
        elif role == "close" and frames:
            frames.pop()


def _held_value(held: list[tuple[str, str, Any]]) -> Any:
    """The container a closed run of events spells, as `json.loads` reads it."""
    open_containers: list[Any] = []
    keys: list[str | None] = []
    closed: Any = None
    for role, token, value in held:
        if role == "key":
            keys[-1] = value
        elif role == "close":
            closed = open_containers.pop()
            keys.pop()
        elif role in ("open", "value"):
            node = ({} if token == "{" else []) if role == "open" else value
            if open_containers and isinstance(open_containers[-1], dict):
                open_containers[-1][keys[-1]] = node
            elif open_containers:
                open_containers[-1].append(node)
            if role == "open":
                open_containers.append(node)
                keys.append(None)
    return closed


def _scrubbed_json_tokens(
    tokens: Iterable[str],
    scrubber: Callable[[str], str],
    *,
    preserve_atif_structure: bool = False,
    schema_drafts: list[bool] | None = None,
) -> Iterator[str]:
    """Re-emit JSON tokens under `scrub_structure`'s key context, a scalar at a time.

    A token out of JSON grammar raises ``ValueError``; no value is read as a key."""
    stack: list[_ScrubFrame] = []

    def context() -> str | None:
        """The key a value at this position is scrubbed under."""
        if not stack:
            return None
        frame = stack[-1]
        if not frame.is_object or (
            frame.containing and is_sensitive_key(frame.containing)
        ):
            return frame.containing
        return frame.key

    for role, token, value in _composite_events(
        _json_events(tokens),
        scrubber,
        preserve_atif_structure=preserve_atif_structure,
        schema_drafts=schema_drafts,
    ):
        if role == "masked":
            # A registered JSON credential matches whole first, as in the parsed path.
            yield json.dumps(value, ensure_ascii=False)
        elif role == "open":
            stack.append(_ScrubFrame(token == "{", context()))
            yield token
        elif role == "close":
            stack.pop()
            yield token
        elif role in (",", ":"):
            yield f"{role} "
        elif role == "key":
            frame = stack[-1]
            safe_key = scrubber(value)
            # Named in arrival order: the first collider keeps its marker (the parsed
            # path renames all; matching needs a second read), as both mask every key.
            # Only marker-holding keys can collide, so only they are kept, literal
            # markers in the source included, never outgrowing the object read.
            if "[redacted:" in safe_key:
                while safe_key in frame.safe_keys:
                    safe_key = credential_key_name(frame.next_rank)
                    frame.next_rank += 1
                frame.safe_keys.add(safe_key)
            frame.key = value
            yield json.dumps(safe_key, ensure_ascii=False)
        else:
            safe = scrub_structure(value, scrubber, containing_key=context())
            yield from json.JSONEncoder(ensure_ascii=False).iterencode(safe)


def _scrubbed_json_chunks(
    document: dict[str, Any], scrubber: Callable[[str], str]
) -> Generator[str, None, None]:
    """Scrub complete values before serialization to preserve credential boundaries."""
    yield from _scrubbed_json_value(document, scrubber)


def _scrubbed_json_value(
    value: Any, scrubber: Callable[[str], str], containing_key: str | None = None
) -> Iterator[str]:
    """Serialize one value at a time with the shared structured-secret policy."""
    composite = getattr(scrubber, "scrub_composite", None)
    marker = composite(value) if callable(composite) else None
    if marker is not None:
        # A registered JSON credential matches whole first, as in `scrub_structure`.
        yield json.dumps(marker, ensure_ascii=False)
    elif isinstance(value, dict):
        safe_keys = scrub_structure(dict.fromkeys(value), scrubber)
        yield "{"
        for index, ((key, child), safe_key) in enumerate(
            zip(value.items(), safe_keys, strict=True)
        ):
            if index:
                yield ", "
            yield json.dumps(safe_key, ensure_ascii=False) + ": "
            context = (
                containing_key
                if containing_key and is_sensitive_key(containing_key)
                else key
            )
            yield from _scrubbed_json_value(child, scrubber, context)
        yield "}"
    elif isinstance(value, list):
        yield "["
        for index, child in enumerate(value):
            if index:
                yield ", "
            yield from _scrubbed_json_value(child, scrubber, containing_key)
        yield "]"
    else:
        safe = scrub_structure(value, scrubber, containing_key=containing_key)
        yield from json.JSONEncoder(ensure_ascii=False).iterencode(safe)


def _scrubbed_text_chunks(
    chunks: Iterable[str], scrubber: Callable[[str], str]
) -> Iterator[str]:
    """Scrub *chunks* in this module's windows."""
    return scrubbed_text_chunks(
        chunks,
        scrubber=scrubber,
        read_bytes=_DOWNLOAD_READ_BYTES,
        flush_chars=_FLUSH_CHARS,
        max_buffer_chars=_MAX_BUFFER_CHARS,
    )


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


def _owned_file(file_stat: os.stat_result) -> None:
    """Our own single-link regular file that no one else can write, of any size."""
    if (
        not stat.S_ISREG(file_stat.st_mode)
        or file_stat.st_uid != os.geteuid()
        or file_stat.st_nlink != 1
        or stat.S_IMODE(file_stat.st_mode) & 0o022
    ):
        raise OSError("trial artifact is not a safe regular file")


def _safe_file(file_stat: os.stat_result) -> None:
    """An `_owned_file` small enough to read."""
    _owned_file(file_stat)
    if file_stat.st_size > MAX_SOURCE_BYTES:
        raise OSError("trial artifact is not a safe regular file")


def _stored_entry(tree: StoredTree, entry: _Entry) -> LayerEntry | None:
    """The stored file *entry* names, or ``None`` when absent or past the read cap."""
    found = tree.file(entry.stored_path)
    return None if found is None or (found.size or 0) > MAX_SOURCE_BYTES else found


def stored_run_file(resolved: ResolvedTrialArtifacts, path: str) -> LayerEntry | None:
    """The stored object behind a run-folder path, opening nothing; ``None`` for a
    path the tree does not serve. The object's bytes are raw, never scrubbed."""
    entry = _run_entry(resolved, path)
    if entry is None or entry.tree is None:
        return None
    return _stored_entry(entry.tree, entry)


def _open_entry(entry: _Entry) -> _Opened | None:
    """Open one catalog entry, or ``None`` when it is absent or unsafe."""
    if entry.tree is not None:
        found = _stored_entry(entry.tree, entry)
        return None if found is None else _StoredFile(entry.tree.storage, found)
    opened = _open_local(entry)
    return None if opened is None else _LocalFile(*opened)


def _open_local(
    entry: _Entry, check: Callable[[os.stat_result], None] | None = None
) -> tuple[int, os.stat_result] | None:
    """Descriptor-relative open of a host file, or None if *check* refuses it."""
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
            (check or _safe_file)(file_stat)
        except BaseException:
            os.close(descriptor)
            raise
        return descriptor, file_stat
    except OSError:
        return None
    finally:
        for root in reversed(roots):
            os.close(root)


def _stat_entry(entry: _Entry) -> _Stat | None:
    """Size and mtime of an entry's file, or None."""
    opened = _open_entry(entry)
    if opened is None:
        return None
    opened.close()
    return opened.size, opened.modified_at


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


def read_retained_reward_details(
    resolved: ResolvedTrialArtifacts,
    *,
    validate: Callable[[], bool] | None = None,
) -> dict[str, Any] | None:
    """Read bounded root/step evidence; refuse incomplete or unsafe collections."""
    if resolved.tree is not None:
        return _stored_reward_details(resolved, resolved.tree, validate)
    collected: dict[str, Any] = {}
    remaining = MAX_ARTIFACT_BYTES
    identities: dict[tuple[str, ...], tuple[tuple[int, ...], bytes]] = {}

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
        """Merge one reward-details document, keeping its identity and bytes."""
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
        identities[segments] = (identity(file_stat), payload)
        remaining -= len(payload)
        document = json.loads(scrub(payload.decode("utf-8")))
        if not isinstance(document, dict):
            raise ValueError("reward details must be an object")
        merge_reward_detail_document(collected, document, prefix)

    def finish(root: int) -> dict[str, Any] | None:
        """Validate, then refuse if any file read changed: a same-size rewrite within
        one Linux timer tick keeps its stat identity, so the bytes are compared too."""
        if validate is not None and not validate():
            return None
        # Review (local, STA-742), kept: raw bytes, not a digest; MAX_ARTIFACT_BYTES
        # bounds them, and sha256 cost ~16x the compare. An A-B-A rewrite in validate
        # still passes, but the host inspector refuses an artifact whose ctime is not
        # END's, so every write would have to fall within END's own timer tick.
        for segments, (expected, payload) in identities.items():
            with ExitStack() as stack:
                parent = root
                for segment in segments:
                    parent = stack.enter_context(open_directory(parent, segment))
                descriptor = os.open(
                    "reward-details.json", _file_flags(), dir_fd=parent
                )
                try:
                    current = os.fstat(descriptor)
                    # Review (bot, PR 3828), kept: this read follows validate, so a
                    # write after its bytes are read postdates the attestation, as one
                    # after finish returns does; a post-read mtime/ctime check misses a
                    # same-tick rewrite too, which is why the bytes are compared.
                    if (
                        identity(current) != expected
                        or _read_exact(descriptor, current) != payload
                    ):
                        return None
                finally:
                    os.close(descriptor)
        return collected or None

    try:
        _require_descriptor_traversal()
        with open_directory(None, Path(resolved.trial_dir)) as root:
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


def _stored_reward_details(
    resolved: ResolvedTrialArtifacts,
    tree: StoredTree,
    validate: Callable[[], bool] | None,
) -> dict[str, Any] | None:
    """`read_retained_reward_details` over a stored tree: the same root and step
    files and limits, each read verified against its content address."""
    trial = resolved.trial_dir.as_posix()
    collected: dict[str, Any] = {}
    remaining = MAX_ARTIFACT_BYTES

    def read_detail(directory: str, prefix: str | None, *, optional: bool) -> None:
        """Merge one reward-details document from *directory* under the budget."""
        nonlocal remaining
        entry = tree.file(f"{directory}/verifier/reward-details.json")
        if entry is None:
            if optional:
                return
            raise ValueError("a step's reward details are missing")
        if (entry.size or 0) > remaining:
            raise ValueError("reward details exceed the collection limit")
        payload = _StoredFile(tree.storage, entry).read_exact()
        remaining -= len(payload)
        document = json.loads(scrub(payload.decode("utf-8")))
        if not isinstance(document, dict):
            raise ValueError("reward details must be an object")
        merge_reward_detail_document(collected, document, prefix)

    steps_dir = f"{trial}/steps/"
    names: set[str] = set()
    try:
        for path, entry in tree.entries.items():
            if not path.startswith(steps_dir):
                continue
            name, _, rest = path[len(steps_dir) :].partition("/")
            if not rest and not entry.directory:
                raise ValueError("unsafe or oversized step directory")
            names.add(name)
            if len(names) > 1_000:
                raise ValueError("unsafe or oversized step directory")
        read_detail(trial, None, optional=True)
        for name in sorted(names):
            read_detail(f"{steps_dir}{name}", name, optional=False)
    except (OSError, ValueError, RecursionError):
        return None
    if validate is not None and not validate():
        return None
    return collected or None

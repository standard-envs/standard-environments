"""A trial's on-disk traces, listed and served bounded and scrubbed (137.5).

Three things Harbor writes for every run have never had a reader:
``agent/<agent_name>.txt`` (the raw agent transcript that is the streaming
floor), ``agent/trajectory.json`` (the sealed ATIF document), ``harbor.log``
(the operator-level process log), and ``verifier/reward-details.json`` (the
per-criterion verdict). The principal's round-2 note is the requirement: "even
if it doesnt grade it should show the trajectory if it completed.. clickable
and you see all traces available in the run".

**A closed catalog, not a file browser.** The only names this module will ever
resolve are the four computed in :func:`_catalog`. A request naming anything
else does not reach the filesystem at all, so there is no traversal to defend
against in the first place -- the descriptor discipline below is the second
layer, for the case where the *job row itself* points somewhere unexpected.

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

import codecs
import os
import re
import stat
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import sqlalchemy as sa
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import JobSubmission, Trial
from ge_api.services.visibility import public_task_trial_clause
from ge_core.live_trajectory import safe_trial_directory
from ge_core.ports.identity import Principal
from ge_core.scrubber import scrub

#: The same shape ``ge_worker.native_tail`` accepts for an agent transcript.
_AGENT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")

#: What one fetch may return. A long run's transcript is larger than this
#: (210 KiB after four minutes of antigravity, so hours are plausible), which
#: is why an oversized file serves its **tail**: the end of a transcript is the
#: part a reader opened it for, and refusing outright would make exactly the
#: longest runs the ones with no visible trace.
MAX_ARTIFACT_BYTES = 4 * 1024 * 1024

#: A file larger than this is not a trace we are willing to stat, open, and
#: seek through on an API worker thread.
MAX_SOURCE_BYTES = 512 * 1024 * 1024

#: Download streaming: bytes per read, and the buffer thresholds that keep the
#: scrubber's window bounded (140.C). `_MAX_BUFFER_CHARS` is the pathological
#: escape hatch for a file with no safe cut point at all.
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


class TrialArtifactRead(BaseModel):
    """One trace a trial produced, as a listing row.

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


class TrialArtifactContent(TrialArtifactRead):
    """One trace's text, scrubbed. ``text`` is the tail when ``truncated``."""

    text: str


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
    chunks: Iterator[str]


@dataclass(frozen=True, slots=True)
class ResolvedTrialArtifacts:
    trial_id: UUID
    trial_dir: Path
    job_dir: Path
    agent_name: str


def trial_traces_visible_to(principal: Principal) -> sa.ColumnElement[bool]:
    """Traces are readable exactly where the trial is (rulings 7, 13-14;
    the old succeeded-run disjunct leaked private transcripts -- PR 102)."""
    if principal.is_admin:
        return sa.true()
    own = Trial.submitted_by == principal.user_id
    return sa.or_(own, public_task_trial_clause())


async def resolve_trial_artifacts(
    session: AsyncSession, principal: Principal, trial_id: UUID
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
    try:
        trial_dir = safe_trial_directory(Path(job.output_dir), trial.trial_name)
    except (OSError, ValueError):
        return None
    # ``harbor.log`` belongs to the *job*, one level above Harbor's output
    # directory: the local runner spawns with ``cwd=job_dir`` and
    # ``--output-dir <job_dir>/jobs/<job_id>`` (ge_core.adapters.local_runner).
    try:
        job_dir = Path(job.output_dir).resolve().parent.parent
    except OSError:
        return None
    return ResolvedTrialArtifacts(
        trial_id=trial_id,
        trial_dir=trial_dir,
        job_dir=job_dir,
        agent_name=trial.agent_name,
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


def list_artifacts(resolved: ResolvedTrialArtifacts) -> list[TrialArtifactRead]:
    """The catalog entries that exist and are safe to read. Blocking."""
    rows: list[TrialArtifactRead] = []
    for entry in _catalog(resolved):
        stat_result = _stat_entry(entry)
        if stat_result is None:
            continue
        rows.append(
            TrialArtifactRead(
                name=entry.name,
                kind=entry.kind,
                media_type=_ARTIFACT_KIND_MEDIA[entry.kind],
                size_bytes=stat_result.st_size,
                modified_at=datetime.fromtimestamp(stat_result.st_mtime, tz=UTC),
                truncated=stat_result.st_size > MAX_ARTIFACT_BYTES,
            )
        )
    return rows


def read_artifact(
    resolved: ResolvedTrialArtifacts, name: str
) -> TrialArtifactContent | None:
    """One named artifact, bounded and scrubbed. Blocking.

    ``None`` covers "not in the catalog", "not on disk", and "refused by the
    safety checks" identically -- the client's remedy is the same in all three
    and distinguishing them would report on the operator's filesystem.
    """
    entry = next((item for item in _catalog(resolved) if item.name == name), None)
    if entry is None:
        return None
    opened = _open_entry(entry)
    if opened is None:
        return None
    descriptor, file_stat = opened
    try:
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
        media_type=_ARTIFACT_KIND_MEDIA[entry.kind],
        size_bytes=file_stat.st_size,
        modified_at=datetime.fromtimestamp(file_stat.st_mtime, tz=UTC),
        truncated=truncated,
        # Every byte, without exception. The raw transcript is whatever the
        # agent printed, and agents print their environment.
        text=scrub(payload.decode("utf-8", errors="replace")),
    )


def download_filename(trial_id: UUID, name: str) -> str:
    """`<trial>-agent-trajectory.json`: two trials' trajectories must not
    collide in one download directory."""
    return f"{trial_id}-{name.replace('/', '-')}"


def open_artifact_download(
    resolved: ResolvedTrialArtifacts, name: str
) -> ArtifactDownload | None:
    """The FULL scrubbed artifact as a bounded-memory stream (140.C).

    No 4 MiB tail cap here -- that bound exists so one JSON response stays
    small, and the whole point of a download is the part it cuts off.
    """
    entry = next((item for item in _catalog(resolved) if item.name == name), None)
    if entry is None:
        return None
    opened = _open_entry(entry)
    if opened is None:
        return None
    descriptor, file_stat = opened
    return ArtifactDownload(
        name=entry.name,
        kind=entry.kind,
        media_type=_ARTIFACT_KIND_MEDIA[entry.kind],
        filename=download_filename(resolved.trial_id, entry.name),
        chunks=_scrubbed_chunks(descriptor, file_stat),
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


def _drop_partial_prefix(payload: bytes) -> bytes:
    for offset in range(min(4, len(payload))):
        if payload[offset] & 0xC0 != 0x80:
            return payload[offset:]
    return payload

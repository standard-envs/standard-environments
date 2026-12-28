"""All that is kept of a workflow, as one `.zip` for its owner (ADR-0086): its runs'
files, its uploads and what the refinement service holds. It is whole or breaks off."""

from __future__ import annotations

import io
import json
import tarfile
from collections.abc import AsyncIterator, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from typing import IO, Any
from uuid import UUID

import sqlalchemy as sa
from anyio import CancelScope, from_thread
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import iterate_in_threadpool
from starlette.types import Receive, Scope, Send

from ge_api.db.tables import TraceGroup, TraceLane, TraceRun, TraceSession
from ge_api.db.tables.traces import TraceGroupStatus
from ge_api.services.refinement_linear import REPORT_PREFIX
from ge_api.services.refinement_service import OpenArchive
from ge_api.services.zip_stream import Incomplete, Member, inside_folder, zipped
from ge_core.gcp_batch.objects import (
    NamedObjectMissing,
    NamedObjectStore,
    WorkflowSaveStore,
)
from ge_core.ports.storage import ObjectStorage

_CHUNK = 1024 * 1024
#: What every whole tar ends with.
_END = bytes(2 * tarfile.BLOCKSIZE)
#: What an upload's group and each of its lanes say of themselves in `group.json`.
_GROUP = ("group_id", "label", "source", "status", "failure", "uploaded_at")
_LANE = ("lane_id", "parent_lane_id", "agent_id", "harness", "event_count")
_LANE_TIMES = ("started_at", "ended_at")


@dataclass
class Uploads:
    """The uploaded traces of a workflow, by the names they get."""

    #: The stored digest of each file, by its path.
    files: dict[str, str] = field(default_factory=dict)
    #: The `group.json` of each upload, by its path.
    about: dict[str, bytes] = field(default_factory=dict)
    #: The labels of those whose masked copy isn't made yet.
    converting: list[str] = field(default_factory=list)


async def read_uploads(session: AsyncSession, folder_id: UUID) -> Uploads:
    """Every upload of the workflow, oldest first, with each lane's saved files."""
    groups = await session.scalars(
        sa.select(TraceGroup)
        .where(TraceGroup.folder_id == folder_id)
        .order_by(TraceGroup.uploaded_at, TraceGroup.group_id)
    )
    lanes = await session.scalars(
        sa.select(TraceLane)
        .join(TraceGroup, TraceGroup.group_id == TraceLane.group_id)
        .where(TraceGroup.folder_id == folder_id)
        .order_by(TraceLane.depth, TraceLane.lane_id)
    )
    of_group: dict[UUID, list[TraceLane]] = {}
    for lane in lanes:
        of_group.setdefault(lane.group_id, []).append(lane)
    found = Uploads()
    for group in groups:
        # Until then only the original exists, which nothing has masked.
        if group.status in (TraceGroupStatus.UPLOADED, TraceGroupStatus.CONVERTING):
            found.converting.append(group.label)
            continue
        place = f"uploads/{group.group_id}"
        about = {name: getattr(group, name) for name in _GROUP} | {"lanes": []}
        for lane in of_group.get(group.group_id, []):
            files = {
                f"{lane.lane_id}/{name}": digest
                for name, digest in (
                    ("native.log", lane.native_digest),
                    ("trajectory.json", lane.atif_digest),
                )
                if digest
            }
            found.files.update({f"{place}/{name}": at for name, at in files.items()})
            told = {name: getattr(lane, name) for name in (*_LANE, *_LANE_TIMES)}
            about["lanes"].append(told | {"files": list(files)})
        found.about[f"{place}/group.json"] = json.dumps(
            about, ensure_ascii=False, indent=2, default=str
        ).encode()
    return found


class _Arriving(io.RawIOBase):
    """Bytes that arrive on the event loop, read from the thread that makes the zip."""

    def __init__(self, pieces: AsyncIterator[bytes]) -> None:
        """Nothing is read yet."""
        super().__init__()
        self._pieces = pieces
        self._left = b""
        self.last = b""

    def readable(self) -> bool:
        """Always: it only gives."""
        return True

    async def _next(self) -> bytes:
        """The next piece, empty at the end; what broke it off is raised."""
        return await anext(self._pieces, b"")

    def readinto(self, into: Any) -> int:
        """Give what is left of the last piece, or wait for one."""
        if not self._left:
            self._left = from_thread.run(self._next)
            self.last = (self.last + self._left)[-len(_END) :]
        count = min(len(into), len(self._left))
        into[:count], self._left = self._left[:count], self._left[count:]
        return count


def _refinement(pieces: AsyncIterator[bytes]) -> Iterator[Member]:
    """Each file of the service's tar, to be read before the next one is asked for."""
    arriving = _Arriving(pieces)
    with tarfile.open(fileobj=arriving, mode="r|", bufsize=_CHUNK) as tar:
        for entry in tar:
            yield f"refinement/{entry.name}", partial(_entry, tar, entry)
    # What follows the last file is read too, since a break can still come in it.
    while arriving.read(_CHUNK):
        pass
    if arriving.last != _END:
        raise Incomplete("the service's tar stops before its end")


def _entry(tar: tarfile.TarFile, entry: tarfile.TarInfo) -> IO[bytes]:
    """One file of the tar, where the reading stands now."""
    opened = tar.extractfile(entry)
    # The service's tar has files alone. Anything else is not the one it describes.
    if opened is None:
        raise Incomplete(f"the service's tar has no file at {entry.name!r}")
    return opened


def _stored(storage: ObjectStorage, digest: str) -> IO[bytes]:
    """A saved upload's file, which fails at its end if it isn't what was stored."""
    size = from_thread.run(storage.stat, digest)
    return storage.open_reader(digest, expected_size=size)


@dataclass(frozen=True, slots=True)
class EndedSession:
    """One session of an ended run, read before closing the database session."""

    session_id: UUID
    cli: str
    cli_session_id: str
    last_batch: int


async def read_ended_sessions(
    session: AsyncSession, workflow_id: UUID
) -> dict[str, list[EndedSession]]:
    """Ended runs' sessions for *workflow_id*, keyed by `<lane>/<folder>`."""
    rows = await session.execute(
        sa.select(
            TraceRun.lane,
            TraceRun.folder,
            TraceSession.session_id,
            TraceSession.cli,
            TraceSession.cli_session_id,
            TraceSession.last_batch,
        )
        .join(TraceRun, TraceRun.run_id == TraceSession.run_id)
        .where(
            TraceRun.workflow_id == workflow_id,
            TraceRun.ended_at.is_not(None),
        )
    )
    by_run: dict[str, list[EndedSession]] = {}
    for lane, folder, session_id, cli, cli_session_id, last_batch in rows:
        by_run.setdefault(f"{lane}/{folder}", []).append(
            EndedSession(session_id, cli, cli_session_id, int(last_batch))
        )
    return by_run


def _covered_for_run(
    raw: bytes,
    run_dir: str,
    sessions: Sequence[EndedSession],
    trace_set: set[str],
) -> dict[UUID, int]:
    """Map covered `session_id` to batch count from an ended run's `run.json`."""
    try:
        parsed = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return {}
    if not isinstance(parsed, dict):
        return {}
    without_atif: set[tuple[str, str]] = set()
    raw_without = parsed.get("without_atif")
    if isinstance(raw_without, list):
        for item in raw_without:
            if (
                isinstance(item, dict)
                and isinstance(item.get("cli"), str)
                and isinstance(item.get("session"), str)
            ):
                without_atif.add((item["cli"], item["session"]))
    saved: dict[tuple[str, str], tuple[str, int]] = {}
    raw_seats = parsed.get("seats")
    if isinstance(raw_seats, list):
        for seat in raw_seats:
            if not isinstance(seat, dict):
                continue
            cli, entries = seat.get("cli"), seat.get("sessions")
            if not isinstance(cli, str) or not isinstance(entries, list):
                continue
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                sid, atif, batches = (
                    entry.get("id"),
                    entry.get("atif"),
                    entry.get("batches"),
                )
                if (
                    isinstance(sid, str)
                    and isinstance(atif, str)
                    and atif
                    and type(batches) is int
                ):
                    saved[(cli, sid)] = (atif, batches)
    covered: dict[UUID, int] = {}
    for one in sessions:
        key = (one.cli, one.cli_session_id)
        if key in without_atif or key not in saved:
            continue
        atif, batches = saved[key]
        if (
            batches == one.last_batch
            and atif.startswith("atif/")
            and inside_folder(atif)
            and f"{run_dir}/{atif}" in trace_set
        ):
            covered[one.session_id] = batches
    return covered


def _live_batch(name: str, run_dir: str) -> tuple[UUID, int] | None:
    """Parse `(session_id, batch)` from `<run_dir>/live/<id>/batches/<n>.jsonl`."""
    prefix = f"{run_dir}/live/"
    if not name.startswith(prefix):
        return None
    parts = name.removeprefix(prefix).split("/")
    if len(parts) != 3 or parts[1] != "batches" or not parts[2].endswith(".jsonl"):
        return None
    stem = parts[2].removesuffix(".jsonl")
    if not (stem and stem.isascii() and stem.isdigit()):
        return None
    try:
        return UUID(parts[0]), int(stem)
    except ValueError:
        return None


async def skip_covered_live(
    store: NamedObjectStore,
    prefix: str,
    traces: Sequence[str],
    ended_sessions: dict[str, list[EndedSession]],
) -> list[str]:
    """Drop `live/` batch files already covered by an ended run's saved `atif/`."""
    if not ended_sessions:
        return list(traces)
    trace_set = set(traces)
    live_runs = {
        "/".join(parts[:2])
        for name in traces
        if len(parts := name.split("/")) >= 4 and parts[2] == "live"
    }
    covered: dict[str, dict[UUID, int]] = {}
    for run_dir, sessions in ended_sessions.items():
        if run_dir not in live_runs or f"{run_dir}/run.json" not in trace_set:
            continue
        try:
            raw = await store.read(prefix + f"{run_dir}/run.json")
        except NamedObjectMissing:
            continue
        found = _covered_for_run(raw, run_dir, sessions, trace_set)
        if found:
            covered[run_dir] = found
    if not covered:
        return list(traces)
    kept: list[str] = []
    for name in traces:
        parts = name.split("/")
        if len(parts) >= 4 and parts[2] == "live":
            run_dir = "/".join(parts[:2])
            if (by_session := covered.get(run_dir)) is not None:
                parsed = _live_batch(name, run_dir)
                if parsed is not None:
                    limit = by_session.get(parsed[0])
                    if limit is not None and 1 <= parsed[1] <= limit:
                        continue
        kept.append(name)
    return kept


def _run_forms(traces: Sequence[str]) -> list[tuple[str, str]]:
    """Summarize each run folder in *traces* as `(run_dir, packed_form)`."""
    flags: dict[str, list[bool]] = {}
    for name in traces:
        parts = name.split("/")
        if len(parts) < 3:
            continue
        kind = parts[2]
        if kind not in ("atif", "live", "run.json"):
            continue
        state = flags.setdefault("/".join(parts[:2]), [False, False])
        if kind == "atif":
            state[0] = True
        elif kind == "live":
            state[1] = True
    forms: list[tuple[str, str]] = []
    for run_dir in sorted(flags):
        has_atif, has_live = flags[run_dir]
        if has_atif and has_live:
            label = "saved atif/ and live/ raw batches"
        elif has_atif:
            label = "saved atif/"
        elif has_live:
            label = "live/ raw batches"
        else:
            label = "run.json"
        forms.append((run_dir, label))
    return forms


@dataclass(frozen=True)
class WorkflowArchive:
    """Everything one workflow's zip is made of."""

    workflow_id: UUID
    name: str
    #: Where the runs' files are, and each one's name below that.
    prefix: str
    traces: Sequence[str]
    uploads: Uploads
    #: Whether this copy of the app has a refinement service at all.
    refined: bool
    refinement: OpenArchive | None

    def __post_init__(self) -> None:
        """Keep report reservations out of the file count and the download."""
        files = [n for n in self.traces if not n.startswith(REPORT_PREFIX)]
        object.__setattr__(self, "traces", files)

    @property
    def root(self) -> str:
        """The one folder that the zip unpacks to."""
        return f"workflow-{self.workflow_id}"

    def readme(self, now: datetime) -> str:
        """What is in the zip and what is not, for the person who unpacks it."""
        uploads, converting = self.uploads, self.uploads.converting
        lines = [
            f"# {self.name}",
            "",
            f"Workflow {self.workflow_id}, downloaded {now:%Y-%m-%d %H:%M} UTC.",
            "",
            f"- `traces/`: the runs its agents sent (files: {len(self.traces)}). Each "
            "run has a folder, `<lane>/<run>/`. For an ended run, each session listed "
            "in `run.json` with a saved `atif/` file whose `batches` count equals its "
            "current batch count is packed as `atif/` only (its `live/` raw step "
            "batches are omitted). Open runs, unsaved runs, `without_atif` sessions, "
            "and sessions with newer batches keep their `live/` raw step batches.",
            f"- `uploads/`: the traces uploaded to it (uploads: {len(uploads.about)}). "
            "`group.json` describes an upload. Each of its agents has a folder with "
            "the masked log, `native.log`, and `trajectory.json` where the log could "
            "be converted.",
        ]
        run_forms = _run_forms(self.traces)
        if run_forms:
            lines += ["", "Packed form per run:", ""]
            lines += [f"- {run_dir}: {form}" for run_dir, form in run_forms]
        if self.refinement:
            lines.append(
                "- `refinement/`: its refinement. `records.json` has the records its "
                "pages show, and the other files are what those pages open."
            )
        elif self.refined:
            lines += ["", "Nothing of it has been refined, so there is no refinement."]
        if converting:
            lines += ["", "Not included, because they are still being converted:", ""]
            lines += [f"- {label}" for label in converting]
        secret = "Its keys and its database connection" if self.refined else "Its keys"
        lines += ["", f"{secret} are not included."]
        return "\n".join(lines) + "\n"

    def members(
        self, store: WorkflowSaveStore, storage: ObjectStorage
    ) -> Iterator[Member]:
        """Every file, the service's first since its call is open already."""
        readme = self.readme(datetime.now(UTC)).encode()
        yield "README.md", partial(io.BytesIO, readme)
        if self.refinement:
            yield from _refinement(self.refinement.pieces)
        for path, about in self.uploads.about.items():
            yield path, partial(io.BytesIO, about)
        for path, digest in self.uploads.files.items():
            yield path, partial(_stored, storage, digest)
        for name in self.traces:
            yield f"traces/{name}", partial(store.open_read, self.prefix + name)


class WorkflowArchiveResponse(StreamingResponse):
    """The zip as it is made. However it ends, the call to the service is closed."""

    def __init__(
        self, archive: WorkflowArchive, store: WorkflowSaveStore, storage: ObjectStorage
    ) -> None:
        """Nothing is opened until the response is sent."""
        self._refinement = archive.refinement
        super().__init__(
            iterate_in_threadpool(
                zipped(archive.members(store, storage), archive.root, whole=True)
            ),
            media_type="application/zip",
            headers={
                "Content-Disposition": f'attachment; filename="{archive.root}.zip"',
                "Cache-Control": "private, no-store",
            },
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Send it, and hang up on the service also when the reader leaves."""
        try:
            await super().__call__(scope, receive, send)
        finally:
            if self._refinement:
                with CancelScope(shield=True):
                    await self._refinement.aclose()

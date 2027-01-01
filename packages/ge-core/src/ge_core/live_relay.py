"""A VM's `.ge-live/` relayed through its lane's object store (414): the VM pushes
step batches, meta, and a log tail; the API reads them there (445), no worker."""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote
from uuid import UUID

from ge_core.gcp_batch.manifest import BatchPhase
from ge_core.gcp_batch.objects import NamedObjectMissing, NamedObjectStore
from ge_core.live_trajectory import (
    MAX_LIVE_STREAM_BYTES,
    LiveStepBatch,
    LiveStreamMeta,
    LiveTailCursor,
    read_meta,
    read_step_records,
    safe_trial_directory,
)

logger = logging.getLogger(__name__)

LOG_TAIL_BYTES = 256 * 1024
LOG_TAIL_NAME = "harbor.log.tail"
_TRIAL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,254}")
#: A boundary object (450) is `NNNNNNNN.restart.jsonl`: a reader from before 450
#: matches plain names only, so it skips the boundary instead of stalling on it.
_BATCH_NAME = re.compile(r"batches/(\d{8})(\.restart)?\.jsonl$")
#: The last number that fits the eight digits; a reader skips a longer name.
MAX_BATCH_NUMBER = 99_999_999
_BOUNDARY_SUFFIX = ".restart.jsonl"
#: 450: one object per trial naming the newest boundary's sequence, so a reader
#: finds a boundary past a full page with one read, whatever the listing caps.
RESTART_POINTER_NAME = "restart.json"
# A batch is a slice of the live stream file, so it can be as large as that file.
# A batch past a smaller limit stalls the stream there, cutting the message; a read
# loads at most one batch past MAX_READ_BYTES, and no viewer memory was measured.
_MAX_BATCH_OBJECT_BYTES = MAX_LIVE_STREAM_BYTES
_MAX_META_OBJECT_BYTES = 64 * 1024
_MAX_INDEX_OBJECT_BYTES = 64 * 1024
#: One read's aggregate work, whatever the index or a VM's key set says (418 r4):
#: a VM minting keys without end never fills the reader's memory.
MAX_BATCHES_PER_READ = 64
#: Pacing: a read stops after the batch that crosses it, so no batch is skipped.
MAX_READ_BYTES = 32 * 1024 * 1024
MAX_DISCOVERY_NAMES = 4096
TRIAL_INDEX_NAME = "trials.json"
#: The job's own live files, and the page subject a write to each names: the index
#: moves what the job's read lists, the tail its log alone.
_JOB_SUBJECTS = {TRIAL_INDEX_NAME: "job", LOG_TAIL_NAME: "job_log"}
#: Create-only per-channel discovery markers (`-trials/<channel>`): `-` (ASCII 45)
#: never matches `_TRIAL_NAME` and sorts before every `[A-Za-z0-9]` channel's batches.
TRIAL_MARKERS_PREFIX = "-trials/"
#: 450: a fresh push finding the store already past sequence 0 writes this
#: before its own batches -- no local steps.jsonl record ever holds it.
_BOUNDARY_BATCH = (
    LiveStepBatch(
        cursor=LiveTailCursor(
            source="",
            device=0,
            inode=0,
            offset=0,
            checkpoint_sha256=f"sha256:{'0' * 64}",
            event_count=0,
        ),
        steps=[],
        last_step_id=0,
        restart=True,
    )
    .model_dump_json()
    .encode()
)


def boundary_object_name(sequence: int) -> str:
    return f"batches/{sequence:08d}{_BOUNDARY_SUFFIX}"


def _relay_record(record: bytes) -> bytes:
    """Omit the local cursor generation for strict readers from older releases."""
    if b'"generation":' not in record:
        return record
    try:
        data = json.loads(record)
    except (ValueError, RecursionError):
        return record
    cursor = data.get("cursor") if isinstance(data, dict) else None
    if not isinstance(cursor, dict) or "generation" not in cursor:
        return record
    del cursor["generation"]
    return (json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n").encode(
        errors="backslashreplace"
    )


def live_prefix(job_id: UUID | str, phase: str) -> str:
    """The batch bucket's named-object prefix holding a phase's live stream."""
    return f"jobs/{UUID(str(job_id))}/{phase}/live/"


def plugin_live_prefix(analysis_id: UUID | str) -> str:
    """The CAS bucket's named-object prefix holding a plugin run's live stream."""
    return f"plugin-runs/{UUID(str(analysis_id))}/live/"


def workflow_prefix(owner_id: str, workflow_id: UUID | str) -> str:
    """The named-object prefix holding all of a workflow's run folders; the owner id,
    which may hold any character, is percent-encoded into one path part."""
    owner = quote(owner_id, safe="").replace(".", "%2E")
    return f"users/{owner}/workflows/{UUID(str(workflow_id))}/"


def workflow_run_prefix(
    owner_id: str, workflow_id: UUID | str, lane: str, folder: str
) -> str:
    """One run's folder, placed as rex-agent-teams saves a run; its `live/` is the
    prefix a `LiveRelayReader` takes, where each session is a "trial"."""
    return f"{workflow_prefix(owner_id, workflow_id)}{lane}/{folder}/"


def workflow_batch_name(
    owner_id: str,
    workflow_id: UUID | str,
    lane: str,
    folder: str,
    session_id: UUID | str,
    batch: int,
) -> str:
    """The object one numbered batch of a workflow session is stored as."""
    run = workflow_run_prefix(owner_id, workflow_id, lane, folder)
    return f"{run}live/{UUID(str(session_id))}/batches/{batch:08d}.jsonl"


def _resolve_prefix(
    *, job_id: UUID | str | None, phase: str | None, prefix: str | None
) -> str:
    """Resolve an explicit *prefix* or derive `live_prefix(job_id, phase)`."""
    if prefix is not None:
        return prefix if prefix.endswith("/") else f"{prefix}/"
    if job_id is None or phase is None:
        raise ValueError("job_id and phase are required without prefix")
    return live_prefix(job_id, phase)


def relay_subject(job_id: UUID | str, trial: str) -> str:
    """The subject a write to one trial's live objects announces to open streams."""
    return f"live_relay:{UUID(str(job_id))}:{trial}"


def _agent_live_name(object_name: str) -> tuple[UUID, str] | None:
    """The job a name under `live_prefix(job, "agent")` belongs to and the rest of the
    name, else None."""
    head, _, rest = object_name.partition("/")
    job, _, rest = rest.partition("/")
    phase, _, rest = rest.partition("/")
    live, _, rest = rest.partition("/")
    if head != "jobs" or phase != BatchPhase.AGENT.value or live != "live":
        return None
    try:
        job_id = UUID(job)
    except ValueError:
        return None
    return (job_id, rest) if str(job_id) == job else None


def job_notice(object_name: str) -> str | None:
    """The page subject a write to one of a job's own live files names (its trial index
    or its log tail), else None."""
    named = _agent_live_name(object_name)
    kind = _JOB_SUBJECTS.get(named[1]) if named else None
    return f"{kind}:{named[0]}" if named and kind else None


def relay_notice(object_name: str) -> tuple[UUID, str] | None:
    """The job and trial a bucket object name belongs to when it is a live-relay
    object (a batch, a boundary batch, `meta.json` or `restart.json`), else None."""
    named = _agent_live_name(object_name)
    if named is None:
        return None
    job_id, rest = named
    # Review note: `partition` splits at the first "/" only, so a batch's `name` is
    # `batches/NNNNNNNN.jsonl`, which `_BATCH_NAME` matches in full. The test
    # `test_every_name_the_writer_produces_maps_to_one_subject` runs the real
    # writer's names through here, and every batch is accepted.
    trial, _, name = rest.partition("/")
    if not _TRIAL_NAME.fullmatch(trial):
        return None
    if name not in ("meta.json", RESTART_POINTER_NAME) and not _BATCH_NAME.fullmatch(
        name
    ):
        return None
    return job_id, trial


@dataclass(slots=True)
class _TrialPushState:
    offset: int = 0
    sequence: int = 0
    meta_digest: str | None = None
    resumed: bool = False  # the sequence continues from what the store holds


class LiveRelayPush:
    """VM side: mirror every change under `output_dir/<trial>/.ge-live/`."""

    def __init__(
        self,
        store: NamedObjectStore,
        *,
        job_id: UUID | str | None = None,
        phase: str | None = None,
        prefix: str | None = None,
        create_only: bool = False,
    ):
        """Push deltas under *prefix* (or `live_prefix`); *create_only* writes
        append-only batches and one-shot `meta.json`, skipping overwrites."""
        self._store = store
        self._prefix = _resolve_prefix(job_id=job_id, phase=phase, prefix=prefix)
        self._create_only = create_only
        self._trials: dict[str, _TrialPushState] = {}
        self._log_digest: str | None = None
        self._indexed: tuple[str, ...] = ()
        self._marked: set[str] = set()

    async def sync(
        self,
        output_dir: Path,
        *,
        harbor_log: Path | None = None,
        scrub: Callable[[str], str] | None = None,
    ) -> int:
        """Push what changed since the last call; return how many objects went up."""
        written = 0
        live: list[str] = []
        for name in _trial_names(output_dir):
            try:
                trial = safe_trial_directory(output_dir, name)
            except ValueError:
                continue
            if not (trial / ".ge-live").is_dir():
                continue
            live.append(name)
            written += await self._sync_trial(name, trial)
        if self._create_only:
            for name in live:
                if name in self._marked:
                    continue
                marker = f"{self._prefix}{TRIAL_MARKERS_PREFIX}{name}"
                if not await self._store.exists(marker):
                    await self._store.write(marker, b"")
                    written += 1
                self._marked.add(name)
        elif tuple(live) != self._indexed and live:
            # The pull discovers trials from this index, not from listing the
            # whole prefix on every poll.
            await self._store.write(
                f"{self._prefix}{TRIAL_INDEX_NAME}", json.dumps(live).encode()
            )
            self._indexed = tuple(live)
            written += 1
        if harbor_log is not None and not self._create_only:
            written += await self._sync_log(harbor_log, scrub)
        return written

    async def _sync_trial(self, name: str, trial: Path) -> int:
        state = self._trials.setdefault(name, _TrialPushState())
        written = 0
        if not state.resumed:
            # A retried VM pushes over what the first one left: continue, never
            # overwrite (a spot preemption retries the same task, gcp_batch/client).
            state.sequence = await self._highest_sequence(name)
            if state.sequence > 0:
                # 450: no local offset for a trial the store already holds
                # batches for -- mark the boundary before this execution's own.
                state.sequence += 1
                # The pointer first: a VM dying between the two writes must not
                # leave a boundary no reader past its first page can find.
                if not self._create_only:
                    await self._store.write(
                        f"{self._prefix}{name}/{RESTART_POINTER_NAME}",
                        json.dumps({"sequence": state.sequence}).encode(),
                    )
                await self._store.write(
                    f"{self._prefix}{name}/{boundary_object_name(state.sequence)}",
                    _BOUNDARY_BATCH,
                )
                written += 1
            state.resumed = True
        records, offset = read_step_records(trial, after_offset=state.offset)
        for record in records:  # the sequence never restarts, even on a rewrite
            state.sequence += 1
            await self._store.write(
                f"{self._prefix}{name}/batches/{state.sequence:08d}.jsonl",
                _relay_record(record),
            )
            written += 1
        state.offset = offset
        meta = read_meta(trial)
        if meta is not None:
            payload = meta.model_dump_json(
                exclude={"authoritative_trajectory"}
            ).encode()
            digest = hashlib.sha256(payload).hexdigest()
            if digest != state.meta_digest and not (
                self._create_only and state.meta_digest is not None
            ):
                meta_name = f"{self._prefix}{name}/meta.json"
                if not self._create_only or not await self._store.exists(meta_name):
                    await self._store.write(meta_name, payload)
                    written += 1
                state.meta_digest = digest
        return written

    async def _highest_sequence(self, name: str) -> int:
        highest = 0
        prefix = f"{self._prefix}{name}/batches/"
        async for object_name in self._store.names(prefix):
            match = _BATCH_NAME.fullmatch(object_name[len(f"{self._prefix}{name}/") :])
            if match is not None:
                highest = max(highest, int(match.group(1)))
        return highest

    async def _sync_log(
        self, harbor_log: Path, scrub: Callable[[str], str] | None
    ) -> int:
        try:
            size = harbor_log.stat().st_size
            with harbor_log.open("rb") as stream:
                start = max(0, size - LOG_TAIL_BYTES)
                stream.seek(start)
                tail = stream.read(LOG_TAIL_BYTES)
        except FileNotFoundError:
            return 0
        # Only whole lines leave the VM: a line cut by the window or still being
        # written could carry half a credential the scrubber cannot recognise.
        tail = complete_lines(tail, drop_first=start > 0)
        if scrub is not None:
            tail = scrub(tail.decode("utf-8", errors="replace")).encode("utf-8")
        digest = hashlib.sha256(tail).hexdigest()
        if digest == self._log_digest:
            return 0
        await self._store.write(f"{self._prefix}harbor.log.tail", tail)
        self._log_digest = digest
        return 1


class LiveRelayReader:
    """445: read a job's live stream straight from the store. The VM scrubs before it
    pushes, so these objects are servable as they are; nothing is mirrored to disk."""

    def __init__(
        self,
        store: NamedObjectStore,
        *,
        job_id: UUID | str | None = None,
        phase: str | None = None,
        prefix: str | None = None,
    ):
        """Read a live stream under *prefix* (or `live_prefix(job_id, phase)`)."""
        self._store = store
        self._prefix = _resolve_prefix(job_id=job_id, phase=phase, prefix=prefix)
        #: The batch object the last read stopped at, unreadable; None when it ran on.
        self.stalled_at: str | None = None
        #: 448: the last `steps` read crossed a retried VM's first batch.
        self.restarted = False
        #: The last listing hit MAX_BATCHES_PER_READ, so more objects may lie beyond.
        self.page_full = False

    async def trials(self) -> list[str]:
        """Trial names from the push's index; a full listing only before an
        index exists (a VM image from before the index wrote none)."""
        try:
            raw = await self._store.read_prefix(
                f"{self._prefix}{TRIAL_INDEX_NAME}", _MAX_INDEX_OBJECT_BYTES + 1
            )
            if len(raw) <= _MAX_INDEX_OBJECT_BYTES:
                listed = json.loads(raw)
                if isinstance(listed, list):
                    return sorted(
                        {
                            n
                            for n in listed
                            if isinstance(n, str) and _TRIAL_NAME.fullmatch(n)
                        }
                    )
        except (NamedObjectMissing, ValueError):
            pass
        markers_prefix = f"{self._prefix}{TRIAL_MARKERS_PREFIX}"
        found: set[str] = set()
        async for name in self._store.names(self._prefix, limit=MAX_DISCOVERY_NAMES):
            if name.startswith(markers_prefix):
                trial = name[len(markers_prefix) :]
                if "/" not in trial and _TRIAL_NAME.fullmatch(trial):
                    found.add(trial)
                continue
            trial, separator, _ = name[len(self._prefix) :].partition("/")
            if separator and _TRIAL_NAME.fullmatch(trial):
                found.add(trial)
        return sorted(found)

    async def log_tail(self) -> bytes | None:
        """The bounded tail, never a whole oversized object (a VM's key, its bytes)."""
        name = f"{self._prefix}{LOG_TAIL_NAME}"
        try:
            tail = await self._store.read_prefix(name, LOG_TAIL_BYTES + 1)
        except NamedObjectMissing:
            return None
        if len(tail) > LOG_TAIL_BYTES:
            logger.warning(
                "live relay log tail %s exceeds %d bytes", name, LOG_TAIL_BYTES
            )
            return None
        return tail

    async def meta(self, trial: str) -> LiveStreamMeta | None:
        if not _TRIAL_NAME.fullmatch(trial):
            return None
        try:
            raw = await self._store.read_prefix(
                f"{self._prefix}{trial}/meta.json", _MAX_META_OBJECT_BYTES + 1
            )
            if len(raw) > _MAX_META_OBJECT_BYTES:
                return None
            meta = LiveStreamMeta.model_validate_json(raw)
        except (NamedObjectMissing, ValueError):
            return None
        return meta if meta.trial_name == trial else None

    async def batches(
        self, trial: str, *, after_sequence: int, limit: int = MAX_BATCHES_PER_READ
    ) -> list[tuple[int, LiveStepBatch]]:
        """Batches past *after_sequence*, in order; stops at the first unreadable
        one, so a later batch is never delivered before an earlier one."""
        if not _TRIAL_NAME.fullmatch(trial):
            return []
        batch_prefix = f"{self._prefix}{trial}/batches/"
        ordered: list[tuple[int, str]] = []
        listed = 0
        async for name in self._store.names(
            batch_prefix, after=f"{batch_prefix}{after_sequence:08d}.jsonl", limit=limit
        ):
            listed += 1
            match = _BATCH_NAME.fullmatch(name[len(f"{self._prefix}{trial}/") :])
            if match is not None and int(match.group(1)) > after_sequence:
                ordered.append((int(match.group(1)), name))
        read: list[tuple[int, LiveStepBatch]] = []
        budget = MAX_READ_BYTES
        self.stalled_at = None
        self.page_full = listed >= limit  # the raw listing, stray names included
        for sequence, name in sorted(ordered):
            try:
                raw = await self._store.read_prefix(name, _MAX_BATCH_OBJECT_BYTES + 1)
                if len(raw) > _MAX_BATCH_OBJECT_BYTES:
                    raise ValueError(
                        f"batch object exceeds {_MAX_BATCH_OBJECT_BYTES} bytes"
                    )
                batch = LiveStepBatch.model_validate_json(raw)
            except (NamedObjectMissing, ValueError) as exc:
                logger.warning("live relay batch %s unreadable: %s", name, exc)
                self.stalled_at = name.rsplit("/", 1)[-1]
                break
            budget -= len(raw)
            read.append((sequence, batch))
            if budget <= 0:
                break
        return read

    async def _latest_boundary(self, trial: str, after_sequence: int) -> int:
        """The newest boundary past *after_sequence* from the trial's pointer
        object; 0 when there is none or it cannot be read."""
        try:
            raw = await self._store.read_prefix(
                f"{self._prefix}{trial}/{RESTART_POINTER_NAME}", 256
            )
            sequence = json.loads(raw)["sequence"]
        except (NamedObjectMissing, ValueError, KeyError, TypeError):
            return 0
        return sequence if type(sequence) is int and sequence > after_sequence else 0

    async def steps(
        self, trial: str, *, after_sequence: int, after_step: int
    ) -> tuple[list[dict[str, Any]], int]:
        """(steps with an id past *after_step*, the sequence now reached). A retry's
        first batch, or a 450 boundary object, sets `restarted` and starts over."""
        steps: list[dict[str, Any]] = []
        reached = after_sequence
        self.restarted = False
        seen_steps = after_sequence > 0
        read = await self.batches(trial, after_sequence=after_sequence)
        if self.page_full and read:
            # A boundary past a full page is found by name, so the dead
            # execution's earlier pages are never served first.
            boundary = await self._latest_boundary(trial, read[-1][0])
            if boundary:
                read = await self.batches(trial, after_sequence=boundary - 1)
                seen_steps = True  # the skipped pages held the dead steps
                if not read:  # the boundary object itself was lost
                    self.restarted, after_step, reached = (
                        after_sequence > 0,
                        0,
                        boundary,
                    )
        for sequence, batch in read:
            reached = sequence
            if batch.restart or (batch.steps and batch.steps[0].get("step_id") == 1):
                steps = []
                if seen_steps:
                    # 448/450: the viewer's cursor belongs to the execution that died.
                    self.restarted, after_step = True, 0
            seen_steps = seen_steps or bool(batch.steps)
            steps.extend(
                step
                for step in batch.steps
                if isinstance(step.get("step_id"), int) and step["step_id"] > after_step
            )
        return steps, reached


def _trial_names(output_dir: Path) -> list[str]:
    try:
        entries = sorted(
            entry.name
            for entry in output_dir.iterdir()
            if entry.is_dir() and not entry.is_symlink()
        )
    except FileNotFoundError:
        return []
    return [name for name in entries if _TRIAL_NAME.fullmatch(name)]


def complete_lines(data: bytes, *, drop_first: bool = False) -> bytes:
    """Whole lines only: drop an unterminated last line and, when the window
    started mid-file, the cut first line."""
    if drop_first:
        first = data.find(b"\n")
        data = data[first + 1 :] if first >= 0 else b""
    last = data.rfind(b"\n")
    return data[: last + 1] if last >= 0 else b""

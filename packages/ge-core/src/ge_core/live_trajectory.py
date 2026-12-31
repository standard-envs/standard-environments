"""Small, file-backed contract between the worker and live SSE read side."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import stat
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from enum import StrEnum
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field

from ge_cli_core.live_models import (
    LiveStepBatch,
    LiveStreamState,
    LiveTailCursor,
    LiveTier,
)
from ge_cli_core.native_projection_registry import valid_usage_state

LIVE_DIR = ".ge-live"
_TRIAL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,254}")
_MAX_META_BYTES = 64 * 1024
# No more can fit in the usage state: each hashed session ID alone is 64 bytes.
MAX_SAVED_SESSIONS = _MAX_META_BYTES // 64
_USAGE_STATE = "usage-state.json"
_MAX_CURSOR_BYTES = 8 * 1024
#: Existing Harbor trial configuration budget.
MAX_CONFIG_BYTES = 128 * 1024
# Every publish re-reads the stream file: 99 ms and 2.2 GiB peak RSS at 64 MiB
# (2026-10-14, 20 KB steps). No step is cut; the view pauses when the file is full.
_MAX_TRAJECTORY_BYTES = 64 * 1024 * 1024
MAX_LIVE_STREAM_BYTES = _MAX_TRAJECTORY_BYTES
#: Read first for a stream's last batch; the whole file follows when none is in it.
_STREAM_END_BYTES = 1024 * 1024
_MAX_LIVE_OUTPUT_ENTRIES = 4096
_MAX_LIVE_STREAMS = 256


class LiveStreamFull(ValueError):
    """The live stream file is at its budget; the live view pauses."""


_TERMINAL_STATES = frozenset(
    {LiveStreamState.COMPLETE, LiveStreamState.FAILED, LiveStreamState.CANCELLED}
)
TERMINAL_STATES = _TERMINAL_STATES  # a sealed stream never restarts or regresses


class LiveStreamMeta(BaseModel):
    # A reader one release behind the writer must still stream (414).
    model_config = ConfigDict(extra="ignore")

    stream_ref: str
    trial_name: str
    agent_name: str
    model_name: str | None = None
    state: LiveStreamState
    last_step_id: int = 0
    estimated_cost_usd: float | None = None
    total_tokens: int | None = None
    trial_id: UUID | None = None
    detail: str | None = None
    #: How structured the live steps are for this harness (414); None on
    #: metadata written before the field existed.
    live_tier: LiveTier | None = None
    # Reconciliation returns this to the caller, but it is never duplicated in
    # meta.json: trajectory.json stays the one authoritative durable document.
    authoritative_trajectory: dict[str, Any] | None = None


def make_stream_ref(job_id: UUID | str, trial_name: str) -> str:
    """The live stream reference `<job_id>:<trial_name>`."""
    validate_trial_name(trial_name)
    return f"{UUID(str(job_id))}:{trial_name}"


def parse_stream_ref(value: str) -> tuple[UUID, str]:
    """The job id and trial name a stream reference names."""
    job, separator, trial_name = value.partition(":")
    if not separator:
        raise ValueError("not a live trial reference")
    validate_trial_name(trial_name)
    return UUID(job), trial_name


def live_directory(trial_dir: Path) -> Path:
    return trial_dir / LIVE_DIR


@contextmanager
def live_publication_lock(trial_dir: Path) -> Iterator[None]:
    """Serialize preview batches and terminal sealing across processes."""
    directory_fd = _open_live_directory(trial_dir, create=True)
    try:
        lock_fd = _open_control_file(
            directory_fd, "publication.lock", os.O_CREAT | os.O_RDWR
        )
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(lock_fd)
    finally:
        os.close(directory_fd)


def write_meta(trial_dir: Path, meta: LiveStreamMeta) -> LiveStreamMeta:
    """Publish metadata without allowing terminal state to regress to live."""
    _validate_meta_identity(trial_dir, meta)
    payload = meta.model_dump_json(exclude={"authoritative_trajectory"}).encode()
    if len(payload) > _MAX_META_BYTES:
        raise ValueError("live stream metadata exceeds size limit")
    directory_fd = _open_live_directory(trial_dir, create=True)
    try:
        lock_fd = _open_control_file(directory_fd, "meta.lock", os.O_CREAT | os.O_RDWR)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            current = read_meta(trial_dir)
            if (
                current is not None
                and current.state in _TERMINAL_STATES
                and meta.state not in _TERMINAL_STATES
            ):
                return current
            _atomic_write_control(trial_dir, "meta.json", payload)
            return meta
        finally:
            os.close(lock_fd)
    finally:
        os.close(directory_fd)


def write_tail_cursor(trial_dir: Path, cursor: LiveTailCursor) -> None:
    payload = cursor.model_dump_json().encode()
    if len(payload) > _MAX_CURSOR_BYTES:
        raise ValueError("live tail cursor exceeds size limit")
    _atomic_write_control(trial_dir, "native-cursor.json", payload)


def read_tail_cursor(trial_dir: Path) -> LiveTailCursor | None:
    try:
        payload = _read_control(trial_dir, "native-cursor.json", _MAX_CURSOR_BYTES)
        return LiveTailCursor.model_validate_json(payload)
    except (FileNotFoundError, OSError, ValueError, TypeError):
        return None


class LiveStepState(BaseModel):
    """Local recoverable index of multi-step live cursors through `steps_offset`."""

    model_config = ConfigDict(extra="ignore")

    stream_ref: str
    steps_device: int = 0
    steps_inode: int = 0
    steps_offset: int = Field(default=0, ge=0)
    steps_checkpoint_sha256: str = ""
    cursors_by_source: dict[str, LiveTailCursor] = Field(default_factory=dict)
    cursors_by_inode: dict[str, LiveTailCursor] = Field(default_factory=dict)
    step_has_output: list[str] = Field(default_factory=list)
    inodes_with_output: list[str] = Field(default_factory=list)
    announced_verifiers: list[str] = Field(default_factory=list)
    step_agent_kind: dict[str, str] = Field(default_factory=dict)
    completed_prefix: int = Field(default=0, ge=0)
    last_archived_source: str | None = None
    held_verifiers: dict[str, int] = Field(default_factory=dict)


_STEP_STATE_NAME = "step-state.json"
CHECKPOINT_BYTES = 64


def write_step_state(trial_dir: Path, state: LiveStepState) -> None:
    """Persist the local multi-step cursor index atomically under `.ge-live/`."""
    payload = state.model_dump_json().encode()
    if len(payload) <= _MAX_TRAJECTORY_BYTES:
        _atomic_write_control(trial_dir, _STEP_STATE_NAME, payload)


def read_step_state(trial_dir: Path, *, stream_ref: str) -> LiveStepState | None:
    """Read the local multi-step cursor index for *stream_ref*, else None."""
    try:
        payload = _read_control(trial_dir, _STEP_STATE_NAME, _MAX_TRAJECTORY_BYTES)
        state = LiveStepState.model_validate_json(payload)
        if parse_stream_ref(state.stream_ref) != parse_stream_ref(stream_ref):
            return None
        return state
    except (FileNotFoundError, OSError, ValueError, TypeError, RecursionError):
        return None


def remove_step_state(trial_dir: Path) -> None:
    """Remove the local multi-step cursor index if present."""
    try:
        dir_fd = _open_live_directory(trial_dir, create=False)
    except (FileNotFoundError, NotADirectoryError):
        return
    try:
        with suppress(FileNotFoundError):
            os.unlink(_STEP_STATE_NAME, dir_fd=dir_fd)
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def read_steps_checkpoint(
    trial_dir: Path, *, offset: int
) -> tuple[int, int, int, str] | None:
    """Return `(dev, ino, size, suffix_sha256)` of `steps.jsonl` at *offset*."""
    try:
        with _control_reader(trial_dir, "steps.jsonl", _MAX_TRAJECTORY_BYTES, True) as (
            fd,
            before,
        ):
            point = min(max(0, offset), before.st_size)
            length = min(point, CHECKPOINT_BYTES)
            suffix = os.pread(fd, length, point - length) if length else b""
            if len(suffix) != length:
                return None
            digest = f"sha256:{hashlib.sha256(suffix).hexdigest()}"
            return before.st_dev, before.st_ino, before.st_size, digest
    except (OSError, ValueError):
        return None


def remove_tail_cursor(trial_dir: Path) -> None:
    """Remove the legacy cursor."""
    _remove_control(trial_dir, "native-cursor.json")


def remove_usage_state(trial_dir: Path) -> None:
    """Remove the local usage checkpoint once terminal metadata is durable."""
    _remove_control(trial_dir, _USAGE_STATE)


def _remove_control(trial_dir: Path, name: str) -> None:
    """Unlink a private control file and sync its directory."""
    try:
        directory_fd = _open_live_directory(trial_dir, create=False)
    except (FileNotFoundError, NotADirectoryError):
        return
    try:
        with suppress(FileNotFoundError):
            os.unlink(name, dir_fd=directory_fd)
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


def write_authoritative(
    trial_dir: Path, trajectory: dict[str, Any], *, stream_ref: str
) -> None:
    _, stream_trial = parse_stream_ref(stream_ref)
    if stream_trial != trial_dir.name:
        raise ValueError("authoritative trajectory identity does not match trial")
    payload = json.dumps(
        {"stream_ref": stream_ref, "trajectory": trajectory},
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    ).encode()
    if len(payload) > _MAX_TRAJECTORY_BYTES:
        raise ValueError("authoritative trajectory exceeds size limit")
    _atomic_write_control(trial_dir, "trajectory.json", payload)


class TrajectoryAvailability(StrEnum):
    """Whether `trajectory.json` was never written, or was written and
    rejected — 419: the stream must tell those two apart."""

    PRESENT = "present"
    ABSENT = "absent"
    REFUSED = "refused"


def authoritative_trajectory_state(
    trial_dir: Path, *, stream_ref: str
) -> tuple[TrajectoryAvailability, dict[str, Any] | None]:
    """Like `read_authoritative`, plus whether a `None` result means the file
    was never written (ABSENT) or written and rejected (REFUSED)."""
    try:
        _, stream_trial = parse_stream_ref(stream_ref)
    except (TypeError, ValueError):
        return TrajectoryAvailability.REFUSED, None
    if stream_trial != trial_dir.name:
        return TrajectoryAvailability.REFUSED, None
    try:
        raw = _read_control(trial_dir, "trajectory.json", _MAX_TRAJECTORY_BYTES)
    except FileNotFoundError:
        return TrajectoryAvailability.ABSENT, None
    except (OSError, ValueError):
        return TrajectoryAvailability.REFUSED, None
    trajectory = parse_authoritative(raw, stream_ref=stream_ref)
    if trajectory is None:
        return TrajectoryAvailability.REFUSED, None
    return TrajectoryAvailability.PRESENT, trajectory


def parse_authoritative(raw: bytes, *, stream_ref: str) -> dict[str, Any] | None:
    """The trajectory a `.ge-live/trajectory.json` wrapper holds for *stream_ref*,
    or None when it is malformed or bound to another stream."""
    try:
        value = json.loads(raw)
    except ValueError:  # JSONDecodeError and UnicodeDecodeError alike
        return None
    if (
        not isinstance(value, dict)
        or set(value) != {"stream_ref", "trajectory"}
        or value.get("stream_ref") != stream_ref
        or not isinstance(value.get("trajectory"), dict)
    ):
        return None
    return value["trajectory"]


def read_authoritative(trial_dir: Path, *, stream_ref: str) -> dict[str, Any] | None:
    _, trajectory = authoritative_trajectory_state(trial_dir, stream_ref=stream_ref)
    return trajectory


#: The most of each `.ge-live` control file a reader takes.
LIVE_CONTROL_CAPS = {
    "meta.json": _MAX_META_BYTES,
    "steps.jsonl": _MAX_TRAJECTORY_BYTES,
    "trajectory.json": _MAX_TRAJECTORY_BYTES,
}


def read_meta(trial_dir: Path) -> LiveStreamMeta | None:
    try:
        payload = _read_control(trial_dir, "meta.json", _MAX_META_BYTES)
        meta = LiveStreamMeta.model_validate_json(payload)
        _validate_meta_identity(trial_dir, meta)
        return meta
    except (FileNotFoundError, OSError, ValueError, TypeError):
        return None


def append_step(trial_dir: Path, step: dict[str, Any]) -> None:
    data = (json.dumps(step, ensure_ascii=False, separators=(",", ":")) + "\n").encode()
    _append_record(trial_dir, data)


def _usage_key(batch: LiveStepBatch) -> dict[str, Any]:
    """Identify the stream and exact published generation including its source fence."""
    return batch.model_dump(
        mode="json", include={"stream_ref", "cursor", "last_step_id"}
    )


def read_usage_state(trial_dir: Path, batch: LiveStepBatch) -> dict[str, Any] | None:
    """Find the matching checkpoint or leave recovery to the durable batch."""
    key = _usage_key(batch)
    try:
        data = json.loads(_read_control(trial_dir, _USAGE_STATE, _MAX_META_BYTES))
        if not isinstance(data, dict) or not isinstance(data["entries"], list):
            return None
        for entry in data["entries"]:
            if not isinstance(entry, dict) or not isinstance(entry["key"], dict):
                return None
            if entry["key"] == key:
                state = entry["state"]
                if isinstance(state, dict) and valid_usage_state(state):
                    return state
                return None
    except (
        FileNotFoundError,
        OSError,
        ValueError,
        TypeError,
        KeyError,
        RecursionError,
    ):
        return None
    return None


def write_usage_state(
    trial_dir: Path,
    previous: LiveStepBatch | None,
    batch: LiveStepBatch,
    state: dict[str, Any],
) -> None:
    """Keep the last durable generation alongside the proposed one."""
    entries = []
    if previous is not None:
        prior = read_usage_state(trial_dir, previous)
        if prior is not None:
            entries.append({"key": _usage_key(previous), "state": prior})
    entries.append({"key": _usage_key(batch), "state": state})
    while True:
        payload = json.dumps(
            {"entries": entries}, separators=(",", ":"), allow_nan=False
        ).encode()
        if len(payload) <= _MAX_META_BYTES:
            break
        if not _drop_older_session_models(entries):
            raise ValueError("live usage state exceeds size limit")
    _atomic_write_control(trial_dir, _USAGE_STATE, payload)


def _drop_older_session_models(entries: list[dict[str, Any]]) -> bool:
    """Drop the older half of each saved session map, or report none can shrink."""
    dropped = False
    for entry in entries:
        models = list(entry["state"].get("session_models", {}).items())
        if len(models) > 1:  # an empty map would price any session on any model
            kept = dict(models[len(models) // 2 :])
            entry["state"] = entry["state"] | {"session_models": kept}
            dropped = True
    return dropped


def append_step_batch(trial_dir: Path, batch: LiveStepBatch) -> None:
    """Durably append steps and the offset that produced them as one record."""
    if batch.stream_ref is not None:
        _, stream_trial = parse_stream_ref(batch.stream_ref)
        if stream_trial != trial_dir.name:
            raise ValueError("live batch identity does not match trial directory")
    data = (batch.model_dump_json() + "\n").encode()
    _append_record(trial_dir, data, batch=batch)


def read_steps(trial_dir: Path, *, after: int = 0) -> list[dict[str, Any]]:
    """The live steps of a trial directory past *after*."""
    return steps_of(_read_live_records(trial_dir), after=after)


def steps_of(records: list[dict[str, Any]], *, after: int = 0) -> list[dict[str, Any]]:
    """The steps with an id past *after* in parsed `steps.jsonl` records."""
    steps: list[dict[str, Any]] = []
    for record in records:
        candidates = (
            record.get("steps")
            if isinstance(record, dict) and "cursor" in record
            else None
        )
        if candidates is None:
            candidates = [record]
        if not isinstance(candidates, list):
            continue
        for step in candidates:
            step_id = step.get("step_id") if isinstance(step, dict) else None
            if isinstance(step_id, int) and step_id > after:
                steps.append(step)
    return steps


def read_step_records(trial_dir: Path, *, after_offset: int) -> tuple[list[bytes], int]:
    """Complete `steps.jsonl` lines past `after_offset`, and the new offset (414).

    A file shorter than the offset was rewritten: reading restarts at zero.
    """
    try:
        with _control_reader(trial_dir, "steps.jsonl", _MAX_TRAJECTORY_BYTES, True) as (
            fd,
            before,
        ):
            start = after_offset if 0 <= after_offset <= before.st_size else 0
            chunk = _read_range(fd, start, before.st_size)
    except (OSError, ValueError):
        return [], after_offset
    lines = chunk.split(b"\n")
    tail = lines.pop()
    return [line + b"\n" for line in lines if line], start + len(chunk) - len(tail)


def read_latest_step_batch(trial_dir: Path) -> LiveStepBatch | None:
    """Return the last complete valid batch; an incomplete crash tail is ignored."""
    # Each live update asks several times, so the end is read first (STA-1581). A record
    # cut by that read does not parse, and nothing is ever appended after a bad one.
    for last in (_STREAM_END_BYTES, None):
        payload = _stream_payload(trial_dir, last=last)
        end = payload.rfind(b"\n")
        while end >= 0:
            start = payload.rfind(b"\n", 0, end) + 1
            with suppress(ValueError):
                record = json.loads(payload[start:end])
                if isinstance(record, dict) and "cursor" in record:
                    return LiveStepBatch.model_validate(record)
            end = start - 1
    return None


def safe_trial_directory(output_dir: Path, trial_name: str) -> Path:
    """*trial_name*'s directory under *output_dir*, refused if it escapes."""
    validate_trial_name(trial_name)
    root = output_dir.resolve()
    candidate = root / trial_name
    if candidate.is_symlink() or candidate.resolve().parent != root:
        raise ValueError("unsafe trial directory")
    return candidate


def list_live_streams(output_dir: Path, job_id: UUID | str) -> list[LiveStreamMeta]:
    if (
        not hasattr(os, "O_DIRECTORY")
        or not hasattr(os, "O_NOFOLLOW")
        or os.scandir not in os.supports_fd
    ):
        return []
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    flags |= getattr(os, "O_CLOEXEC", 0)
    try:
        output_fd = os.open(output_dir, flags)
    except OSError:
        return []
    try:
        before = os.fstat(output_fd)
        if not _safe_owned_directory(before):
            return []
        names: list[str] = []
        entry_count = 0
        with os.scandir(output_fd) as entries:
            for entry in entries:
                entry_count += 1
                if entry_count > _MAX_LIVE_OUTPUT_ENTRIES:
                    return []
                if (
                    entry.is_symlink()
                    or not entry.is_dir(follow_symlinks=False)
                    or not _TRIAL_NAME.fullmatch(entry.name)
                ):
                    continue
                names.append(entry.name)
                if len(names) > _MAX_LIVE_STREAMS:
                    return []
    except OSError:
        return []
    finally:
        os.close(output_fd)

    expected_job_id = UUID(str(job_id))
    result: list[LiveStreamMeta] = []
    for name in sorted(names):
        child = output_dir / name
        meta = read_meta(child)
        if meta is None:
            continue
        try:
            stream_job_id, stream_trial = parse_stream_ref(meta.stream_ref)
        except ValueError:
            continue
        if stream_job_id == expected_job_id and stream_trial == child.name:
            result.append(meta)
    try:
        after = os.stat(output_dir, follow_symlinks=False)
    except OSError:
        return []
    if _directory_identity(after) != _directory_identity(before):
        return []
    return result


def _safe_owned_directory(value: os.stat_result) -> bool:
    return (
        stat.S_ISDIR(value.st_mode)
        and value.st_uid == os.geteuid()
        and not stat.S_IMODE(value.st_mode) & 0o022
    )


def _directory_identity(value: os.stat_result) -> tuple[int, ...]:
    return (
        value.st_dev,
        value.st_ino,
        value.st_uid,
        value.st_mode,
        value.st_mtime_ns,
        value.st_ctime_ns,
    )


def validate_trial_name(value: str) -> None:
    """Refuse a trial name that is not one safe path segment."""
    if not _TRIAL_NAME.fullmatch(value):
        raise ValueError("invalid trial name")


def _validate_meta_identity(trial_dir: Path, meta: LiveStreamMeta) -> None:
    """Refuse meta whose trial or stream names another directory."""
    validate_trial_name(meta.trial_name)
    _, stream_trial = parse_stream_ref(meta.stream_ref)
    if meta.trial_name != trial_dir.name or stream_trial != meta.trial_name:
        raise ValueError("live stream identity does not match trial directory")


def _atomic_write_control(trial_dir: Path, name: str, payload: bytes) -> None:
    temporary = f".{name}.{uuid4().hex}.tmp"
    directory_fd = _open_live_directory(trial_dir, create=True)
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    flags |= os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    try:
        descriptor = os.open(temporary, flags, 0o600, dir_fd=directory_fd)
        try:
            _write_all(descriptor, payload)
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        _verify_live_directory_identity(trial_dir, directory_fd)
        os.replace(
            temporary,
            name,
            src_dir_fd=directory_fd,
            dst_dir_fd=directory_fd,
        )
        _verify_live_directory_identity(trial_dir, directory_fd)
        os.fsync(directory_fd)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(temporary, dir_fd=directory_fd)
        os.close(directory_fd)


def _write_all(descriptor: int, payload: bytes) -> None:
    view = memoryview(payload)
    while view:
        written = os.write(descriptor, view)
        if written == 0:
            raise OSError("short write while publishing live trajectory")
        view = view[written:]


def _append_record(
    trial_dir: Path, data: bytes, *, batch: LiveStepBatch | None = None
) -> None:
    """Append *data* to the trial's steps.jsonl and sync it; LiveStreamFull past the
    stream budget."""
    directory_fd = _open_live_directory(trial_dir, create=True)
    try:
        descriptor = _open_control_file(
            directory_fd, "steps.jsonl", os.O_CREAT | os.O_RDWR
        )
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            size = os.fstat(descriptor).st_size
            if size > _MAX_TRAJECTORY_BYTES:
                raise LiveStreamFull("live trajectory exceeds size limit")
            if size and os.pread(descriptor, 1, size - 1) != b"\n":
                size = _last_record_boundary(descriptor, size)
                os.ftruncate(descriptor, size)
            if batch is not None and not _batch_append_is_current(
                descriptor, size, batch
            ):
                return
            if size + len(data) > _MAX_TRAJECTORY_BYTES:
                raise LiveStreamFull("live trajectory exceeds size limit")
            os.lseek(descriptor, 0, os.SEEK_END)
            try:
                _write_all(descriptor, data)
                os.fsync(descriptor)
                os.fsync(directory_fd)
            except BaseException:
                with suppress(OSError):
                    os.ftruncate(descriptor, size)
                    os.fsync(descriptor)
                raise
        finally:
            os.close(descriptor)
    finally:
        os.close(directory_fd)


def _batch_append_is_current(descriptor: int, size: int, batch: LiveStepBatch) -> bool:
    """CAS a batch against the durable step cursor while holding the file lock."""
    payload = os.pread(descriptor, size, 0) if size else b""
    if len(payload) != size:
        raise ValueError("live trajectory changed while checking its cursor")
    latest_step_id = 0
    latest_batch: LiveStepBatch | None = None
    for raw_line in payload.splitlines():
        try:
            record = json.loads(raw_line)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise ValueError("live trajectory contains an invalid record") from exc
        candidates = (
            record.get("steps")
            if isinstance(record, dict) and "cursor" in record
            else None
        )
        if candidates is None:
            candidates = [record]
        if not isinstance(candidates, list):
            raise ValueError("live trajectory contains an invalid record")
        for step in candidates:
            step_id = step.get("step_id") if isinstance(step, dict) else None
            if type(step_id) is not int or step_id <= latest_step_id:
                raise ValueError("live trajectory step identity is not monotonic")
            latest_step_id = step_id
        if isinstance(record, dict) and "cursor" in record:
            # A legacy/plain step may carry a field named ``cursor``;
            # read_latest_step_batch deliberately ignores that shape too.
            with suppress(ValueError):
                latest_batch = LiveStepBatch.model_validate(record)

    incoming_ids = [step.get("step_id") for step in batch.steps]
    if any(type(step_id) is not int for step_id in incoming_ids):
        raise ValueError("live trajectory batch has an invalid step identity")
    expected = list(range(latest_step_id + 1, latest_step_id + len(incoming_ids) + 1))
    if incoming_ids != expected:
        raise ValueError("live trajectory batch cursor is stale")
    expected_last = incoming_ids[-1] if incoming_ids else latest_step_id
    if batch.last_step_id != expected_last:
        raise ValueError("live trajectory batch cursor does not match its steps")
    if (
        latest_batch is not None
        and latest_batch.stream_ref is not None
        and batch.stream_ref is not None
        and latest_batch.stream_ref != batch.stream_ref
    ):
        raise ValueError("live trajectory batch job identity changed")
    if latest_batch is not None:
        previous_cursor = latest_batch.cursor
        incoming_cursor = batch.cursor
        same_source = (
            previous_cursor.source,
            previous_cursor.device,
            previous_cursor.inode,
        ) == (
            incoming_cursor.source,
            incoming_cursor.device,
            incoming_cursor.inode,
        )
        if same_source and (
            incoming_cursor.generation < previous_cursor.generation
            or (
                incoming_cursor.generation == previous_cursor.generation
                and (
                    incoming_cursor.offset < previous_cursor.offset
                    or incoming_cursor.event_count < previous_cursor.event_count
                    or (
                        incoming_cursor.offset == previous_cursor.offset
                        and incoming_cursor.checkpoint_sha256
                        != previous_cursor.checkpoint_sha256
                    )
                )
            )
        ):
            raise ValueError("live trajectory native cursor is stale")
    return not (
        not incoming_ids
        and latest_batch is not None
        and latest_batch.cursor == batch.cursor
        and latest_batch.evidence_digests == batch.evidence_digests
    )


def _last_record_boundary(descriptor: int, size: int) -> int:
    remaining = size
    while remaining:
        length = min(remaining, 64 * 1024)
        start = remaining - length
        chunk = os.pread(descriptor, length, start)
        boundary = chunk.rfind(b"\n")
        if boundary >= 0:
            return start + boundary + 1
        remaining = start
    return 0


def _open_live_directory(trial_dir: Path, *, create: bool) -> int:
    if (
        not hasattr(os, "O_NOFOLLOW")
        or not hasattr(os, "O_DIRECTORY")
        or os.open not in os.supports_dir_fd
    ):
        raise ValueError("secure live trajectory storage is unavailable")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    trial_fd = os.open(trial_dir, flags)
    try:
        trial_stat = os.fstat(trial_fd)
        if not stat.S_ISDIR(trial_stat.st_mode) or trial_stat.st_uid != os.geteuid():
            raise ValueError("unsafe trial directory")
        if create:
            try:
                os.mkdir(LIVE_DIR, 0o700, dir_fd=trial_fd)
                os.fsync(trial_fd)
            except FileExistsError:
                pass
        live_fd = os.open(LIVE_DIR, flags, dir_fd=trial_fd)
        try:
            live_stat = os.fstat(live_fd)
            if (
                not stat.S_ISDIR(live_stat.st_mode)
                or live_stat.st_uid != os.geteuid()
                or not 2 <= live_stat.st_nlink <= 16
            ):
                raise ValueError("unsafe live trajectory directory")
            if stat.S_IMODE(live_stat.st_mode) != 0o700:
                os.fchmod(live_fd, 0o700)
                if stat.S_IMODE(os.fstat(live_fd).st_mode) != 0o700:
                    raise ValueError("unsafe live trajectory directory permissions")
            verified_trial = os.fstat(trial_fd)
            if (trial_stat.st_dev, trial_stat.st_ino) != (
                verified_trial.st_dev,
                verified_trial.st_ino,
            ):
                raise ValueError("trial directory identity changed")
        except BaseException:
            os.close(live_fd)
            raise
        return live_fd
    finally:
        os.close(trial_fd)


def _open_control_file(directory_fd: int, name: str, flags: int) -> int:
    """Open and validate a private control file beneath the live directory."""
    descriptor = None
    for attempt in range(3):
        try:
            descriptor = os.open(
                name,
                flags | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0),
                0o600,
                dir_fd=directory_fd,
            )
            break
        except FileNotFoundError:
            if not flags & os.O_CREAT or attempt == 2:
                raise
            # macOS can report a transient ENOENT when two descriptors race to
            # create the same dirfd-relative control file. Revalidate that the
            # directory itself still exists before retrying the idempotent open.
            os.fstat(directory_fd)
    assert descriptor is not None
    try:
        _validate_control_file(os.fstat(descriptor))
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


def _validate_control_file(file_stat: os.stat_result) -> None:
    """Check the live control file's type, owner, link count and permissions."""
    if (
        not stat.S_ISREG(file_stat.st_mode)
        or file_stat.st_uid != os.geteuid()
        or file_stat.st_nlink != 1
        or stat.S_IMODE(file_stat.st_mode) != 0o600
    ):
        raise ValueError("unsafe live trajectory control file")


def _verify_live_directory_identity(trial_dir: Path, expected_fd: int) -> None:
    current_fd = _open_live_directory(trial_dir, create=False)
    try:
        expected = os.fstat(expected_fd)
        current = os.fstat(current_fd)
        if (expected.st_dev, expected.st_ino) != (current.st_dev, current.st_ino):
            raise ValueError("live trajectory directory identity changed")
    finally:
        os.close(current_fd)


def _control_snapshot(value: os.stat_result) -> tuple[int, ...]:
    """Identify a control file and its permissions across one read."""
    return (
        value.st_dev,
        value.st_ino,
        value.st_uid,
        value.st_mode,
        value.st_nlink,
        value.st_size,
        value.st_mtime_ns,
        value.st_ctime_ns,
    )


@contextmanager
def _control_reader(
    trial_dir: Path, name: str, maximum: int, shared_lock: bool
) -> Iterator[tuple[int, os.stat_result]]:
    """Keep the size check, read and validation under the same optional lock."""
    directory_fd = _open_live_directory(trial_dir, create=False)
    try:
        flags = os.O_RDWR if shared_lock else os.O_RDONLY
        descriptor = _open_control_file(directory_fd, name, flags)
        try:
            if shared_lock:
                fcntl.flock(descriptor, fcntl.LOCK_SH)
            before = os.fstat(descriptor)
            _validate_control_file(before)
            if before.st_size > maximum:
                raise ValueError("live trajectory control file exceeds size limit")
            yield descriptor, before
            if _control_snapshot(os.fstat(descriptor)) != _control_snapshot(before):
                raise ValueError("live trajectory control file changed while read")
            if shared_lock:
                os.fsync(descriptor)
                os.fsync(directory_fd)
        finally:
            os.close(descriptor)
    finally:
        os.close(directory_fd)


def _read_range(descriptor: int, start: int, end: int) -> bytes:
    """Read exactly the requested bytes from a newly opened control file."""
    if start:
        os.lseek(descriptor, start, os.SEEK_SET)
    size = end - start
    payload = bytearray()
    while len(payload) < size:
        chunk = os.read(descriptor, min(1024 * 1024, size - len(payload)))
        if not chunk:
            raise ValueError("live trajectory control file changed while read")
        payload.extend(chunk)
    return bytes(payload)


def _read_control(
    trial_dir: Path,
    name: str,
    maximum: int,
    *,
    shared_lock: bool = False,
    last: int | None = None,
) -> bytes:
    """Read a control file or its last bytes."""
    with _control_reader(trial_dir, name, maximum, shared_lock) as (fd, before):
        start = max(0, before.st_size - last) if last is not None else 0
        return _read_range(fd, start, before.st_size)


def _stream_payload(trial_dir: Path, *, last: int | None = None) -> bytes:
    """A trial's `steps.jsonl`, or its *last* bytes; empty when it cannot be read."""
    try:
        return _read_control(
            trial_dir,
            "steps.jsonl",
            _MAX_TRAJECTORY_BYTES,
            shared_lock=True,
            last=last,
        )
    except (FileNotFoundError, OSError, ValueError):
        return b""


def _read_live_records(trial_dir: Path) -> list[dict[str, Any]]:
    """The records of a trial's `steps.jsonl`, read under its cap."""
    return parse_step_records(_stream_payload(trial_dir))


def parse_step_records(payload: bytes) -> list[dict[str, Any]]:
    """`steps.jsonl`'s complete records, stopping at the first torn or bad line."""
    records: list[dict[str, Any]] = []
    for raw_line in payload.splitlines(keepends=True):
        if not raw_line.endswith(b"\n"):
            break
        try:
            record = json.loads(raw_line)
        except (json.JSONDecodeError, UnicodeDecodeError):
            break
        if not isinstance(record, dict):
            break
        records.append(record)
    return records

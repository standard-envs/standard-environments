"""Bounded descriptor-relative tailing of Codex native rollout logs."""

from __future__ import annotations

import hashlib
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path

from ge_core.codex_projection import (
    CostEstimator,
    IncrementalCodexProjector,
    Projection,
    ProjectionState,
    TailLimitError,
)
from ge_core.live_trajectory import (
    LiveTailCursor,
    read_latest_step_batch,
    read_tail_cursor,
)

MAX_SOURCE_BYTES = 64 * 1024 * 1024
MAX_READ_BYTES_PER_POLL = 1024 * 1024
MAX_LINE_BYTES = 256 * 1024
MAX_SOURCE_EVENTS = 100_000
MAX_EVENTS_PER_POLL = 10_000
MAX_NATIVE_FILES = 256
MAX_NATIVE_DIRECTORIES = 1_024
MAX_NATIVE_ENTRIES = 4_096
MAX_NATIVE_DEPTH = 16
MAX_ACTIVE_TAILS = 256
_CHECKPOINT_BYTES = 64


@dataclass(slots=True)
class NativeTailResult:
    projection: Projection
    cursor: LiveTailCursor | None


@dataclass(slots=True)
class _TailState:
    source: Path
    identity: tuple[int, int]
    offset: int
    checkpoint: str
    partial: bytes
    event_count: int
    committed_offset: int
    committed_event_count: int
    committed_checkpoint: str
    projector: IncrementalCodexProjector


class CodexNativeTailer:
    """Tail native logs without trusting path re-resolution or partial groups."""

    def __init__(self, *, estimate_cost: CostEstimator | None = None) -> None:
        self._estimate_cost = estimate_cost
        self._tails: dict[Path, _TailState] = {}

    @property
    def active_tail_count(self) -> int:
        return len(self._tails)

    def evict(self, trial: Path) -> None:
        self._tails.pop(trial, None)

    def tail(self, trial: Path, *, last_step_id: int) -> NativeTailResult:
        if last_step_id < 0:
            raise ValueError("last_step_id cannot be negative")
        try:
            opened = _open_native_log(trial)
        except TailLimitError:
            self.evict(trial)
            raise
        if opened is None:
            self.evict(trial)
            return NativeTailResult(
                projection=Projection(
                    state=ProjectionState.SUPPORTED,
                    agent={"name": "codex"},
                ),
                cursor=None,
            )
        source, descriptor, file_stat = opened
        try:
            return self._tail_open_file(
                trial,
                source,
                descriptor,
                file_stat,
                last_step_id=last_step_id,
            )
        except TailLimitError:
            self.evict(trial)
            raise
        except OSError as exc:
            self.evict(trial)
            raise TailLimitError("native log could not be read safely") from exc
        except Exception as exc:
            self.evict(trial)
            raise TailLimitError("native log projection failed safely") from exc
        finally:
            os.close(descriptor)

    def _tail_open_file(
        self,
        trial: Path,
        source: Path,
        descriptor: int,
        file_stat: os.stat_result,
        *,
        last_step_id: int,
    ) -> NativeTailResult:
        if file_stat.st_size > MAX_SOURCE_BYTES:
            raise TailLimitError("native source size limit exceeded")
        identity = (file_stat.st_dev, file_stat.st_ino)
        state = self._tails.get(trial)
        if state is not None and state.projector.next_step_id != last_step_id + 1:
            self.evict(trial)
            state = None
        if state is None:
            if len(self._tails) >= MAX_ACTIVE_TAILS:
                raise TailLimitError("active native tail limit exceeded")
            state = _restore_tail_state(
                trial,
                source,
                descriptor,
                identity,
                last_step_id=last_step_id,
                estimate_cost=self._estimate_cost,
            )
            if state is None and last_step_id:
                raise TailLimitError("durable native cursor is unavailable")
            if state is not None:
                self._tails[trial] = state
        reset = (
            state is None
            or state.source != source
            or state.identity != identity
            or file_stat.st_size < state.offset
            or not _checkpoint_matches(descriptor, state)
        )
        if reset:
            state = _TailState(
                source=source,
                identity=identity,
                offset=0,
                checkpoint="",
                partial=b"",
                event_count=0,
                committed_offset=0,
                committed_event_count=0,
                committed_checkpoint=_read_checkpoint(descriptor, 0),
                projector=IncrementalCodexProjector(
                    next_step_id=last_step_id + 1,
                    estimate_cost=self._estimate_cost,
                ),
            )
            self._tails[trial] = state
        assert state is not None

        previous_offset = state.offset
        buffer_start = previous_offset - len(state.partial)
        unread = file_stat.st_size - previous_offset
        read_size = min(unread, MAX_READ_BYTES_PER_POLL)
        chunk = os.pread(descriptor, read_size, previous_offset) if read_size else b""
        state.offset += len(chunk)
        if chunk and not _read_suffix_matches(descriptor, chunk, state.offset):
            raise TailLimitError("native log changed while being read")
        state.checkpoint = _read_checkpoint(descriptor, state.offset)
        complete = state.partial + chunk
        lines = complete.split(b"\n")
        state.partial = lines.pop()
        if len(state.partial) > MAX_LINE_BYTES:
            raise TailLimitError("native line length limit exceeded")
        nonempty = [line for line in lines if line]
        if any(len(line) > MAX_LINE_BYTES for line in nonempty):
            raise TailLimitError("native line length limit exceeded")
        if len(nonempty) > MAX_EVENTS_PER_POLL:
            raise TailLimitError("native per-poll event limit exceeded")
        if state.event_count + len(nonempty) > MAX_SOURCE_EVENTS:
            raise TailLimitError("native source event limit exceeded")

        steps: list[dict] = []
        line_offset = buffer_start
        for line in lines:
            line_offset += len(line) + 1
            if line:
                state.event_count += 1
                try:
                    decoded = line.decode("utf-8")
                except UnicodeDecodeError as exc:
                    raise TailLimitError("native log is not valid UTF-8") from exc
                steps.extend(state.projector.feed_line(decoded, strict=True))
            if not state.projector.has_pending:
                state.committed_offset = line_offset
                state.committed_event_count = state.event_count
                state.committed_checkpoint = _read_checkpoint(descriptor, line_offset)
        _verify_native_file(
            descriptor,
            identity,
            offset=state.offset,
            checkpoint=state.checkpoint,
        )
        return NativeTailResult(
            projection=state.projector.snapshot(steps),
            cursor=_cursor_for(trial, state),
        )


def _cursor_for(trial: Path, state: _TailState) -> LiveTailCursor | None:
    try:
        source = str(state.source.relative_to(trial))
    except ValueError:
        return None
    return LiveTailCursor(
        source=source,
        device=state.identity[0],
        inode=state.identity[1],
        offset=state.committed_offset,
        checkpoint_sha256=state.committed_checkpoint,
        event_count=state.committed_event_count,
    )


def _open_native_log(trial: Path) -> tuple[Path, int, os.stat_result] | None:
    if (
        not hasattr(os, "O_DIRECTORY")
        or not hasattr(os, "O_NOFOLLOW")
        or not hasattr(os, "O_NONBLOCK")
        or os.open not in os.supports_dir_fd
        or os.scandir not in os.supports_fd
    ):
        raise TailLimitError("descriptor-relative native log traversal unavailable")
    cloexec = getattr(os, "O_CLOEXEC", 0)
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | cloexec
    file_flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | cloexec
    owned: set[int] = set()
    files: list[tuple[Path, int, os.stat_result]] = []
    directory_count = 0
    entry_count = 0
    try:
        trial_fd = os.open(trial, directory_flags)
        owned.add(trial_fd)
        try:
            agent_fd = _open_at("agent", directory_flags, dir_fd=trial_fd)
            owned.add(agent_fd)
            sessions_fd = _open_at("sessions", directory_flags, dir_fd=agent_fd)
            owned.add(sessions_fd)
        except FileNotFoundError:
            _close_all(owned)
            return None
        except OSError as exc:
            raise TailLimitError("native log is not in a safe directory") from exc
        pending: list[tuple[int, tuple[str, ...], int]] = [(sessions_fd, (), 0)]
        while pending:
            directory_fd, relative, depth = pending.pop()
            directory_count += 1
            if directory_count > MAX_NATIVE_DIRECTORIES:
                raise TailLimitError("native log directory count limit exceeded")
            try:
                with os.scandir(directory_fd) as entries:
                    for entry in entries:
                        entry_count += 1
                        if entry_count > MAX_NATIVE_ENTRIES:
                            raise TailLimitError("native log entry limit exceeded")
                        if entry.is_symlink():
                            detail = (
                                "native log is not a safe regular file"
                                if entry.name.endswith(".jsonl")
                                else "native log is not in a safe directory"
                            )
                            raise TailLimitError(detail)
                        if entry.is_dir(follow_symlinks=False):
                            if depth >= MAX_NATIVE_DEPTH:
                                raise TailLimitError("native log depth limit exceeded")
                            child_fd = _open_at(
                                entry.name, directory_flags, dir_fd=directory_fd
                            )
                            owned.add(child_fd)
                            pending.append(
                                (child_fd, (*relative, entry.name), depth + 1)
                            )
                        elif entry.name.endswith(".jsonl"):
                            descriptor = _open_at(
                                entry.name, file_flags, dir_fd=directory_fd
                            )
                            owned.add(descriptor)
                            file_stat = os.fstat(descriptor)
                            _validate_native_stat(file_stat)
                            source = trial.joinpath(
                                "agent", "sessions", *relative, entry.name
                            )
                            files.append((source, descriptor, file_stat))
                            if len(files) > MAX_NATIVE_FILES:
                                raise TailLimitError(
                                    "native log file count limit exceeded"
                                )
            finally:
                os.close(directory_fd)
                owned.discard(directory_fd)
    except TailLimitError:
        _close_all(owned)
        raise
    except OSError as exc:
        _close_all(owned)
        raise TailLimitError("native log directory cannot be read safely") from exc
    if not files:
        _close_all(owned)
        return None
    selected = max(files, key=lambda candidate: candidate[0])
    for _, descriptor, _ in files:
        if descriptor != selected[1]:
            os.close(descriptor)
            owned.discard(descriptor)
    owned.discard(selected[1])
    _close_all(owned)
    return selected


def _validate_native_stat(file_stat: os.stat_result) -> None:
    if (
        not stat.S_ISREG(file_stat.st_mode)
        or file_stat.st_uid != os.geteuid()
        or file_stat.st_nlink != 1
        or stat.S_IMODE(file_stat.st_mode) & 0o022
    ):
        raise TailLimitError("native log is not a safe regular file")


def _verify_native_file(
    descriptor: int,
    identity: tuple[int, int],
    *,
    offset: int,
    checkpoint: str,
) -> None:
    verified = os.fstat(descriptor)
    if (
        (verified.st_dev, verified.st_ino) != identity
        or verified.st_size < offset
        or verified.st_size > MAX_SOURCE_BYTES
        or _read_checkpoint(descriptor, offset) != checkpoint
    ):
        raise TailLimitError("native log identity changed while being read")
    _validate_native_stat(verified)


def _open_at(name: str, flags: int, *, dir_fd: int) -> int:
    return os.open(name, flags, dir_fd=dir_fd)


def _close_all(descriptors: set[int]) -> None:
    for descriptor in descriptors:
        os.close(descriptor)
    descriptors.clear()


def _checkpoint_matches(descriptor: int, state: _TailState) -> bool:
    return (
        not state.checkpoint
        or _read_checkpoint(descriptor, state.offset) == state.checkpoint
    )


def _read_suffix_matches(descriptor: int, chunk: bytes, offset: int) -> bool:
    length = min(len(chunk), _CHECKPOINT_BYTES)
    return os.pread(descriptor, length, offset - length) == chunk[-length:]


def _restore_tail_state(
    trial: Path,
    source: Path,
    descriptor: int,
    identity: tuple[int, int],
    *,
    last_step_id: int,
    estimate_cost: CostEstimator | None,
) -> _TailState | None:
    published = read_latest_step_batch(trial)
    cursor = published.cursor if published is not None else read_tail_cursor(trial)
    if cursor is None:
        return None
    cursor_source = Path(cursor.source)
    checkpoint = cursor.checkpoint_sha256
    if (
        cursor_source.is_absolute()
        or ".." in cursor_source.parts
        or cursor_source != source.relative_to(trial)
        or (cursor.device, cursor.inode) != identity
        or cursor.offset < 0
        or cursor.event_count < 0
        or cursor.event_count > MAX_SOURCE_EVENTS
        or not re.fullmatch(r"sha256:[0-9a-f]{64}", checkpoint)
    ):
        return None
    state = _TailState(
        source=source,
        identity=identity,
        offset=cursor.offset,
        checkpoint=checkpoint,
        partial=b"",
        event_count=cursor.event_count,
        committed_offset=cursor.offset,
        committed_event_count=cursor.event_count,
        committed_checkpoint=checkpoint,
        projector=IncrementalCodexProjector(
            next_step_id=last_step_id + 1,
            estimate_cost=estimate_cost,
        ),
    )
    return state if _checkpoint_matches(descriptor, state) else None


def _read_checkpoint(descriptor: int, offset: int) -> str:
    length = min(offset, _CHECKPOINT_BYTES)
    payload = os.pread(descriptor, length, offset - length) if length else b""
    return f"sha256:{hashlib.sha256(payload).hexdigest()}"

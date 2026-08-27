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

MAX_SOURCE_BYTES, MAX_READ_BYTES_PER_POLL = 64 * 1024 * 1024, 1024 * 1024
MAX_LINE_BYTES, MAX_SOURCE_EVENTS, MAX_EVENTS_PER_POLL = 256 * 1024, 100_000, 10_000
MAX_NATIVE_FILES, MAX_NATIVE_DIRECTORIES, MAX_NATIVE_ENTRIES = 256, 1_024, 4_096
MAX_NATIVE_DEPTH, MAX_ACTIVE_TAILS = 16, 256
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
    restored_cost: float | None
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
            projection = Projection(
                state=ProjectionState.SUPPORTED,
                agent=dict(name="codex", version="unknown", model_name=None, extra={}),
            )
            return NativeTailResult(projection, None)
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
        continued = (
            state is not None
            and state.source == source
            and state.identity == identity
            and file_stat.st_size >= state.offset
        )
        if continued and not _checkpoint_matches(descriptor, state):
            raise TailLimitError("native log committed history changed")
        if not continued:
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
                restored_cost=None,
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
        chunk = _bounded_event_chunk(state.partial, chunk)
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
        if state.event_count + len(nonempty) > MAX_SOURCE_EVENTS:
            raise TailLimitError("native source event limit exceeded")

        steps: list[dict] = []
        cost_inputs = _cost_inputs(state.projector)
        line_offset = buffer_start
        committed = False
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
                committed = True
        if committed:
            state.committed_checkpoint = _read_checkpoint(
                descriptor, state.committed_offset
            )
        _verify_native_file(
            descriptor,
            identity,
            offset=state.offset,
            checkpoint=state.checkpoint,
        )
        if _cost_inputs(state.projector) != cost_inputs:
            state.restored_cost = None
        projection = state.projector.snapshot(steps)
        if state.restored_cost is not None:
            projection.estimated_cost_usd = state.restored_cost
        return NativeTailResult(projection=projection, cursor=_cursor_for(trial, state))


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


def _cost_inputs(projector: IncrementalCodexProjector) -> tuple[str | None, dict]:
    return projector.model_name, dict(projector.total_usage or {})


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
    roots: list[int] = []
    selected: tuple[Path, int, os.stat_result] | None = None
    directory_count = 0
    entry_count = 0
    file_count = 0
    try:
        try:
            trial_fd = os.open(trial, directory_flags)
        except FileNotFoundError:
            return None
        roots.append(trial_fd)
        _prepare_native_directory(trial_fd)
        try:
            agent_fd = _open_at("agent", directory_flags, dir_fd=trial_fd)
            roots.append(agent_fd)
            _prepare_native_directory(agent_fd)
            sessions_fd = _open_at("sessions", directory_flags, dir_fd=agent_fd)
            roots.append(sessions_fd)
            _prepare_native_directory(sessions_fd)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise TailLimitError("native log is not in a safe directory") from exc

        def walk(directory_fd: int, relative: tuple[str, ...], depth: int) -> None:
            nonlocal directory_count, entry_count, file_count, selected
            directory_count += 1
            if directory_count > MAX_NATIVE_DIRECTORIES:
                raise TailLimitError("native log directory count limit exceeded")
            with os.scandir(directory_fd) as entries:
                for entry in entries:
                    entry_count += 1
                    if entry_count > MAX_NATIVE_ENTRIES:
                        raise TailLimitError("native log entry limit exceeded")
                    if entry.is_symlink():
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        if depth >= MAX_NATIVE_DEPTH:
                            raise TailLimitError("native log depth limit exceeded")
                        try:
                            child_fd = _open_at(
                                entry.name, directory_flags, dir_fd=directory_fd
                            )
                        except FileNotFoundError:
                            continue
                        try:
                            _prepare_native_directory(child_fd)
                            walk(child_fd, (*relative, entry.name), depth + 1)
                        finally:
                            os.close(child_fd)
                    elif entry.name.endswith(".jsonl"):
                        file_count += 1
                        if file_count > MAX_NATIVE_FILES:
                            raise TailLimitError("native log file count limit exceeded")
                        try:
                            descriptor = _open_at(
                                entry.name, file_flags, dir_fd=directory_fd
                            )
                        except FileNotFoundError:
                            continue
                        try:
                            source = trial.joinpath(
                                "agent", "sessions", *relative, entry.name
                            )
                            if selected is None or source > selected[0]:
                                file_stat = os.fstat(descriptor)
                                if selected is not None:
                                    os.close(selected[1])
                                selected = (source, descriptor, file_stat)
                                descriptor = -1
                        finally:
                            if descriptor >= 0:
                                os.close(descriptor)

        walk(sessions_fd, (), 0)
        if selected is not None:
            selected = (selected[0], selected[1], _prepare_native_file(selected[1]))
    except TailLimitError:
        if selected is not None:
            os.close(selected[1])
        raise
    except OSError as exc:
        if selected is not None:
            os.close(selected[1])
        raise TailLimitError("native log directory cannot be read safely") from exc
    finally:
        for descriptor in reversed(roots):
            os.close(descriptor)
    return selected


def _validate_native_stat(file_stat: os.stat_result) -> None:
    if (
        not stat.S_ISREG(file_stat.st_mode)
        or file_stat.st_uid != os.geteuid()
        or file_stat.st_nlink != 1
        or stat.S_IMODE(file_stat.st_mode) & 0o022
    ):
        raise TailLimitError("native log is not a safe regular file")


def _prepare_native_directory(descriptor: int) -> None:
    directory_stat = os.fstat(descriptor)
    # Harbor's mounted trial/agent trees are intentionally 0777. Directory
    # descriptors and O_NOFOLLOW pin traversal; native files remain bounded,
    # single-link, owner-checked, and revalidated after every read.
    if (
        not stat.S_ISDIR(directory_stat.st_mode)
        or directory_stat.st_uid != os.geteuid()
    ):
        raise TailLimitError("native log is not in a safe directory")


def _prepare_native_file(descriptor: int) -> os.stat_result:
    file_stat = os.fstat(descriptor)
    mode = stat.S_IMODE(file_stat.st_mode)
    if (
        stat.S_ISREG(file_stat.st_mode)
        and file_stat.st_uid == os.geteuid()
        and file_stat.st_nlink == 1
        and mode & 0o020
        and not mode & 0o002
    ):
        os.fchmod(descriptor, mode & ~0o020)
        file_stat = os.fstat(descriptor)
    _validate_native_stat(file_stat)
    return file_stat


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


def _checkpoint_matches(descriptor: int, state: _TailState | None) -> bool:
    return state is not None and (
        _read_checkpoint(descriptor, state.offset) == state.checkpoint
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
    if published is None and read_tail_cursor(trial) is not None:
        raise TailLimitError("generationless native cursor cannot be resumed")
    if published is None:
        return None
    cursor = published.cursor
    cursor_source = Path(cursor.source)
    current_source = source.relative_to(trial)
    checkpoint = cursor.checkpoint_sha256
    if (
        cursor_source.is_absolute()
        or ".." in cursor_source.parts
        or cursor.offset < 0
        or cursor.event_count < 0
        or cursor.event_count > MAX_SOURCE_EVENTS
        or not re.fullmatch(r"sha256:[0-9a-f]{64}", checkpoint)
    ):
        raise TailLimitError("durable native cursor is invalid")
    if published.last_step_id != last_step_id:
        raise TailLimitError("durable native cursor step generation changed")
    rotated = cursor_source != current_source or (
        (cursor.device, cursor.inode) != identity
        or os.fstat(descriptor).st_size < cursor.offset
    )
    if rotated:
        cursor = LiveTailCursor(
            source=cursor.source,
            device=identity[0],
            inode=identity[1],
            offset=0,
            checkpoint_sha256=_read_checkpoint(descriptor, 0),
            event_count=0,
        )
        checkpoint = cursor.checkpoint_sha256
    projector = IncrementalCodexProjector(
        next_step_id=last_step_id + 1,
        estimate_cost=estimate_cost,
    )
    projector.model_name = published.model_name
    projector.agent_version = published.agent_version or "unknown"
    projector.agent_extra = dict(published.agent_extra)
    if published.total_tokens is not None:
        projector.total_usage = {"total_tokens": published.total_tokens}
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
        restored_cost=published.estimated_cost_usd,
        projector=projector,
    )
    if not _checkpoint_matches(descriptor, state):
        raise TailLimitError("durable native cursor fence changed")
    return state


def _read_checkpoint(descriptor: int, offset: int) -> str:
    """Return a short concurrent-write fence; native content stays untrusted."""
    length = min(offset, _CHECKPOINT_BYTES)
    payload = os.pread(descriptor, length, offset - length) if length else b""
    return f"sha256:{hashlib.sha256(payload).hexdigest()}"


def _bounded_event_chunk(partial: bytes, chunk: bytes) -> bytes:
    """Stop at the event budget and leave the remaining bytes for the next poll."""
    combined = partial + chunk
    start = 0
    events = 0
    while True:
        newline = combined.find(b"\n", start)
        if newline < 0:
            return chunk
        if newline > start:
            events += 1
            if events == MAX_EVENTS_PER_POLL:
                consumed = newline + 1 - len(partial)
                return chunk[: max(0, consumed)]
        start = newline + 1

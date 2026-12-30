"""Bounded descriptor-relative tailing of Codex and raw-text agent logs."""

from __future__ import annotations

import codecs
import contextlib
import hashlib
import json
import os
import re
import stat
from collections.abc import Callable, Sized
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ge_cli_core.codex_projection import (
    LIVE_PAUSED,
    CostEstimator,
    IncrementalCodexProjector,
    Projection,
    ProjectionState,
    TailLimitError,
)
from ge_cli_core.file_scrub import before_registered_secret
from ge_cli_core.native_projection_registry import (
    SAME_FILE_PROJECTED_AGENTS,
    IncrementalProjector,
    agent_log_name,
    incremental_projector_for,
)
from ge_cli_core.scrubber import scrub as shape_scrub
from ge_cli_core.task_layout import is_step_name
from ge_cli_core.universal_projection import UniversalProjector
from ge_core.live.task_log import LOG_FILE_NAME
from ge_core.live_trajectory import (
    CHECKPOINT_BYTES,
    MAX_LIVE_STREAM_BYTES,
    LiveStepBatch,
    LiveTailCursor,
    read_latest_step_batch,
    read_tail_cursor,
    read_usage_state,
)

# A source past the live stream budget pauses the view (measured in live_trajectory).
MAX_SOURCE_BYTES = MAX_LIVE_STREAM_BYTES
# Pacing, never a cut: a poll takes this much of the source and a longer line or
# message is carried whole to the next poll.
MAX_READ_BYTES_PER_POLL, MAX_EVENTS_PER_POLL = 1024 * 1024, 10_000
MAX_NATIVE_FILES, MAX_NATIVE_DIRECTORIES, MAX_NATIVE_ENTRIES = 256, 1_024, 4_096
MAX_NATIVE_DEPTH, MAX_ACTIVE_TAILS = 16, 256
# One raw poll becomes one step; successive raw steps read inline as one stream.
MAX_RAW_BYTES_PER_POLL = 256 * 1024
# A truncated UTF-8 sequence is never longer than three trailing bytes.
_MAX_PARTIAL_BYTES = 3
_AGENT_TRANSCRIPT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")


@dataclass(slots=True)
class NativeTailResult:
    """Describe one bounded projection and any unread bytes in its current source."""

    projection: Projection
    cursor: LiveTailCursor | None
    source_exhausted: bool = False
    has_unread_input: bool = False
    holds_pending: bool = False  # read bytes with no step yet, a last record too
    usage_state: dict[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class TrialStepsState:
    """Declared Harbor step directories present and archived under `trial/steps/`."""

    existing: frozenset[str] = frozenset()
    archived_agent: frozenset[str] = frozenset()
    archived_verifier: frozenset[str] = frozenset()
    has_undeclared: bool = False


@dataclass(frozen=True, slots=True)
class SourceProbe:
    """Safe stat snapshot of one live source under a trial directory."""

    source: str
    identity: tuple[int, int]
    size: int


@dataclass(frozen=True, slots=True)
class TailResume:
    """Explicit multi-step target and durable resume context for one tail call."""

    step_name: str | None = None
    prior_cursor: LiveTailCursor | None = None
    prior_batch: LiveStepBatch | None = None
    already_announced: bool | None = None


@dataclass(slots=True)
class _TailState:
    """A structured tailer's place in one native log, and the committed point it
    restarts from."""

    source: Path
    identity: tuple[int, int]
    offset: int
    checkpoint: str
    partial: bytearray
    event_count: int
    committed_offset: int
    committed_event_count: int
    committed_checkpoint: str
    restored_cost: float | None
    projector: IncrementalCodexProjector


@dataclass(slots=True)
class _RawTailState:
    """A raw tailer's place in one log, and the committed point it restarts from."""

    source: Path
    identity: tuple[int, int]
    offset: int
    checkpoint: str
    partial: bytearray
    committed_offset: int
    committed_event_count: int
    committed_checkpoint: str
    next_step_id: int
    #: Set only when a structured projector is registered for this agent
    #: (181); ``None`` keeps today's one-step-per-poll raw floor.
    event_count: int = 0
    projector: IncrementalProjector | None = None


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

    def read_position(self, trial: Path) -> tuple[str, tuple[int, int], int] | None:
        """Current in-memory `(source, identity, offset)` read position for *trial*."""
        state = self._tails.get(trial)
        return (str(state.source), state.identity, state.offset) if state else None

    def tail(
        self,
        trial: Path,
        *,
        last_step_id: int,
        final: bool = False,
        resume: TailResume | None = None,
    ) -> NativeTailResult:
        """Tail Codex rollout JSONL under `agent/sessions` or a step archive."""
        if last_step_id < 0:
            raise ValueError("last_step_id cannot be negative")
        try:
            opened = _open_native_log(
                trial, step_name=resume.step_name if resume is not None else None
            )
        except TailLimitError:
            self.evict(trial)
            raise
        if opened is None:
            self.evict(trial)
            projection = Projection(
                state=ProjectionState.SUPPORTED,
                agent=dict(name="codex", version="unknown", model_name=None, extra={}),
            )
            return NativeTailResult(projection, None, source_exhausted=True)
        source, descriptor, file_stat = opened
        prev_drain = self._drainable_previous(
            trial, source, file_stat, last_step_id, resume
        )
        try:
            if prev_drain is not None:
                prev_source, prev_fd, prev_stat, prev_offset = prev_drain
                try:
                    drained = self._tail_open_file(
                        trial,
                        prev_source,
                        prev_fd,
                        prev_stat,
                        last_step_id=last_step_id,
                        final=False,
                        flush_pending=True,
                        resume=resume,
                    )
                finally:
                    os.close(prev_fd)
                progressed = bool(drained.projection.steps) or (
                    drained.cursor is not None and drained.cursor.offset > prev_offset
                )
                if progressed:
                    drained.has_unread_input = True
                    drained.source_exhausted = False
                    return drained
            return self._tail_open_file(
                trial,
                source,
                descriptor,
                file_stat,
                last_step_id=last_step_id,
                final=final,
                resume=resume,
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

    def _drainable_previous(
        self,
        trial: Path,
        newest: Path,
        newest_stat: os.stat_result,
        last_step_id: int,
        resume: TailResume | None,
    ) -> tuple[Path, int, os.stat_result, int] | None:
        """Drain the previously tailed rollout while it still has unread bytes."""
        prev_source: Path | None = None
        prev_identity: tuple[int, int] | None = None
        prev_offset = 0
        cached = self._tails.get(trial)
        if cached is not None:
            prev_source, prev_identity, prev_offset = (
                cached.source,
                cached.identity,
                cached.committed_offset,
            )
        elif resume is not None and resume.prior_cursor is not None:
            prev_source = trial / resume.prior_cursor.source
            prev_identity = (resume.prior_cursor.device, resume.prior_cursor.inode)
            prev_offset = resume.prior_cursor.offset
        elif last_step_id:
            try:
                published = _resume_batch(trial)
            except TailLimitError:
                published = None
            if published is not None and published.cursor.source.startswith(
                "agent/sessions/"
            ):
                prev_source = trial / published.cursor.source
                prev_identity = (published.cursor.device, published.cursor.inode)
                prev_offset = published.cursor.offset
        if (
            prev_source is None
            or prev_identity is None
            or prev_source == newest
            or prev_identity == (newest_stat.st_dev, newest_stat.st_ino)
        ):
            return None
        try:
            rel = str(prev_source.relative_to(trial))
            opened = _open_relative_file(trial, rel)
        except (ValueError, TailLimitError):
            return None
        if opened is None:
            return None
        fd, st = opened
        if (st.st_dev, st.st_ino) == prev_identity and st.st_size > prev_offset:
            return prev_source, fd, st, prev_offset
        os.close(fd)
        return None

    def _tail_open_file(
        self,
        trial: Path,
        source: Path,
        descriptor: int,
        file_stat: os.stat_result,
        *,
        last_step_id: int,
        final: bool = False,
        flush_pending: bool = False,
        resume: TailResume | None = None,
    ) -> NativeTailResult:
        """Project the complete records past this trial's offset in the open log."""
        if file_stat.st_size > MAX_SOURCE_BYTES:
            raise TailLimitError(LIVE_PAUSED)
        identity = (file_stat.st_dev, file_stat.st_ino)
        state = self._tails.get(trial)
        if state and _should_evict_cached(
            trial,
            state,
            state.projector.next_step_id,
            source,
            identity,
            last_step_id,
            resume,
        ):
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
                resume=resume,
            )
            if state is None and last_step_id and resume is None:
                raise TailLimitError("durable native cursor is unavailable")
            if state is not None:
                self._tails[trial] = state
        continued = (
            state is not None
            and _same_source_or_archived(
                trial, state.source, source, state.identity == identity
            )
            and state.identity == identity
            and file_stat.st_size >= state.offset
        )
        if continued and not _checkpoint_matches(descriptor, state):
            raise TailLimitError("native log committed history changed")
        if continued and state is not None:
            state.source = source
        if not continued:
            prior_tokens: int | None = None
            prior_cost: float | None = None
            if state is not None:
                prior_snap = state.projector.snapshot([])
                prior_tokens = prior_snap.total_tokens
                prior_cost = (
                    state.restored_cost
                    if state.restored_cost is not None
                    else prior_snap.estimated_cost_usd
                )
            projector = IncrementalCodexProjector(
                next_step_id=last_step_id + 1,
                estimate_cost=self._estimate_cost,
            )
            if prior_tokens is not None or prior_cost is not None:
                projector.restore_totals(prior_tokens, prior_cost, rotated=True)
            state = _TailState(
                source=source,
                identity=identity,
                offset=0,
                checkpoint="",
                partial=bytearray(),
                event_count=0,
                committed_offset=0,
                committed_event_count=0,
                committed_checkpoint=_read_checkpoint(descriptor, 0),
                restored_cost=prior_cost,
                projector=projector,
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
        lines, state.partial = _complete_lines(state.partial, chunk)
        at_eof = state.offset >= file_stat.st_size
        unterminated = False
        if (
            at_eof
            and state.partial
            and (
                final or (resume is not None and _final_record_complete(state.partial))
            )
        ):
            lines.append(state.partial)
            state.partial = bytearray()
            unterminated = True

        steps: list[dict] = []
        cost_inputs = _cost_inputs(state.projector)
        line_offset = buffer_start
        committed = False
        last_index = len(lines) - 1
        for index, line in enumerate(lines):
            terminator = 0 if unterminated and index == last_index else 1
            line_offset += len(line) + terminator
            if line:
                state.event_count += 1
                try:
                    decoded = (
                        decode_final_record(line)
                        if final and not terminator
                        else line.decode("utf-8")
                    )
                except UnicodeDecodeError as exc:
                    raise TailLimitError("native log is not valid UTF-8") from exc
                steps.extend(state.projector.feed_line(decoded, strict=True))
            if not state.projector.has_pending:
                state.committed_offset = line_offset
                state.committed_event_count = state.event_count
                committed = True
        if at_eof and (final or flush_pending) and state.projector.has_pending:
            steps.extend(state.projector.feed([], finalize=True).steps)
            if not state.projector.has_pending:
                state.committed_offset = line_offset
                state.committed_event_count = state.event_count
                committed = True
        if committed:
            state.committed_checkpoint = _read_checkpoint(
                descriptor, state.committed_offset
            )
        verified = _verify_native_file(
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
        return NativeTailResult(
            projection=projection,
            cursor=_cursor_for(trial, state),
            source_exhausted=state.committed_offset == verified.st_size,
            has_unread_input=state.offset < verified.st_size,
            holds_pending=(resume is not None or final)
            and (state.projector.has_pending or bool(state.partial)),
            usage_state=state.projector.export_usage_state(),
        )


class RawTextNativeTailer:
    """Project untrusted plaintext transcripts in UTF-8-safe chunks."""

    def __init__(self, *, estimate_cost: CostEstimator | None = None) -> None:
        """Start with no tails; *estimate_cost* prices usage the projectors count."""
        self._tails: dict[Path, _RawTailState] = {}
        self._estimate_cost = estimate_cost

    @property
    def active_tail_count(self) -> int:
        return len(self._tails)

    def evict(self, trial: Path) -> None:
        self._tails.pop(trial, None)

    def read_position(self, trial: Path) -> tuple[str, tuple[int, int], int] | None:
        """Current in-memory `(source, identity, offset)` read position for *trial*."""
        state = self._tails.get(trial)
        return (str(state.source), state.identity, state.offset) if state else None

    def tail(
        self,
        trial: Path,
        *,
        last_step_id: int,
        agent_name: str,
        model_name: str | None = None,
        scrub: Callable[[str], str] = shape_scrub,
        final: bool = False,
        live_log: str | None = None,
        resume: TailResume | None = None,
    ) -> NativeTailResult:
        """Tail `agent/<agent_name>.txt`, structured when *agent_name* has a projector
        (181), or the task's own *live_log* as plain text; *final* folds held lines."""
        if last_step_id < 0:
            raise ValueError("last_step_id cannot be negative")
        return self._tail_source(
            trial,
            last_step_id=last_step_id,
            agent_name=agent_name,
            model_name=model_name,
            final=final,
            scrub=scrub,
            opened=_open_agent_transcript(
                trial,
                agent_name,
                live_log,
                step_name=resume.step_name if resume is not None else None,
            ),
            step_source="agent",
            step_extra=None,
            announce_phase=False,
            structured=live_log is None and agent_name in SAME_FILE_PROJECTED_AGENTS,
            resume=resume,
        )

    def tail_verifier(
        self,
        trial: Path,
        *,
        last_step_id: int,
        agent_name: str,
        scrub: Callable[[str], str] = shape_scrub,
        final: bool = False,
        resume: TailResume | None = None,
    ) -> NativeTailResult:
        """Tail Harbor's mounted verifier stdout through the raw floor."""
        if last_step_id < 0:
            raise ValueError("last_step_id cannot be negative")
        return self._tail_source(
            trial,
            last_step_id=last_step_id,
            agent_name=agent_name,
            scrub=scrub,
            final=final,
            opened=_open_verifier_stdout(
                trial, step_name=resume.step_name if resume is not None else None
            ),
            step_source="system",
            step_extra={
                "phase": "verifier",
                "status": "running",
                "channel": "stdout",
            },
            announce_phase=True,
            structured=False,
            resume=resume,
        )

    def _tail_source(
        self,
        trial: Path,
        *,
        last_step_id: int,
        agent_name: str,
        opened: tuple[Path, int, os.stat_result] | None,
        step_source: str,
        step_extra: dict[str, str] | None,
        announce_phase: bool,
        structured: bool,
        model_name: str | None = None,
        scrub: Callable[[str], str] = shape_scrub,
        final: bool = False,
        resume: TailResume | None = None,
    ) -> NativeTailResult:
        """Tail *opened* from the cursor, restoring or starting the tail as needed."""
        if opened is None:
            # The transcript appears shortly after the container starts; an
            # absent file is a live stream with nothing published yet.
            self.evict(trial)
            return NativeTailResult(
                _raw_projection(agent_name, []), None, source_exhausted=True
            )
        source, descriptor, file_stat = opened
        try:
            return self._tail_open_file(
                trial,
                source,
                descriptor,
                file_stat,
                last_step_id=last_step_id,
                agent_name=agent_name,
                step_source=step_source,
                step_extra=step_extra,
                announce_phase=announce_phase,
                structured=structured,
                scrub=scrub,
                model_name=model_name,
                final=final,
                resume=resume,
            )
        except TailLimitError:
            self.evict(trial)
            raise
        except OSError as exc:
            self.evict(trial)
            raise TailLimitError("agent transcript could not be read safely") from exc
        except Exception as exc:
            self.evict(trial)
            raise TailLimitError("agent transcript projection failed safely") from exc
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
        agent_name: str,
        step_source: str,
        step_extra: dict[str, str] | None,
        announce_phase: bool,
        structured: bool,
        model_name: str | None = None,
        scrub: Callable[[str], str] = shape_scrub,
        final: bool = False,
        resume: TailResume | None = None,
    ) -> NativeTailResult:
        """Project the lines past this trial's offset in the open log, raw or
        structured."""
        if file_stat.st_size > MAX_SOURCE_BYTES:
            raise TailLimitError(LIVE_PAUSED)
        identity = (file_stat.st_dev, file_stat.st_ino)
        state = self._tails.get(trial)
        if state and _should_evict_cached(
            trial, state, state.next_step_id, source, identity, last_step_id, resume
        ):
            self.evict(trial)
            state = None
        if state is None:
            if len(self._tails) >= MAX_ACTIVE_TAILS:
                raise TailLimitError("active native tail limit exceeded")
            state = _restore_raw_state(
                trial,
                source,
                descriptor,
                identity,
                last_step_id=last_step_id,
                agent_name=agent_name,
                structured=structured,
                estimate_cost=self._estimate_cost,
                resume=resume,
            )
            if state is None and last_step_id and resume is None:
                raise TailLimitError("durable native cursor is unavailable")
            if state is not None:
                self._tails[trial] = state
        continued = (
            state is not None
            and _same_source_or_archived(
                trial, state.source, source, state.identity == identity
            )
            and state.identity == identity
            and file_stat.st_size >= state.offset
        )
        if continued and not _checkpoint_matches(descriptor, state):
            raise TailLimitError("native log committed history changed")
        if continued and state is not None:
            state.source = source
        if not continued:
            prior_tokens = None
            prior_cost = None
            if state is not None and state.projector is not None:
                prior_snap = state.projector.snapshot([])
                prior_tokens = prior_snap.total_tokens
                prior_cost = prior_snap.estimated_cost_usd
            projector = (
                incremental_projector_for(
                    agent_name,
                    next_step_id=last_step_id + 1,
                    estimate_cost=self._estimate_cost,
                )
                if structured
                else None
            )
            if projector is not None and model_name and projector.model_name is None:
                projector.model_name = model_name
            if projector is not None and (
                prior_tokens is not None or prior_cost is not None
            ):
                _restore_projector_totals(
                    projector, prior_tokens, prior_cost, rotated=True
                )
            state = _RawTailState(
                source=source,
                identity=identity,
                offset=0,
                checkpoint=_read_checkpoint(descriptor, 0),
                partial=bytearray(),
                committed_offset=0,
                committed_event_count=0,
                committed_checkpoint=_read_checkpoint(descriptor, 0),
                next_step_id=last_step_id + 1,
                projector=projector,
            )
            self._tails[trial] = state
        assert state is not None

        buffer_start = state.offset - len(state.partial)
        read_size = min(file_stat.st_size - state.offset, MAX_RAW_BYTES_PER_POLL)
        chunk = os.pread(descriptor, read_size, state.offset) if read_size > 0 else b""
        state.offset += len(chunk)
        if chunk and not _read_suffix_matches(descriptor, chunk, state.offset):
            raise TailLimitError("native log changed while being read")
        state.checkpoint = _read_checkpoint(descriptor, state.offset)

        if state.projector is not None:
            at_eof = state.offset >= file_stat.st_size
            steps = self._feed_structured(
                state, descriptor, buffer_start, chunk, at_eof=at_eof, final=final
            )
            consumed_offset = state.offset - len(state.partial)
            holds_pending = state.projector.has_pending or bool(state.partial)
        else:
            steps, holds_pending = self._feed_raw(
                trial,
                source,
                state,
                descriptor,
                chunk,
                scrub=scrub,
                final=final and state.offset == file_stat.st_size,
                last_step_id=last_step_id,
                step_source=step_source,
                step_extra=step_extra,
                announce_phase=announce_phase,
                already_announced=resume.already_announced
                if resume is not None
                else None,
            )
            consumed_offset = state.committed_offset
        verified = _verify_native_file(
            descriptor,
            identity,
            offset=state.offset,
            checkpoint=state.checkpoint,
        )
        projection = (
            state.projector.snapshot(steps)
            if state.projector is not None
            else _raw_projection(agent_name, steps)
        )
        export_state = (
            getattr(state.projector, "export_usage_state", None)
            if state.projector is not None
            else None
        )
        return NativeTailResult(
            projection=projection,
            cursor=_cursor_for(trial, state),
            source_exhausted=consumed_offset == verified.st_size,
            has_unread_input=state.offset < verified.st_size,
            holds_pending=holds_pending,
            usage_state=export_state() if export_state is not None else None,
        )

    @staticmethod
    def _feed_structured(
        state: _RawTailState,
        descriptor: int,
        buffer_start: int,
        chunk: bytes,
        *,
        at_eof: bool = False,
        final: bool = False,
    ) -> list[dict]:
        """Fold complete lines through the registered projector (181); a flush
        commits before its line, which may also have opened the next turn."""
        assert state.projector is not None
        lines, state.partial = _complete_lines(state.partial, chunk)
        unterminated = False
        if (
            at_eof
            and state.partial
            and (final or _final_record_complete(state.partial))
        ):
            # A final record with no trailing newline is complete once the file is; once
            # the phase has ended it is folded as it stands, as the stored fold does.
            lines.append(state.partial)
            state.partial = bytearray()
            unterminated = True
        steps: list[dict] = []
        line_start = buffer_start
        committed = False
        last_index = len(lines) - 1
        for index, line in enumerate(lines):
            terminator = 0 if unterminated and index == last_index else 1
            line_end = line_start + len(line) + terminator
            decoded = ""
            if line:
                state.event_count += 1
                try:
                    # Once the phase has ended, a character the end of the file cuts
                    # short is dropped, so the records before it still publish.
                    decoded = (
                        decode_final_record(line)
                        if final and not terminator
                        else line.decode("utf-8")
                    )
                except UnicodeDecodeError as exc:
                    raise TailLimitError("native log is not valid UTF-8") from exc
            before = len(steps)
            # An empty line reaches the projector too: it is a paragraph break.
            steps.extend(state.projector.feed_line(decoded, strict=True))
            _stamp_arrival(steps[before:])
            produced = len(steps) > before
            if state.projector.has_pending:
                if produced:
                    # This line also opened the still-pending next turn;
                    # commit before it so a restart re-derives that turn.
                    state.committed_offset = line_start
                    state.committed_event_count = state.event_count - 1
                    committed = True
            else:
                # Closed cleanly -- safe to commit past this line.
                state.committed_offset = line_end
                state.committed_event_count = state.event_count
                committed = True
            line_start = line_end
        flush_idle = getattr(state.projector, "flush_idle", None)
        idle: list[dict] | None = None
        if at_eof and final:
            # The agent phase has ended: what is still held is folded, as the stored
            # fold does, and the file is committed through it.
            idle = state.projector.feed([], finalize=True).steps
        elif at_eof and flush_idle is not None:
            # Nothing more is coming this poll: prose waiting for a paragraph
            # break is shown now, and the file is committed through it.
            idle = flush_idle()
        if idle is not None:
            _stamp_arrival(idle)
            steps.extend(idle)
            if not state.projector.has_pending:
                state.committed_offset = line_start
                state.committed_event_count = state.event_count
                committed = True
        if committed:
            state.committed_checkpoint = _read_checkpoint(
                descriptor, state.committed_offset
            )
        state.next_step_id = state.projector.next_step_id
        return steps

    @staticmethod
    def _feed_raw(
        trial: Path,
        source: Path,
        state: _RawTailState,
        descriptor: int,
        chunk: bytes,
        *,
        scrub: Callable[[str], str],
        final: bool,
        last_step_id: int,
        step_source: str,
        step_extra: dict[str, str] | None,
        announce_phase: bool,
        already_announced: bool | None = None,
    ) -> tuple[list[dict], bool]:
        """A phase handoff can flush held text, but must wait for complete UTF-8."""
        message, rest = decode_to_boundary(bytes(state.partial) + chunk)
        complete_utf8 = not rest
        if not final:
            cut = before_registered_secret(message, len(message), scrub) or 0
            rest = message[cut:].encode() + rest
            message = message[:cut]
        state.partial = bytearray(rest)
        if already_announced is not None:
            should_announce = announce_phase and not already_announced
        else:
            published = read_latest_step_batch(trial)
            current_source = str(source.relative_to(trial))
            should_announce = announce_phase and (
                published is None or published.cursor.source != current_source
            )
        steps: list[dict] = []
        if should_announce:
            steps.append(
                {
                    "step_id": state.next_step_id,
                    "timestamp": None,
                    "source": "system",
                    "message": "Verifier started.",
                    "extra": {
                        "phase": "verifier",
                        "status": "running",
                        "kind": "phase",
                    },
                }
            )
            state.next_step_id += 1
        if message:
            step: dict[str, object] = {
                "step_id": state.next_step_id,
                "timestamp": None,
                "source": step_source,
                "message": message,
            }
            if step_extra is not None:
                step["extra"] = step_extra
            steps.append(step)
            state.next_step_id += 1
            state.committed_event_count += 1
        _stamp_arrival(steps)
        state.committed_offset = state.offset - len(state.partial)
        state.committed_checkpoint = _read_checkpoint(
            descriptor, state.committed_offset
        )
        return steps, complete_utf8 and bool(rest)


def verifier_stdout_matches_cursor(
    trial: Path, cursor: LiveTailCursor, *, step_name: str | None = None
) -> bool:
    """Re-fence verifier stdout after reading a cross-file progress snapshot."""
    try:
        opened = _open_verifier_stdout(trial, step_name=step_name)
    except TailLimitError:
        return False
    if opened is None:
        return False
    source, descriptor, _file_stat = opened
    try:
        before = _prepare_native_file(descriptor)
        checkpoint = _read_checkpoint(descriptor, cursor.offset)
        after = _prepare_native_file(descriptor)
        return (
            cursor.source == str(source.relative_to(trial))
            and _native_snapshot(before) == _native_snapshot(after)
            and (cursor.device, cursor.inode) == (after.st_dev, after.st_ino)
            and cursor.offset == after.st_size
            and cursor.checkpoint_sha256 == checkpoint
        )
    except (OSError, ValueError):
        return False
    finally:
        os.close(descriptor)


def _native_snapshot(value: os.stat_result) -> tuple[int, ...]:
    """Compare identity, permissions and content metadata across a read."""
    return (
        value.st_uid,
        value.st_dev,
        value.st_ino,
        value.st_mode,
        value.st_nlink,
        value.st_size,
        value.st_mtime_ns,
        value.st_ctime_ns,
    )


def _raw_projection(agent_name: str, steps: list[dict]) -> Projection:
    """Raw text carries no model, version, extra, usage, or cost."""
    return Projection(
        state=ProjectionState.SUPPORTED,
        agent={
            "name": agent_name,
            "version": None,
            "model_name": None,
            "extra": {},
        },
        steps=steps,
    )


def decode_final_record(data: bytes | bytearray) -> str:
    """Strict UTF-8 for the last record of a log, less a character its end cuts short;
    any other byte that is not UTF-8 still raises."""
    return codecs.getincrementaldecoder("utf-8")().decode(data, final=False)


def decode_to_boundary(data: bytes) -> tuple[str, bytes]:
    """Split at the last complete UTF-8 sequence, carrying the remainder."""
    for keep in range(0, min(_MAX_PARTIAL_BYTES, len(data)) + 1):
        boundary = len(data) - keep
        try:
            return data[:boundary].decode("utf-8"), data[boundary:]
        except UnicodeDecodeError:
            continue
    raise TailLimitError("agent transcript is not valid UTF-8")


def _cursor_for(
    trial: Path, state: _TailState | _RawTailState
) -> LiveTailCursor | None:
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


def _open_dir_chain(
    trial: Path, parts: tuple[str, ...], dflags: int, roots: list[int]
) -> int | None:
    """Open *trial* then each directory in *parts* via `O_NOFOLLOW`, else None."""
    try:
        cur = os.open(trial, dflags)
    except FileNotFoundError:
        return None
    roots.append(cur)
    _prepare_native_directory(cur)
    for part in parts:
        if not is_step_name(part):
            raise TailLimitError("native log is not in a safe directory")
        try:
            child = _open_at(part, dflags, dir_fd=cur)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise TailLimitError("native log is not in a safe directory") from exc
        roots.append(child)
        _prepare_native_directory(child)
        cur = child
    return cur


def _has_dir_entries(parent_fd: int, name: str, dflags: int) -> bool:
    """Open *name* under *parent_fd* safely and return whether it has any entry."""
    try:
        sub_fd = _open_at(name, dflags, dir_fd=parent_fd)
    except FileNotFoundError:
        return False
    try:
        _prepare_native_directory(sub_fd)
        with os.scandir(sub_fd) as entries:
            return any(True for _ in entries)
    finally:
        os.close(sub_fd)


def inspect_trial_steps(
    trial: Path, declared_steps: tuple[str, ...], *, from_index: int = 0
) -> TrialStepsState:
    """Safely inspect declared step dirs and frontier `agent/`/`verifier/` subdirs."""
    _require_descriptor_traversal()
    dflags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    declared_set = set(declared_steps)
    roots: list[int] = []
    try:
        steps_fd = _open_dir_chain(trial, ("steps",), dflags, roots)
        if steps_fd is None:
            return TrialStepsState()
        existing, arch_a, arch_v, undeclared = set(), set(), set(), False
        with os.scandir(steps_fd) as entries:
            for e in entries:
                if e.name not in declared_set:
                    undeclared = True
                elif e.is_symlink() or not e.is_dir(follow_symlinks=False):
                    raise TailLimitError("native log is not in a safe directory")
                else:
                    existing.add(e.name)
        for name in declared_steps[max(0, from_index) :]:
            if name not in existing:
                continue
            try:
                step_fd = _open_at(name, dflags, dir_fd=steps_fd)
            except FileNotFoundError:
                existing.discard(name)
                continue
            try:
                _prepare_native_directory(step_fd)
                if _has_dir_entries(step_fd, "agent", dflags):
                    arch_a.add(name)
                if _has_dir_entries(step_fd, "verifier", dflags):
                    arch_v.add(name)
            finally:
                os.close(step_fd)
        return TrialStepsState(
            frozenset(existing), frozenset(arch_a), frozenset(arch_v), undeclared
        )
    except TailLimitError:
        raise
    except OSError as exc:
        raise TailLimitError("native log is not in a safe directory") from exc
    finally:
        for fd in reversed(roots):
            os.close(fd)


def read_source_slice(
    trial: Path,
    relative_source: str,
    offset: int,
    limit: int | None = None,
) -> tuple[bytes, SourceProbe, str] | None:
    """Read up to *limit* bytes of *relative_source* at *offset* with its checkpoint."""
    if (opened := _open_relative_file(trial, relative_source)) is None:
        return None
    fd, st = opened
    try:
        if st.st_size > MAX_SOURCE_BYTES:
            raise TailLimitError(LIVE_PAUSED)
        if not 0 <= offset <= st.st_size or (limit is not None and limit < 0):
            return None
        cap = MAX_RAW_BYTES_PER_POLL if limit is None else limit
        size = min(st.st_size - offset, cap)
        data = os.pread(fd, size, offset) if size > 0 else b""
        checkpoint = _read_checkpoint(fd, offset)
        if len(data) != size or _native_snapshot(os.fstat(fd)) != _native_snapshot(st):
            raise TailLimitError("native log changed while being read")
        probe = SourceProbe(relative_source, (st.st_dev, st.st_ino), st.st_size)
        return data, probe, checkpoint
    finally:
        os.close(fd)


def probe_source(
    trial: Path,
    *,
    kind: str,
    agent_name: str | None = None,
    live_log: str | None = None,
    step_name: str | None = None,
) -> SourceProbe | None:
    """Stat a live source (`sessions`, `agent`, or `verifier`) without tailing it."""
    if kind == "sessions":
        opened = _open_native_log(trial, step_name=step_name)
    elif kind == "agent":
        opened = _open_agent_transcript(
            trial, agent_name or "", live_log, step_name=step_name
        )
    elif kind == "verifier":
        opened = _open_verifier_stdout(trial, step_name=step_name)
    else:
        raise ValueError("unknown native log kind")
    if opened is None:
        return None
    source, fd, st = opened
    try:
        if st.st_size > MAX_SOURCE_BYTES:
            raise TailLimitError(LIVE_PAUSED)
        return SourceProbe(
            str(source.relative_to(trial)), (st.st_dev, st.st_ino), st.st_size
        )
    finally:
        os.close(fd)


def file_has_exact_prefix(
    trial: Path, *, prefix_source: str, target_source: str
) -> tuple[int, str] | None:
    """Compare the full prefix and return its byte length and checkpoint on a match."""
    if (opened_p := _open_relative_file(trial, prefix_source)) is None:
        return None
    p_fd, p_st = opened_p
    t_fd = -1
    try:
        if not 0 < p_st.st_size <= MAX_SOURCE_BYTES:
            return None
        if (opened_t := _open_relative_file(trial, target_source)) is None:
            return None
        t_fd, t_st = opened_t
        if not p_st.st_size <= t_st.st_size <= MAX_SOURCE_BYTES:
            return None
        for off in range(0, p_st.st_size, 64 * 1024):
            step = min(p_st.st_size - off, 64 * 1024)
            left = os.pread(p_fd, step, off)
            if len(left) != step or left != os.pread(t_fd, step, off):
                return None
        checkpoint = _read_checkpoint(t_fd, p_st.st_size)
        if _native_snapshot(os.fstat(p_fd)) != _native_snapshot(p_st):
            return None
        if _native_snapshot(os.fstat(t_fd)) != _native_snapshot(t_st):
            return None
        return p_st.st_size, checkpoint
    except OSError:
        return None
    finally:
        os.close(p_fd)
        if t_fd >= 0:
            os.close(t_fd)


def _open_relative_file(
    trial: Path, relative_source: str, *, config: bool = False
) -> tuple[int, os.stat_result] | None:
    """Traverse *relative_source* below *trial* through `O_NOFOLLOW` descriptors."""
    _require_descriptor_traversal()
    parts = Path(relative_source).parts
    if (
        not parts
        or Path(relative_source).is_absolute()
        or any(p in ("", ".", "..") or "\0" in p for p in parts)
    ):
        raise TailLimitError("native log is not in a safe directory")
    cloexec = getattr(os, "O_CLOEXEC", 0)
    dflags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | cloexec
    fflags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | cloexec
    roots: list[int] = []
    try:
        if (parent := _open_dir_chain(trial, parts[:-1], dflags, roots)) is None:
            return None
        fd = _open_at(parts[-1], fflags, dir_fd=parent)
        try:
            if config:
                st = os.fstat(fd)
                validate_live_file(st)
                if st.st_uid != os.geteuid():
                    raise TailLimitError("unsafe trial configuration")
                return fd, st
            return fd, _prepare_native_file(fd)
        except BaseException:
            os.close(fd)
            raise
    except FileNotFoundError:
        return None
    except TailLimitError:
        raise
    except OSError as exc:
        raise TailLimitError("native log cannot be read safely") from exc
    finally:
        for fd in reversed(roots):
            os.close(fd)


def read_relative_json(
    trial: Path, relative_source: str, *, max_bytes: int
) -> dict[str, object] | None:
    """Read one bounded JSON object below *trial* through `O_NOFOLLOW` descriptors."""
    try:
        opened = _open_relative_file(trial, relative_source, config=True)
        if opened is None:
            return None
        fd, before = opened
        try:
            if not 0 < before.st_size <= max_bytes:
                return None
            raw = os.pread(fd, before.st_size, 0)
            after = os.fstat(fd)
            if len(raw) != before.st_size or _native_snapshot(
                after
            ) != _native_snapshot(before):
                return None
        finally:
            os.close(fd)
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except (TailLimitError, OSError, ValueError, RecursionError):
        return None


def _same_source_or_archived(
    trial: Path, previous: Path, current: Path, same_identity: bool
) -> bool:
    """True for identical paths, or a same-inode Harbor move into `steps/<step>/`."""
    if previous == current:
        return True
    if not same_identity:
        return False
    try:
        prev_p = previous.relative_to(trial).parts
        curr_p = current.relative_to(trial).parts
    except ValueError:
        return False
    return (
        len(curr_p) >= 4
        and curr_p[0] == "steps"
        and is_step_name(curr_p[1])
        and curr_p[2] in ("agent", "verifier")
        and curr_p[2:] == prev_p
    )


def _should_evict_cached(
    trial: Path,
    state: _TailState | _RawTailState,
    next_id: int,
    source: Path,
    identity: tuple[int, int],
    last_step_id: int,
    resume: TailResume | None,
) -> bool:
    """Whether in-memory tail state must be evicted before resuming *source*."""
    if next_id != last_step_id + 1:
        return True
    if resume is None:
        return False
    same = state.identity == identity
    prior = resume.prior_cursor
    return (
        not same
        or not _same_source_or_archived(trial, state.source, source, same)
        or bool(
            prior
            and (prior.device, prior.inode) == identity
            and prior.offset > state.offset
        )
    )


def _open_native_log(
    trial: Path, *, step_name: str | None = None
) -> tuple[Path, int, os.stat_result] | None:
    """Select the last JSONL path in the root or archived session tree."""
    _require_descriptor_traversal()
    cloexec = getattr(os, "O_CLOEXEC", 0)
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | cloexec
    file_flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | cloexec
    roots: list[int] = []
    selected: tuple[Path, int, os.stat_result] | None = None
    directory_count = 0
    entry_count = 0
    file_count = 0
    base_parts = ("steps", step_name) if step_name is not None else ()
    try:
        base_fd = _open_dir_chain(trial, base_parts, directory_flags, roots)
        if base_fd is None:
            return None
        try:
            agent_fd = _open_at("agent", directory_flags, dir_fd=base_fd)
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
                                *base_parts, "agent", "sessions", *relative, entry.name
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


def _open_agent_transcript(
    trial: Path,
    agent_name: str,
    live_log: str | None = None,
    *,
    step_name: str | None = None,
) -> tuple[Path, int, os.stat_result] | None:
    """The agent's own output in `agent/`, or the `folder/file` its task names."""
    _require_descriptor_traversal()
    folder, _, name = (live_log or f"agent/{agent_log_name(agent_name)}").partition("/")
    if step_name is not None and folder != "agent":
        return None
    # The agent's name is not in the path of a log the task names.
    safe_agent = live_log or _AGENT_TRANSCRIPT_NAME.fullmatch(agent_name)
    if (
        not safe_agent
        or not LOG_FILE_NAME.fullmatch(name)
        or not LOG_FILE_NAME.fullmatch(folder)
        or folder == "verifier"
    ):
        raise TailLimitError("agent transcript name is unsafe")
    cloexec = getattr(os, "O_CLOEXEC", 0)
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | cloexec
    file_flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | cloexec
    roots: list[int] = []
    base_parts = ("steps", step_name) if step_name is not None else ()
    try:
        base_fd = _open_dir_chain(trial, base_parts, directory_flags, roots)
        if base_fd is None:
            return None
        try:
            agent_fd = _open_at(folder, directory_flags, dir_fd=base_fd)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise TailLimitError("native log is not in a safe directory") from exc
        roots.append(agent_fd)
        _prepare_native_directory(agent_fd)
        try:
            descriptor = _open_at(name, file_flags, dir_fd=agent_fd)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise TailLimitError("agent transcript cannot be read safely") from exc
        try:
            return (
                trial.joinpath(*base_parts, folder, name),
                descriptor,
                _prepare_native_file(descriptor),
            )
        except BaseException:
            os.close(descriptor)
            raise
    except OSError as exc:
        raise TailLimitError("agent transcript cannot be read safely") from exc
    finally:
        for descriptor in reversed(roots):
            os.close(descriptor)


def _open_verifier_stdout(
    trial: Path, *, step_name: str | None = None
) -> tuple[Path, int, os.stat_result] | None:
    """Open Harbor's incrementally written verifier output without path races."""
    _require_descriptor_traversal()
    cloexec = getattr(os, "O_CLOEXEC", 0)
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | cloexec
    file_flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | cloexec
    roots: list[int] = []
    base_parts = ("steps", step_name) if step_name is not None else ()
    try:
        base_fd = _open_dir_chain(trial, base_parts, directory_flags, roots)
        if base_fd is None:
            return None
        try:
            verifier_fd = _open_at("verifier", directory_flags, dir_fd=base_fd)
        except FileNotFoundError:
            return None
        roots.append(verifier_fd)
        _prepare_native_directory(verifier_fd)
        try:
            descriptor = _open_at("test-stdout.txt", file_flags, dir_fd=verifier_fd)
        except FileNotFoundError:
            return None
        try:
            return (
                trial.joinpath(*base_parts, "verifier", "test-stdout.txt"),
                descriptor,
                _prepare_native_file(descriptor),
            )
        except BaseException:
            os.close(descriptor)
            raise
    except OSError as exc:
        raise TailLimitError("verifier stdout cannot be read safely") from exc
    finally:
        for descriptor in reversed(roots):
            os.close(descriptor)


def _require_descriptor_traversal() -> None:
    """Require descriptor-relative opens, scans and positional reads."""
    if (
        not hasattr(os, "O_DIRECTORY")
        or not hasattr(os, "O_NOFOLLOW")
        or not hasattr(os, "O_NONBLOCK")
        or not hasattr(os, "pread")
        or os.open not in os.supports_dir_fd
        or os.scandir not in os.supports_fd
    ):
        raise TailLimitError("descriptor-relative native log traversal unavailable")


def validate_live_file(file_stat: os.stat_result) -> None:
    """Refuse anything but a single-link regular file writable only by its owner; the
    one rule for every file a live preview reads from a running trial."""
    # Review note: the owner is not checked. Harbor runs the agent as a task's
    # `[agent] user`, so its logs are not the tailer's own until the end-of-run chown;
    # O_NOFOLLOW dirfd traversal, the type, link and mode checks carry the safety.
    if (
        not stat.S_ISREG(file_stat.st_mode)
        or file_stat.st_nlink != 1
        or stat.S_IMODE(file_stat.st_mode) & 0o022
    ):
        raise TailLimitError("native log is not a safe regular file")


def _prepare_native_directory(descriptor: int) -> None:
    """Refuse a traversal step that is not a directory."""
    directory_stat = os.fstat(descriptor)
    # Harbor's mounted trial/agent trees are 0777 and the agent user makes its own
    # subdirectories; descriptors and O_NOFOLLOW pin traversal, so no owner is checked.
    if not stat.S_ISDIR(directory_stat.st_mode):
        raise TailLimitError("native log is not in a safe directory")


def _prepare_native_file(descriptor: int) -> os.stat_result:
    """Narrow a group-writable log the tailer may change, then validate it."""
    file_stat = os.fstat(descriptor)
    mode = stat.S_IMODE(file_stat.st_mode)
    if (
        stat.S_ISREG(file_stat.st_mode)
        and file_stat.st_nlink == 1
        and mode & 0o020
        and not mode & 0o002
    ):
        with contextlib.suppress(PermissionError):
            os.fchmod(descriptor, mode & ~0o020)
        file_stat = os.fstat(descriptor)
    validate_live_file(file_stat)
    return file_stat


def _verify_native_file(
    descriptor: int,
    identity: tuple[int, int],
    *,
    offset: int,
    checkpoint: str,
) -> os.stat_result:
    verified = os.fstat(descriptor)
    if (
        (verified.st_dev, verified.st_ino) != identity
        or verified.st_size < offset
        or _read_checkpoint(descriptor, offset) != checkpoint
    ):
        raise TailLimitError("native log identity changed while being read")
    validate_live_file(verified)
    return verified


def _open_at(name: str, flags: int, *, dir_fd: int) -> int:
    return os.open(name, flags, dir_fd=dir_fd)


def _checkpoint_matches(
    descriptor: int, state: _TailState | _RawTailState | None
) -> bool:
    return state is not None and (
        _read_checkpoint(descriptor, state.offset) == state.checkpoint
    )


def _read_suffix_matches(descriptor: int, chunk: bytes, offset: int) -> bool:
    """Check the end of the chunk against the open file."""
    length = min(len(chunk), CHECKPOINT_BYTES)
    return os.pread(descriptor, length, offset - length) == chunk[-length:]


def _restore_projector_totals(
    projector: IncrementalProjector,
    total_tokens: int | None,
    estimated_cost_usd: float | None,
    *,
    rotated: bool,
    usage_state: dict[str, Any] | None = None,
) -> None:
    """Seed a projector's durable token and cost baselines across rotations or
    restarts."""
    if not rotated and usage_state is not None:
        loader = getattr(projector, "load_usage_state", None)
        if loader is not None and loader(usage_state):
            return
    restore = getattr(projector, "restore_totals", None)
    if restore is not None:
        restore(total_tokens, estimated_cost_usd, rotated=rotated)
        return
    if total_tokens is not None:
        projector.total_usage = {"total_tokens": total_tokens}
        if isinstance(projector, UniversalProjector):
            projector.total_tokens = total_tokens


def _restore_tail_state(
    trial: Path,
    source: Path,
    descriptor: int,
    identity: tuple[int, int],
    *,
    last_step_id: int,
    estimate_cost: CostEstimator | None,
    resume: TailResume | None = None,
) -> _TailState | None:
    """Rebuild a structured tail from the last published batch's cursor, or None when
    it no longer matches the file."""
    prior_cursor = resume.prior_cursor if resume is not None else None
    published = resume.prior_batch if resume is not None else _resume_batch(trial)
    if prior_cursor is None and (resume is not None or published is None):
        return None
    cursor, rotated = _resume_cursor_with_rotation(
        trial,
        source,
        descriptor,
        identity,
        published=published,
        prior_cursor=prior_cursor,
        last_step_id=last_step_id,
    )
    checkpoint = cursor.checkpoint_sha256
    projector = IncrementalCodexProjector(
        next_step_id=last_step_id + 1, estimate_cost=estimate_cost
    )
    if published is not None:
        projector.model_name = published.model_name
        projector.agent_version = published.agent_version or "unknown"
        projector.agent_extra = dict(published.agent_extra)
        saved_state = (
            None
            if rotated
            else read_usage_state(
                trial,
                stream_ref=published.stream_ref,
                cursor=cursor,
                last_step_id=last_step_id,
            )
        )
        _restore_projector_totals(
            projector,
            published.total_tokens,
            published.estimated_cost_usd,
            rotated=rotated,
            usage_state=saved_state,
        )
    state = _TailState(
        source=source,
        identity=identity,
        offset=cursor.offset,
        checkpoint=checkpoint,
        partial=bytearray(),
        event_count=cursor.event_count,
        committed_offset=cursor.offset,
        committed_event_count=cursor.event_count,
        committed_checkpoint=checkpoint,
        restored_cost=published.estimated_cost_usd if published is not None else None,
        projector=projector,
    )
    if not _checkpoint_matches(descriptor, state):
        raise TailLimitError("durable native cursor fence changed")
    return state


def _stamp_arrival(steps: list[dict]) -> None:
    """A step whose log carried no time gets the moment the tail saw it (414)."""
    now = datetime.now(UTC).isoformat()
    for step in steps:
        if step.get("timestamp") is None:
            step["timestamp"] = now


def _restore_raw_state(
    trial: Path,
    source: Path,
    descriptor: int,
    identity: tuple[int, int],
    *,
    last_step_id: int,
    agent_name: str,
    structured: bool,
    estimate_cost: CostEstimator | None = None,
    resume: TailResume | None = None,
) -> _RawTailState | None:
    """Rebuild a raw tail from the last published batch's cursor, or None when it no
    longer matches the file."""
    prior_cursor = resume.prior_cursor if resume is not None else None
    published = resume.prior_batch if resume is not None else _resume_batch(trial)
    if prior_cursor is None and (resume is not None or published is None):
        return None
    cursor, rotated = _resume_cursor_with_rotation(
        trial,
        source,
        descriptor,
        identity,
        published=published,
        prior_cursor=prior_cursor,
        last_step_id=last_step_id,
    )
    projector = (
        incremental_projector_for(
            agent_name, next_step_id=last_step_id + 1, estimate_cost=estimate_cost
        )
        if structured
        else None
    )
    if projector is not None and published is not None:
        projector.model_name = published.model_name
        projector.agent_version = published.agent_version or "unknown"
        projector.agent_extra = dict(published.agent_extra)
        saved_state = (
            None
            if rotated
            else read_usage_state(
                trial,
                stream_ref=published.stream_ref,
                cursor=cursor,
                last_step_id=last_step_id,
            )
        )
        _restore_projector_totals(
            projector,
            published.total_tokens,
            published.estimated_cost_usd,
            rotated=rotated,
            usage_state=saved_state,
        )
    state = _RawTailState(
        source=source,
        identity=identity,
        offset=cursor.offset,
        checkpoint=cursor.checkpoint_sha256,
        partial=bytearray(),
        committed_offset=cursor.offset,
        committed_event_count=cursor.event_count,
        committed_checkpoint=cursor.checkpoint_sha256,
        next_step_id=last_step_id + 1,
        event_count=cursor.event_count,
        projector=projector,
    )
    if not _checkpoint_matches(descriptor, state):
        raise TailLimitError("durable native cursor fence changed")
    return state


def _resume_batch(trial: Path) -> LiveStepBatch | None:
    published = read_latest_step_batch(trial)
    if published is None and read_tail_cursor(trial) is not None:
        raise TailLimitError("generationless native cursor cannot be resumed")
    return published


def _resume_cursor(
    trial: Path,
    source: Path,
    descriptor: int,
    identity: tuple[int, int],
    *,
    published: LiveStepBatch | None,
    last_step_id: int,
    prior_cursor: LiveTailCursor | None = None,
) -> LiveTailCursor:
    """Validate a durable cursor and rebase it when the source rotated."""
    cursor, _ = _resume_cursor_with_rotation(
        trial,
        source,
        descriptor,
        identity,
        published=published,
        last_step_id=last_step_id,
        prior_cursor=prior_cursor,
    )
    return cursor


def _resume_cursor_with_rotation(
    trial: Path,
    source: Path,
    descriptor: int,
    identity: tuple[int, int],
    *,
    published: LiveStepBatch | None,
    last_step_id: int,
    prior_cursor: LiveTailCursor | None = None,
) -> tuple[LiveTailCursor, bool]:
    """Validate a durable cursor and report whether the source rotated."""
    if prior_cursor is not None:
        cursor = prior_cursor
    elif published is not None:
        cursor = published.cursor
    else:
        raise TailLimitError("durable native cursor is unavailable")
    cursor_source = Path(cursor.source)
    current_source = source.relative_to(trial)
    if (
        cursor_source.is_absolute()
        or ".." in cursor_source.parts
        or cursor.offset < 0
        or cursor.event_count < 0
        or not re.fullmatch(r"sha256:[0-9a-f]{64}", cursor.checkpoint_sha256)
    ):
        raise TailLimitError("durable native cursor is invalid")
    if (
        prior_cursor is None
        and published is not None
        and published.last_step_id != last_step_id
    ):
        raise TailLimitError("durable native cursor step generation changed")
    same_id = (cursor.device, cursor.inode) == identity
    rotated = (
        not _same_source_or_archived(trial, trial / cursor_source, source, same_id)
        or not same_id
        or os.fstat(descriptor).st_size < cursor.offset
    )
    if not rotated:
        return cursor, False
    return (
        LiveTailCursor(
            source=str(current_source),
            device=identity[0],
            inode=identity[1],
            offset=0,
            checkpoint_sha256=_read_checkpoint(descriptor, 0),
            event_count=0,
        ),
        True,
    )


def _read_checkpoint(descriptor: int, offset: int) -> str:
    """Return a short concurrent-write fence; native content stays untrusted."""
    length = min(offset, CHECKPOINT_BYTES)
    payload = os.pread(descriptor, length, offset - length) if length else b""
    if len(payload) != length:
        raise TailLimitError("native log changed while being read")
    return f"sha256:{hashlib.sha256(payload).hexdigest()}"


def _final_record_complete(tail: bytes) -> bool:
    """Complete JSON, or text that can never be a JSON record in flight (a banner).
    A record without its closing brace yet is not parsed, so growth costs no reparse."""
    # A string whose every poll ends on a `}` would still parse each time; agents
    # write whole records, so a write landing on a quoted `}` every poll is not a case
    # here, and incremental string state would add a lexer to the tail for it.
    first = _edge_byte(tail, range(len(tail)))
    if first != ord("{"):
        # A line the agent stopped writing inside a character waits for the rest.
        return not _ends_mid_character(tail)
    return _edge_byte(tail, range(len(tail) - 1, -1, -1)) == ord("}") and (
        _is_complete_json(tail)
    )


def _ends_mid_character(data: bytes | bytearray) -> bool:
    """Whether *data* is valid UTF-8 that stops inside its last character. An invalid
    byte anywhere gives False, so the line is taken and its strict decode fails."""
    # Review finding shown invalid: decoding the whole held line costs less than the
    # `json.loads` the `{` branch runs on each poll whose carried tail ends in `}`.
    # It repeats only on event-driven polls while the line stays cut, never on a timer,
    # and only a whole-line decode finds a bad byte before the cut.
    decoder = codecs.getincrementaldecoder("utf-8")()
    try:
        decoder.decode(data, final=False)
    except UnicodeDecodeError:
        return False
    return bool(decoder.getstate()[0])


def _edge_byte(data: bytes | bytearray, positions: range) -> int | None:
    """The first non-whitespace byte along *positions*, without copying *data*."""
    for index in positions:
        if data[index] not in b" \t\r\n":
            return data[index]
    return None


def _is_complete_json(record: bytes) -> bool:
    """Whether *record* parses as JSON."""
    try:
        json.loads(record)
    except (ValueError, UnicodeDecodeError, RecursionError):
        return False
    return True


def _complete_lines(
    partial: bytearray, chunk: bytes
) -> tuple[list[bytearray], bytearray]:
    """The complete lines of the carried line plus *chunk*, and the new carry; a chunk
    with no newline only grows the carry in place, so a long line is copied once."""
    partial += chunk
    if b"\n" not in chunk:
        return [], partial
    lines = partial.split(b"\n")
    return lines[:-1], lines[-1]


def _bounded_event_chunk(partial: Sized, chunk: bytes) -> bytes:
    """Scan the new chunk up to the event budget, counting any carried line."""
    start = 0
    events = 0
    while True:
        newline = chunk.find(b"\n", start)
        if newline < 0:
            return chunk
        if newline > start or (start == 0 and len(partial) > 0):
            events += 1
            if events == MAX_EVENTS_PER_POLL:
                return chunk[: newline + 1]
        start = newline + 1

"""Publish one bounded native tail as recoverable live-stream records."""

from __future__ import annotations

import json
import math
import os
import stat
from collections.abc import Callable
from pathlib import Path
from typing import Any
from uuid import UUID

from ge_core.live_trajectory import (
    LiveStepBatch,
    LiveStreamMeta,
    LiveStreamState,
    append_step_batch,
    live_publication_lock,
    make_stream_ref,
    parse_stream_ref,
    read_authoritative,
    read_latest_step_batch,
    read_meta,
    remove_tail_cursor,
    write_authoritative,
    write_meta,
)
from ge_core.scrubber import scrub as shape_scrub
from ge_core.scrubber import scrub_structure
from ge_worker.live_cost import estimate_live_cost
from ge_worker.native_tail import (
    CodexNativeTailer,
    NativeTailResult,
    RawTextNativeTailer,
    TailLimitError,
)

Scrub = Callable[[str], str]
_MAX_LABEL_BYTES = 1024
_MAX_AUTHORITATIVE_BYTES = 64 * 1024 * 1024
_TERMINAL_STATES = frozenset(
    {LiveStreamState.COMPLETE, LiveStreamState.FAILED, LiveStreamState.CANCELLED}
)


class LiveTrialPublisher:
    """Bridge a native projector to the durable worker/SSE file contract."""

    def __init__(
        self,
        *,
        tailer: CodexNativeTailer | None = None,
        raw_tailer: RawTextNativeTailer | None = None,
    ) -> None:
        self._tailer = tailer or CodexNativeTailer(estimate_cost=estimate_live_cost)
        self._raw_tailer = raw_tailer or RawTextNativeTailer()

    @property
    def active_tail_count(self) -> int:
        return self._tailer.active_tail_count + self._raw_tailer.active_tail_count

    def evict(self, trial: Path) -> None:
        """Release speculative native state without changing durable output."""
        self._tailer.evict(trial)
        self._raw_tailer.evict(trial)

    def publish_degraded(
        self,
        trial: Path,
        *,
        job_id: UUID | str,
        agent_name: str,
        detail: str,
        scrub: Scrub = shape_scrub,
        publish_if_empty: bool = True,
    ) -> LiveStreamMeta | None:
        """Publish a categorical failure without rebinding durable job state."""
        self.evict(trial)
        stream_ref, previous, published, last_step_id = self._durable_state(
            trial, job_id
        )
        if not publish_if_empty and previous is None and published is None:
            return None
        meta = LiveStreamMeta(
            stream_ref=stream_ref,
            trial_name=trial.name,
            agent_name=_safe_label(agent_name, scrub) or "unknown",
            model_name=(
                published.model_name
                if published is not None
                else previous.model_name
                if previous is not None
                else None
            ),
            state=LiveStreamState.DEGRADED,
            last_step_id=last_step_id,
            estimated_cost_usd=(
                published.estimated_cost_usd
                if published is not None
                else previous.estimated_cost_usd
                if previous is not None
                else None
            ),
            total_tokens=(
                published.total_tokens
                if published is not None
                else previous.total_tokens
                if previous is not None
                else None
            ),
            detail=_safe_label(detail, scrub) or "live preview unavailable",
        )
        return write_meta(trial, meta)

    def publish(
        self,
        trial: Path,
        *,
        job_id: UUID | str,
        agent_name: str,
        model_name: str | None = None,
        scrub: Scrub = shape_scrub,
    ) -> LiveStreamMeta:
        with live_publication_lock(trial):
            return self._publish_locked(
                trial,
                job_id=job_id,
                agent_name=agent_name,
                model_name=model_name,
                scrub=scrub,
            )

    def _publish_locked(
        self,
        trial: Path,
        *,
        job_id: UUID | str,
        agent_name: str,
        model_name: str | None,
        scrub: Scrub,
    ) -> LiveStreamMeta:
        """Append one crash-recoverable batch, then advance visible metadata."""
        stream_ref, previous, published, last_step_id = self._durable_state(
            trial, job_id
        )
        if previous is not None and previous.state in _TERMINAL_STATES:
            self.evict(trial)
            return previous
        safe_agent_name = _safe_label(agent_name, scrub) or "unknown"
        safe_configured_model = _safe_label(model_name, scrub)

        try:
            result = self._tail(trial, agent_name=agent_name, last_step_id=last_step_id)
            steps = _scrub_steps(result.projection.steps, scrub, last_step_id)
            next_last_step_id = steps[-1]["step_id"] if steps else last_step_id
            projected_model = result.projection.agent.get("model_name")
            safe_model_name = (
                _safe_label(projected_model, scrub)
                or (published.model_name if published is not None else None)
                or (previous.model_name if previous is not None else None)
                or safe_configured_model
            )
            safe_agent_version = _safe_label(
                result.projection.agent.get("version"), scrub
            ) or (published.agent_version if published is not None else None)
            safe_agent_extra = _safe_extra(
                result.projection.agent.get("extra"), scrub
            ) or (published.agent_extra if published is not None else {})
            estimated_cost = (
                result.projection.estimated_cost_usd
                if result.projection.estimated_cost_usd is not None
                else published.estimated_cost_usd
                if published is not None
                else previous.estimated_cost_usd
                if previous is not None
                else None
            )
            total_tokens = (
                result.projection.total_tokens
                if result.projection.total_tokens is not None
                else published.total_tokens
                if published is not None
                else previous.total_tokens
                if previous is not None
                else None
            )
            if result.cursor is not None and (
                published is None or steps or published.cursor != result.cursor
            ):
                append_step_batch(
                    trial,
                    LiveStepBatch(
                        stream_ref=stream_ref,
                        cursor=result.cursor,
                        steps=steps,
                        last_step_id=next_last_step_id,
                        model_name=safe_model_name,
                        agent_version=safe_agent_version,
                        agent_extra=safe_agent_extra,
                        estimated_cost_usd=estimated_cost,
                        total_tokens=total_tokens,
                    ),
                )
            meta = LiveStreamMeta(
                stream_ref=stream_ref,
                trial_name=trial.name,
                agent_name=safe_agent_name,
                model_name=safe_model_name,
                state=LiveStreamState.RUNNING,
                last_step_id=next_last_step_id,
                estimated_cost_usd=estimated_cost,
                total_tokens=total_tokens,
            )
            return write_meta(trial, meta)
        except TailLimitError as exc:
            self.evict(trial)
            meta = LiveStreamMeta(
                stream_ref=stream_ref,
                trial_name=trial.name,
                agent_name=safe_agent_name,
                model_name=(
                    published.model_name
                    if published is not None
                    else previous.model_name
                    if previous is not None
                    else safe_configured_model
                ),
                state=LiveStreamState.DEGRADED,
                last_step_id=last_step_id,
                estimated_cost_usd=(
                    published.estimated_cost_usd
                    if published is not None
                    else previous.estimated_cost_usd
                    if previous is not None
                    else None
                ),
                total_tokens=(
                    published.total_tokens
                    if published is not None
                    else previous.total_tokens
                    if previous is not None
                    else None
                ),
                detail=str(exc),
            )
            return write_meta(trial, meta)
        except Exception:
            # The projector may have consumed bytes that were not published.
            # Every storage/scrubbing failure must rebuild from durable state.
            self.evict(trial)
            raise

    def _tail(
        self, trial: Path, *, agent_name: str, last_step_id: int
    ) -> NativeTailResult:
        """Pin Codex to its first durable shape, with a raw-text floor."""
        if agent_name == "codex":
            published = read_latest_step_batch(trial)
            if published is not None and published.cursor.source.startswith(
                "agent/sessions/"
            ):
                self._raw_tailer.evict(trial)
                return self._tailer.tail(trial, last_step_id=last_step_id)
            if published is not None and published.cursor.source == "agent/codex.txt":
                self._tailer.evict(trial)
                return self._raw_tailer.tail(
                    trial, last_step_id=last_step_id, agent_name=agent_name
                )
            structured = self._tailer.tail(trial, last_step_id=last_step_id)
            if structured.cursor is not None:
                self._raw_tailer.evict(trial)
                return structured
            raw = self._raw_tailer.tail(
                trial, last_step_id=last_step_id, agent_name=agent_name
            )
            if not raw.projection.steps:
                return NativeTailResult(raw.projection, None)
            return raw
        self._tailer.evict(trial)
        return self._raw_tailer.tail(
            trial, last_step_id=last_step_id, agent_name=agent_name
        )

    def publish_terminal(
        self,
        trial: Path,
        *,
        job_id: UUID | str,
        state: LiveStreamState,
        trial_id: UUID | None,
        scrub: Scrub = shape_scrub,
    ) -> LiveStreamMeta:
        with live_publication_lock(trial):
            return self._publish_terminal_locked(
                trial,
                job_id=job_id,
                state=state,
                trial_id=trial_id,
                scrub=scrub,
            )

    def _publish_terminal_locked(
        self,
        trial: Path,
        *,
        job_id: UUID | str,
        state: LiveStreamState,
        trial_id: UUID | None,
        scrub: Scrub,
    ) -> LiveStreamMeta:
        """Seal a stream and replace its preview with trusted Harbor output."""
        if state not in _TERMINAL_STATES:
            raise ValueError("terminal publication requires a terminal state")
        stream_ref, previous, published, last_step_id = self._durable_state(
            trial, job_id
        )
        if previous is not None and previous.state in _TERMINAL_STATES:
            if previous.state is not state or previous.trial_id != trial_id:
                raise ValueError("terminal publication identity changed")
            return previous.model_copy(
                update={
                    "authoritative_trajectory": read_authoritative(
                        trial, stream_ref=stream_ref
                    )
                }
            )
        trajectory = _read_authoritative_source(trial)
        authoritative: dict[str, Any] | None = None
        detail = None
        try:
            if trajectory is not None:
                try:
                    candidate = scrub_structure(trajectory, scrub)
                    if not isinstance(candidate, dict):
                        raise ValueError("authoritative trajectory has invalid shape")
                    authoritative = candidate
                    write_authoritative(trial, authoritative, stream_ref=stream_ref)
                except Exception:  # noqa: BLE001 -- categorical telemetry only
                    authoritative = None
                    detail = "authoritative trajectory is unavailable"
            else:
                detail = "authoritative trajectory is unavailable"
            metrics = (
                authoritative.get("final_metrics")
                if authoritative is not None
                else None
            )
            raw_cost = (
                metrics.get("total_cost_usd") if isinstance(metrics, dict) else None
            )
            cost: float | None = None
            if isinstance(raw_cost, (int, float)) and not isinstance(raw_cost, bool):
                candidate_cost = float(raw_cost)
                if math.isfinite(candidate_cost) and candidate_cost >= 0:
                    cost = candidate_cost
            meta = LiveStreamMeta(
                stream_ref=stream_ref,
                trial_name=trial.name,
                agent_name=previous.agent_name if previous is not None else "unknown",
                model_name=(
                    published.model_name
                    if published is not None
                    else previous.model_name
                    if previous is not None
                    else None
                ),
                state=state,
                last_step_id=last_step_id,
                estimated_cost_usd=(
                    cost
                    if cost is not None
                    else published.estimated_cost_usd
                    if published is not None
                    else previous.estimated_cost_usd
                    if previous is not None
                    else None
                ),
                total_tokens=(
                    published.total_tokens
                    if published is not None
                    else previous.total_tokens
                    if previous is not None
                    else None
                ),
                trial_id=trial_id,
                detail=detail,
                authoritative_trajectory=authoritative,
            )
            durable = write_meta(trial, meta)
            return durable
        finally:
            self.evict(trial)
            remove_tail_cursor(trial)

    def _durable_state(
        self, trial: Path, job_id: UUID | str
    ) -> tuple[str, LiveStreamMeta | None, LiveStepBatch | None, int]:
        stream_ref = make_stream_ref(job_id, trial.name)
        previous = read_meta(trial)
        published = read_latest_step_batch(trial)
        if previous is not None and not _same_stream(previous.stream_ref, stream_ref):
            self.evict(trial)
            raise ValueError("live stream job identity changed")
        if (
            published is not None
            and not _same_stream(published.stream_ref, stream_ref)
            and (published.stream_ref is not None or previous is None)
        ):
            self.evict(trial)
            raise ValueError("live batch job identity changed")
        last_step_id = max(
            0,
            previous.last_step_id if previous is not None else 0,
            published.last_step_id if published is not None else 0,
        )
        return stream_ref, previous, published, last_step_id


def _same_stream(value: str | None, expected: str) -> bool:
    if value is None:
        return False
    try:
        return parse_stream_ref(value) == parse_stream_ref(expected)
    except ValueError:
        return False


def _safe_label(value: Any, scrub: Scrub) -> str | None:
    if not isinstance(value, str):
        return None
    candidate = scrub(value)
    return candidate if len(candidate.encode()) <= _MAX_LABEL_BYTES else None


def _safe_extra(value: Any, scrub: Scrub) -> dict[str, str]:
    if not isinstance(value, dict):
        return {}
    safe: dict[str, str] = {}
    for key, item in value.items():
        safe_key = _safe_label(key, scrub)
        safe_value = _safe_label(item, scrub)
        if safe_key is not None and safe_value is not None:
            safe[safe_key] = safe_value
    return safe


def _read_authoritative_source(trial: Path) -> dict[str, Any] | None:
    if (
        not hasattr(os, "O_DIRECTORY")
        or not hasattr(os, "O_NOFOLLOW")
        or os.open not in os.supports_dir_fd
    ):
        return None
    directory_flags = (
        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    )
    file_flags = (
        os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)
    )
    descriptors: list[int] = []
    try:
        trial_fd = os.open(trial, directory_flags)
        descriptors.append(trial_fd)
        agent_fd = os.open("agent", directory_flags, dir_fd=trial_fd)
        descriptors.append(agent_fd)
        source_fd = os.open("trajectory.json", file_flags, dir_fd=agent_fd)
        descriptors.append(source_fd)
        trial_stat = os.fstat(trial_fd)
        agent_stat = os.fstat(agent_fd)
        before = os.fstat(source_fd)
        if (
            not stat.S_ISDIR(trial_stat.st_mode)
            or not stat.S_ISDIR(agent_stat.st_mode)
            or not stat.S_ISREG(before.st_mode)
            or trial_stat.st_uid != os.geteuid()
            or agent_stat.st_uid != os.geteuid()
            or before.st_uid != os.geteuid()
            or stat.S_IMODE(before.st_mode) & 0o022
            or before.st_nlink != 1
            or before.st_size < 0
            or before.st_size > _MAX_AUTHORITATIVE_BYTES
        ):
            return None
        payload = bytearray()
        while len(payload) < before.st_size:
            chunk = os.read(source_fd, before.st_size - len(payload))
            if not chunk:
                return None
            payload.extend(chunk)
        if os.read(source_fd, 1):
            return None
        after = os.fstat(source_fd)
        if _source_snapshot(after) != _source_snapshot(before):
            return None
        value = json.loads(payload)
        return value if isinstance(value, dict) else None
    except (FileNotFoundError, OSError, UnicodeDecodeError, ValueError, RecursionError):
        return None
    finally:
        for descriptor in reversed(descriptors):
            os.close(descriptor)


def _source_snapshot(value: os.stat_result) -> tuple[int, ...]:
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


def _scrub_steps(
    steps: list[dict[str, Any]], scrub: Scrub, last_step_id: int
) -> list[dict[str, Any]]:
    scrubbed: list[dict[str, Any]] = []
    expected_step_id = last_step_id + 1
    for step in steps:
        try:
            candidate = json.loads(
                scrub(json.dumps(step, ensure_ascii=False, separators=(",", ":")))
            )
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise ValueError("scrubber returned an invalid preview step") from exc
        if (
            not isinstance(candidate, dict)
            or type(candidate.get("step_id")) is not int
            or candidate.get("step_id") != expected_step_id
            or not isinstance(candidate.get("source"), str)
            or not isinstance(candidate.get("message"), str)
            or not (
                candidate.get("timestamp") is None
                or isinstance(candidate.get("timestamp"), str)
            )
        ):
            raise ValueError("scrubber returned an invalid preview step")
        scrubbed.append(candidate)
        expected_step_id += 1
    return scrubbed

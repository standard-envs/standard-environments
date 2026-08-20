"""Publish one bounded native tail as recoverable live-stream records."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any
from uuid import UUID

from ge_core.live_trajectory import (
    LiveStepBatch,
    LiveStreamMeta,
    LiveStreamState,
    append_step_batch,
    make_stream_ref,
    parse_stream_ref,
    read_latest_step_batch,
    read_meta,
    write_meta,
)
from ge_core.scrubber import scrub as shape_scrub
from ge_worker.native_tail import CodexNativeTailer, TailLimitError

Scrub = Callable[[str], str]
_MAX_LABEL_BYTES = 1024


class LiveTrialPublisher:
    """Bridge a native projector to the durable worker/SSE file contract."""

    def __init__(self, *, tailer: CodexNativeTailer | None = None) -> None:
        self._tailer = tailer or CodexNativeTailer()

    @property
    def active_tail_count(self) -> int:
        return self._tailer.active_tail_count

    def evict(self, trial: Path) -> None:
        """Release speculative native state without changing durable output."""
        self._tailer.evict(trial)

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
        self._tailer.evict(trial)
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
        write_meta(trial, meta)
        return meta

    def publish(
        self,
        trial: Path,
        *,
        job_id: UUID | str,
        agent_name: str,
        model_name: str | None = None,
        scrub: Scrub = shape_scrub,
    ) -> LiveStreamMeta:
        """Append one crash-recoverable batch, then advance visible metadata."""
        stream_ref, previous, published, last_step_id = self._durable_state(
            trial, job_id
        )
        safe_agent_name = _safe_label(agent_name, scrub) or "unknown"
        safe_configured_model = _safe_label(model_name, scrub)

        if agent_name != "codex":
            self._tailer.evict(trial)
            meta = LiveStreamMeta(
                stream_ref=stream_ref,
                trial_name=trial.name,
                agent_name=safe_agent_name,
                model_name=safe_configured_model,
                state=LiveStreamState.UNSUPPORTED,
                last_step_id=last_step_id,
            )
            write_meta(trial, meta)
            return meta

        try:
            result = self._tailer.tail(trial, last_step_id=last_step_id)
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
            write_meta(trial, meta)
            return meta
        except TailLimitError as exc:
            self._tailer.evict(trial)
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
            write_meta(trial, meta)
            return meta
        except Exception:
            # The projector may have consumed bytes that were not published.
            # Every storage/scrubbing failure must rebuild from durable state.
            self._tailer.evict(trial)
            raise

    def _durable_state(
        self, trial: Path, job_id: UUID | str
    ) -> tuple[str, LiveStreamMeta | None, LiveStepBatch | None, int]:
        stream_ref = make_stream_ref(job_id, trial.name)
        previous = read_meta(trial)
        published = read_latest_step_batch(trial)
        if previous is not None and not _same_stream(previous.stream_ref, stream_ref):
            self._tailer.evict(trial)
            raise ValueError("live stream job identity changed")
        if (
            published is not None
            and not _same_stream(published.stream_ref, stream_ref)
            and (published.stream_ref is not None or previous is None)
        ):
            self._tailer.evict(trial)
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

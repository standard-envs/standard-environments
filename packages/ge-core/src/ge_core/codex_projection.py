"""Deterministic Codex JSONL to live-ATIF preview projection."""

from __future__ import annotations

import json
import logging
import math
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

from ge_core.live_trajectory import LiveStreamState

logger = logging.getLogger(__name__)

MAX_PREVIEW_STEPS = 10_000
MAX_PENDING_MESSAGE_BYTES = 2 * 1024 * 1024
MAX_NATIVE_LINE_BYTES = 256 * 1024

ProjectionState = LiveStreamState
CostEstimator = Callable[[str | None, dict[str, Any]], float | None]


@dataclass(slots=True)
class Projection:
    state: ProjectionState
    agent: dict[str, Any] = field(default_factory=dict)
    steps: list[dict[str, Any]] = field(default_factory=list)
    total_tokens: int | None = None
    estimated_cost_usd: float | None = None


class Projector(Protocol):
    def project(self, lines: list[str]) -> Projection: ...


class CodexProjector:
    """Project the stable ATIF preview subset from Codex rollout JSONL.

    Harbor groups tool calls with assistant messages from the same API call.
    They are consumed for grouping even though the preview does not publish
    their untrusted arguments or results.
    """

    def __init__(self, *, estimate_cost: CostEstimator | None = None) -> None:
        self._estimate_cost = estimate_cost

    def project(self, lines: list[str]) -> Projection:
        return IncrementalCodexProjector(estimate_cost=self._estimate_cost).feed(
            lines, finalize=True
        )


class TailLimitError(ValueError):
    """A native stream cannot be previewed safely within fixed bounds."""


class IncrementalCodexProjector:
    """Incremental state machine matching Harbor's Codex grouping semantics."""

    def __init__(
        self,
        *,
        next_step_id: int = 1,
        estimate_cost: CostEstimator | None = None,
    ) -> None:
        if next_step_id < 1:
            raise ValueError("next_step_id must be positive")
        self.next_step_id = next_step_id
        self._estimate_cost = estimate_cost
        self.model_name: str | None = None
        self.agent_version = "unknown"
        self.agent_extra: dict[str, Any] = {}
        self.total_usage: dict[str, Any] | None = None
        self.pending_parts: list[str] = []
        self.pending_timestamp: str | None = None
        self.pending_bytes = 0
        self.saw_model_output = False

    @property
    def has_pending(self) -> bool:
        return self.saw_model_output

    def feed(self, lines: list[str], *, finalize: bool = False) -> Projection:
        steps: list[dict[str, Any]] = []
        for line in lines:
            steps.extend(self.feed_line(line))
        if finalize:
            self._flush_pending(steps)
        return self.snapshot(steps)

    def feed_line(self, line: str, *, strict: bool = False) -> list[dict[str, Any]]:
        steps: list[dict[str, Any]] = []
        if len(line.encode()) > MAX_NATIVE_LINE_BYTES:
            raise TailLimitError("native log line limit exceeded")
        try:
            event = json.loads(line)
        except json.JSONDecodeError as exc:
            if strict:
                raise TailLimitError("native log contains malformed JSON") from exc
            return steps
        if not isinstance(event, dict):
            return steps
        payload = event.get("payload")
        if not isinstance(payload, dict):
            return steps
        event_type = event.get("type")
        timestamp = event.get("timestamp")
        if event_type == "session_meta":
            self._consume_session_meta(payload)
        elif event_type == "turn_context":
            candidate = payload.get("model")
            if isinstance(candidate, str):
                self.model_name = candidate
        elif event_type == "event_msg":
            self._consume_event_message(payload, steps)
        elif event_type == "response_item":
            self._consume_response(payload, timestamp, steps)
        if self.next_step_id - 1 > MAX_PREVIEW_STEPS:
            raise TailLimitError("native preview step limit exceeded")
        return steps

    def snapshot(self, steps: list[dict[str, Any]]) -> Projection:
        total_tokens = None
        estimated_cost = None
        if self.total_usage is not None:
            value = self.total_usage.get("total_tokens")
            total_tokens = (
                value
                if isinstance(value, int) and not isinstance(value, bool)
                else None
            )
            if self._estimate_cost is not None:
                try:
                    candidate = self._estimate_cost(
                        self.model_name, dict(self.total_usage)
                    )
                    if (
                        isinstance(candidate, (int, float))
                        and not isinstance(candidate, bool)
                        and candidate >= 0
                        and math.isfinite(candidate)
                    ):
                        estimated_cost = float(candidate)
                except Exception:
                    logger.debug("unable to estimate live Codex cost", exc_info=True)
        return Projection(
            state=ProjectionState.SUPPORTED,
            agent={
                "name": "codex",
                "version": self.agent_version,
                "model_name": self.model_name,
                "extra": self.agent_extra,
            },
            steps=steps,
            total_tokens=total_tokens,
            estimated_cost_usd=estimated_cost,
        )

    def _consume_session_meta(self, payload: dict[str, Any]) -> None:
        version = payload.get("cli_version")
        if isinstance(version, str):
            self.agent_version = version
        for key in ("originator", "cwd"):
            value = payload.get(key)
            if isinstance(value, str):
                self.agent_extra[key] = value

    def _consume_event_message(
        self, payload: dict[str, Any], steps: list[dict[str, Any]]
    ) -> None:
        kind = payload.get("type")
        if kind == "token_count":
            info = payload.get("info")
            if isinstance(info, dict):
                usage = info.get("total_token_usage")
                if isinstance(usage, dict):
                    self.total_usage = usage
            if self.saw_model_output:
                self._flush_pending(steps)
        elif kind == "task_complete":
            self._flush_pending(steps)

    def _consume_response(
        self,
        payload: dict[str, Any],
        timestamp: Any,
        steps: list[dict[str, Any]],
    ) -> None:
        kind = payload.get("type")
        if kind == "message":
            role = payload.get("role", "user")
            content = payload.get("content")
            text = (
                "".join(
                    block.get("text", "")
                    for block in content
                    if isinstance(block, dict)
                    and isinstance(block.get("text", ""), str)
                )
                if isinstance(content, list)
                else ""
            )
            if role != "assistant":
                self._flush_pending(steps)
                self._emit(
                    steps,
                    source="user" if role == "user" else "system",
                    timestamp=timestamp,
                    message=text,
                )
                return
            self._add_pending(text, timestamp)
            self.saw_model_output = True
        elif kind in {
            "function_call",
            "custom_tool_call",
            "function_call_output",
            "custom_tool_call_output",
            "web_search_call",
        }:
            if self.pending_timestamp is None and isinstance(timestamp, str):
                self.pending_timestamp = timestamp
            self.saw_model_output = True

    def _add_pending(self, text: str, timestamp: Any) -> None:
        self.pending_bytes += len(text.encode())
        if self.pending_bytes > MAX_PENDING_MESSAGE_BYTES:
            raise TailLimitError("native pending message limit exceeded")
        self.pending_parts.append(text)
        if isinstance(timestamp, str):
            self.pending_timestamp = timestamp

    def _flush_pending(self, steps: list[dict[str, Any]]) -> None:
        if self.saw_model_output:
            self._emit(
                steps,
                source="agent",
                timestamp=self.pending_timestamp,
                message="\n\n".join(part for part in self.pending_parts if part),
            )
        self.pending_parts.clear()
        self.pending_timestamp = None
        self.pending_bytes = 0
        self.saw_model_output = False

    def _emit(
        self,
        steps: list[dict[str, Any]],
        *,
        source: str,
        timestamp: Any,
        message: str,
    ) -> None:
        if self.next_step_id > MAX_PREVIEW_STEPS:
            raise TailLimitError("native preview step limit exceeded")
        steps.append(
            {
                "step_id": self.next_step_id,
                "timestamp": timestamp if isinstance(timestamp, str) else None,
                "source": source,
                "message": message,
            }
        )
        self.next_step_id += 1


_PROJECTORS: dict[str, type[CodexProjector]] = {"codex": CodexProjector}


def projector_for(
    agent_name: str, *, estimate_cost: CostEstimator | None = None
) -> Projector | None:
    factory = _PROJECTORS.get(agent_name)
    return factory(estimate_cost=estimate_cost) if factory is not None else None

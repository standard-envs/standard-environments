"""Deterministic goose stream-json to live-ATIF preview projection (181)."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from typing import Any

from ge_core.codex_projection import (
    MAX_NATIVE_LINE_BYTES,
    MAX_PENDING_MESSAGE_BYTES,
    MAX_PREVIEW_STEPS,
    MAX_SUPPORTED_OVERSIZED_LINE_BYTES,
    CostEstimator,
    Projection,
    ProjectionState,
    TailLimitError,
)

logger = logging.getLogger(__name__)


#: Non-JSON lines (banner, logs) are kept as system steps but never whole (PR 243).
MAX_SYSTEM_MESSAGE_CHARS = 4_096
#: Aggregate budget for system (non-JSON) output across one projection (PR 243).
MAX_SYSTEM_TOTAL_BYTES = 512 * 1024
_FALLBACK_RESULT = "[no output recorded]"
_FALLBACK_RESULT_BYTES = len(json.dumps(_FALLBACK_RESULT).encode())
#: Tool data may take at most half the pending budget so narration always fits.
MAX_PENDING_TOOL_BYTES = MAX_PENDING_MESSAGE_BYTES // 2


def _omitted_note(what: str, size: int) -> str:
    return (
        f"[{what} omitted from live preview: {size} bytes; "
        "download raw agent output for full retained evidence.]"
    )


class GooseProjector:
    """Project the ATIF preview subset from a goose stream-json transcript."""

    def __init__(self, *, estimate_cost: CostEstimator | None = None) -> None:
        self._estimate_cost = estimate_cost

    def project(self, lines: list[str]) -> Projection:
        return IncrementalGooseProjector(estimate_cost=self._estimate_cost).feed(
            lines, finalize=True
        )


class IncrementalGooseProjector:
    """Fold goose's one-event-per-line stream into ATIF steps by message id
    (181): one goose turn becomes one step, mirroring `IncrementalCodexProjector`."""

    def __init__(
        self,
        *,
        next_step_id: int = 1,
        estimate_cost: CostEstimator | None = None,
        native_line_limit: int | None = None,
    ) -> None:
        if next_step_id < 1:
            raise ValueError("next_step_id must be positive")
        self.next_step_id = next_step_id
        self._estimate_cost = estimate_cost
        self._native_line_limit = (
            MAX_NATIVE_LINE_BYTES if native_line_limit is None else native_line_limit
        )
        self.model_name: str | None = None
        self.agent_version = "unknown"
        self.agent_extra: dict[str, Any] = {}
        self.total_usage: dict[str, Any] | None = None
        self.pending_id: str | None = None
        self.pending_thinking: list[str] = []
        self.pending_text: list[str] = []
        self.pending_bytes = 0
        self.pending_tool_bytes = 0
        self.system_bytes = 0
        self.system_budget_spent = False
        self.pending_tool_calls: list[dict[str, Any]] = []
        self.pending_tool_results: dict[str, str] = {}
        self.pending_timestamp: str | None = None
        self.saw_content = False

    @property
    def has_pending(self) -> bool:
        return self.saw_content

    def feed(self, lines: list[str], *, finalize: bool = False) -> Projection:
        steps: list[dict[str, Any]] = []
        for line in lines:
            steps.extend(self.feed_line(line))
        if finalize:
            self._flush_pending(steps)
        return self.snapshot(steps)

    def feed_line(self, line: str, *, strict: bool = False) -> list[dict[str, Any]]:
        steps: list[dict[str, Any]] = []
        if not line:
            return steps
        line_bytes = len(line.encode())
        if line_bytes > self._native_line_limit:
            if line_bytes > MAX_SUPPORTED_OVERSIZED_LINE_BYTES:
                raise TailLimitError("native log line limit exceeded")
            try:
                oversized = json.loads(line)
            except json.JSONDecodeError:
                oversized = None  # a huge banner/log line becomes a bounded system step
            if oversized is not None:
                if not self._consume_oversized_tool_response(oversized, line_bytes):
                    raise TailLimitError("native log line limit exceeded")
                return steps
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            # A non-JSON line is goose's recipe banner or "goose is ready",
            # not corruption -- it stays visible as its own step (181).
            self._flush_pending(steps)
            if len(line) > MAX_SYSTEM_MESSAGE_CHARS:
                line = line[:MAX_SYSTEM_MESSAGE_CHARS] + _omitted_note(
                    "Rest of line", len(line.encode())
                )
            self.system_bytes += len(line.encode())
            if self.system_bytes > MAX_SYSTEM_TOTAL_BYTES:
                if not self.system_budget_spent:
                    self.system_budget_spent = True
                    self._emit(
                        steps,
                        source="system",
                        timestamp=None,
                        message=_omitted_note(
                            "Further non-JSON output", self.system_bytes
                        ),
                    )
                return steps
            self._emit(steps, source="system", timestamp=None, message=line)
            return steps
        if isinstance(event, dict) and event.get("type") == "message":
            message = event.get("message")
            if isinstance(message, dict):
                self._consume_message(message, steps)
        if self.next_step_id - 1 > MAX_PREVIEW_STEPS:
            raise TailLimitError("native preview step limit exceeded")
        return steps

    def snapshot(self, steps: list[dict[str, Any]]) -> Projection:
        return Projection(
            state=ProjectionState.SUPPORTED,
            agent={
                "name": "goose",
                "version": self.agent_version,
                "model_name": self.model_name,
                "extra": self.agent_extra,
            },
            steps=steps,
            total_tokens=None,
            estimated_cost_usd=None,
        )

    def _consume_message(
        self, message: dict[str, Any], steps: list[dict[str, Any]]
    ) -> None:
        role = message.get("role")
        msg_id = message.get("id")
        content = message.get("content")
        if not isinstance(msg_id, str) or not isinstance(content, list):
            return
        if role == "assistant":
            if self.pending_id is not None and self.pending_id != msg_id:
                self._flush_pending(steps)
            self.pending_id = msg_id
            self._note_timestamp(message.get("created"))
            self._note_model(message.get("metadata"))
            for block in content:
                if not isinstance(block, dict):
                    continue
                block_type = block.get("type")
                if block_type == "thinking":
                    self._append_pending(self.pending_thinking, block.get("thinking"))
                elif block_type == "text":
                    self._append_pending(self.pending_text, block.get("text"))
                elif block_type == "toolRequest":
                    self._consume_tool_request(block)
        elif role == "user":
            for block in content:
                if isinstance(block, dict) and block.get("type") == "toolResponse":
                    self._consume_tool_response(block)

    def _consume_tool_request(self, block: dict[str, Any]) -> None:
        call_id = block.get("id")
        tool_call = block.get("toolCall")
        if not isinstance(call_id, str) or not isinstance(tool_call, dict):
            return
        value = tool_call.get("value")
        name = value.get("name") if isinstance(value, dict) else None
        if not isinstance(name, str):
            return
        arguments = value.get("arguments") if isinstance(value, dict) else None
        if not isinstance(arguments, dict):
            arguments = {}
        call = {"tool_call_id": call_id, "function_name": name, "arguments": arguments}
        fallback = {"source_call_id": call_id, "content": _FALLBACK_RESULT}
        retained = len(json.dumps(call).encode()) + len(json.dumps(fallback).encode())
        if not self._charge_tool_bytes(retained):
            return  # budget spent: no further calls this turn (PR 243)
        self.pending_tool_calls.append(call)
        self.saw_content = True

    def _consume_tool_response(self, block: dict[str, Any]) -> None:
        call_id = block.get("id")
        result = block.get("toolResult")
        if not isinstance(call_id, str) or not isinstance(result, dict):
            return
        if call_id not in {call["tool_call_id"] for call in self.pending_tool_calls}:
            return  # a response for no pending call is never retained
        text = _tool_result_text(result)
        if text is None:
            return
        if call_id not in self.pending_tool_results:
            self._release_tool_bytes(_FALLBACK_RESULT_BYTES)  # replaces the fallback
        if not self._charge_tool_bytes(len(text.encode())):
            text = _omitted_note("Tool result", len(text.encode()))
            if not self._charge_tool_bytes(len(text.encode())):
                return
        self.pending_tool_results[call_id] = text

    def _release_tool_bytes(self, count: int) -> None:
        self.pending_tool_bytes = max(0, self.pending_tool_bytes - count)
        self.pending_bytes = max(0, self.pending_bytes - count)

    def _charge_tool_bytes(self, count: int) -> bool:
        # Tool data shares the turn budget with narration, capped at half of it.
        if self.pending_tool_bytes + count > MAX_PENDING_TOOL_BYTES:
            return False
        if self.pending_bytes + count > MAX_PENDING_MESSAGE_BYTES:
            return False
        self.pending_tool_bytes += count
        self.pending_bytes += count
        return True

    def _consume_oversized_tool_response(self, event: Any, line_bytes: int) -> bool:
        if not isinstance(event, dict) or event.get("type") != "message":
            return False
        message = event.get("message")
        if not isinstance(message, dict) or message.get("role") != "user":
            return False
        content = message.get("content")
        if not isinstance(content, list):
            return False
        pending_ids = {call["tool_call_id"] for call in self.pending_tool_calls}
        matched = False
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "toolResponse":
                continue
            call_id = block.get("id")
            matched = True  # a toolResponse line is consumed even when unmatched
            if not isinstance(call_id, str) or call_id not in pending_ids:
                continue
            omitted = _omitted_note("Tool result", line_bytes)
            if self._charge_tool_bytes(len(omitted.encode())):
                self.pending_tool_results[call_id] = omitted
        return matched

    def _append_pending(self, parts: list[str], value: Any) -> None:
        if not isinstance(value, str) or not value:
            return
        self.pending_bytes += len(value.encode())
        if self.pending_bytes > MAX_PENDING_MESSAGE_BYTES:
            raise TailLimitError("native pending message limit exceeded")
        parts.append(value)
        self.saw_content = True

    def _note_timestamp(self, created: Any) -> None:
        if isinstance(created, int) and not isinstance(created, bool):
            try:
                self.pending_timestamp = datetime.fromtimestamp(
                    created, tz=UTC
                ).isoformat()
            except (OverflowError, OSError, ValueError):
                self.pending_timestamp = None  # malformed metadata never aborts a fold

    def _note_model(self, metadata: Any) -> None:
        if not isinstance(metadata, dict):
            return
        inference = metadata.get("inference")
        if not isinstance(inference, dict):
            return
        candidate = inference.get("requestedModel")
        if isinstance(candidate, str):
            self.model_name = candidate

    def _flush_pending(self, steps: list[dict[str, Any]]) -> None:
        if self.saw_content:
            reasoning = "".join(self.pending_thinking)
            text = "".join(self.pending_text)
            message = "\n\n".join(part for part in (reasoning, text) if part)
            observations = [
                {
                    "source_call_id": call["tool_call_id"],
                    "content": self.pending_tool_results.get(
                        call["tool_call_id"], _FALLBACK_RESULT
                    ),
                }
                for call in self.pending_tool_calls
            ]
            self._emit(
                steps,
                source="agent",
                timestamp=self.pending_timestamp,
                message=message,
                tool_calls=list(self.pending_tool_calls) or None,
                observation={"results": observations} if observations else None,
            )
        self.pending_id = None
        self.pending_thinking.clear()
        self.pending_text.clear()
        self.pending_tool_calls.clear()
        self.pending_tool_results.clear()
        self.pending_timestamp = None
        self.pending_bytes = 0
        self.pending_tool_bytes = 0
        self.saw_content = False

    def _emit(
        self,
        steps: list[dict[str, Any]],
        *,
        source: str,
        timestamp: str | None,
        message: str,
        tool_calls: list[dict[str, Any]] | None = None,
        observation: dict[str, Any] | None = None,
    ) -> None:
        if self.next_step_id > MAX_PREVIEW_STEPS:
            raise TailLimitError("native preview step limit exceeded")
        step: dict[str, Any] = {
            "step_id": self.next_step_id,
            "timestamp": timestamp,
            "source": source,
            "message": message,
        }
        if tool_calls:
            step["tool_calls"] = tool_calls
        if observation is not None:
            step["observation"] = observation
        steps.append(step)
        self.next_step_id += 1


def _tool_result_text(result: dict[str, Any]) -> str | None:
    value = result.get("value")
    if not isinstance(value, dict):
        return None
    content = value.get("content")
    text = (
        "\n".join(
            block["text"]
            for block in content
            if isinstance(block, dict) and isinstance(block.get("text"), str)
        )
        if isinstance(content, list)
        else ""
    )
    is_error = bool(value.get("isError")) or result.get("status") == "error"
    if not is_error:
        return text
    return f"[tool error] {text}" if text else "[tool error]"

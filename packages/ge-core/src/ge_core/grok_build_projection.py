"""Deterministic grok-build JSONL to live-ATIF projection (414), moved from the
browser: text deltas coalesce, a call waits for its update, tracing lines are steps."""

from __future__ import annotations

import json
import re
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
    omitted_note,
)
from ge_core.goose_projection import (
    MAX_PENDING_TOOL_BYTES,
    MAX_SYSTEM_MESSAGE_CHARS,
)

_NO_OUTPUT = "[no output recorded]"
MAX_OUTSTANDING_CALLS = 64
_ANSI = re.compile("\x1b\\[[0-9;]*m")
_TRACING = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z\s+((?:WARN|ERROR|INFO|DEBUG|TRACE)\b.*)$"
)
_BOOKKEEPING = frozenset({"available_commands"})


class GrokBuildProjector:
    """Project the ATIF preview subset from a whole grok-build transcript."""

    def __init__(self, *, estimate_cost: CostEstimator | None = None) -> None:
        self._estimate_cost = estimate_cost

    def project(self, lines: list[str]) -> Projection:
        return IncrementalGrokBuildProjector(estimate_cost=self._estimate_cost).feed(
            lines, finalize=True
        )


class IncrementalGrokBuildProjector:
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
        self.pending_text: list[str] = []
        self.pending_bytes = 0
        #: Outstanding calls by id, in order: grok may open a second call before
        #: the first one's update arrives.
        self.pending_calls: dict[str, tuple[dict[str, Any], str]] = {}

    @property
    def has_pending(self) -> bool:
        return bool(self.pending_text) or bool(self.pending_calls)

    def feed(self, lines: list[str], *, finalize: bool = False) -> Projection:
        steps: list[dict[str, Any]] = []
        for line in lines:
            steps.extend(self.feed_line(line))
        if finalize:
            self._flush_text(steps)
            self._flush_calls(steps)
        return self.snapshot(steps)

    def feed_line(self, line: str, *, strict: bool = False) -> list[dict[str, Any]]:
        steps: list[dict[str, Any]] = []
        if not line:
            return steps
        line_bytes = len(line.encode())
        oversized = line_bytes > self._native_line_limit
        if oversized and line_bytes > MAX_SUPPORTED_OVERSIZED_LINE_BYTES:
            raise TailLimitError("native log line limit exceeded")
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            self._consume_plain(line, steps)
            return self._checked(steps)
        if not isinstance(event, dict):
            return self._checked(steps)
        kind = event.get("type")
        if kind == "text" and isinstance(event.get("data"), str):
            self._flush_calls(steps)
            self.pending_bytes += len(event["data"].encode())
            if self.pending_bytes > MAX_PENDING_MESSAGE_BYTES:
                raise TailLimitError("native pending message limit exceeded")
            self.pending_text.append(event["data"])
            return self._checked(steps)
        self._flush_text(steps)
        if kind == "tool_call" and isinstance(event.get("toolCallId"), str):
            # A second call may open before the first update; both stay pending.
            self._open_call(event)
        elif kind == "tool_call_update" and isinstance(event.get("toolCallId"), str):
            if event["toolCallId"] in self.pending_calls:
                self._flush_call(
                    steps,
                    event["toolCallId"],
                    _update_output(event, oversized, line_bytes),
                )
            # An update for a call already flushed is dropped, as the browser did.
        elif kind == "error" and isinstance(event.get("message"), str):
            self._flush_calls(steps)
            self._emit(steps, source="agent", message=f"Error: {event['message']}")
        elif kind in _BOOKKEEPING:
            pass
        else:
            self._flush_calls(steps)
            rendered = json.dumps(event)
            if len(rendered) > MAX_SYSTEM_MESSAGE_CHARS:
                rendered = rendered[:MAX_SYSTEM_MESSAGE_CHARS] + omitted_note(
                    "Rest of event", line_bytes
                )
            self._emit(
                steps,
                source="agent",
                message=f"Status: Unrecognized grok event: {rendered}",
            )
        return self._checked(steps)

    def snapshot(self, steps: list[dict[str, Any]]) -> Projection:
        return Projection(
            state=ProjectionState.SUPPORTED,
            agent={
                "name": "grok-build",
                "version": self.agent_version,
                "model_name": self.model_name,
                "extra": self.agent_extra,
            },
            steps=steps,
            total_tokens=None,
            estimated_cost_usd=None,
        )

    def _consume_plain(self, line: str, steps: list[dict[str, Any]]) -> None:
        self._flush_text(steps)
        self._flush_calls(steps)
        plain = _ANSI.sub("", line)
        captured = _TRACING.match(plain)
        message = f"Status: {captured.group(1)}" if captured else plain
        if len(message) > MAX_SYSTEM_MESSAGE_CHARS:
            message = message[:MAX_SYSTEM_MESSAGE_CHARS] + omitted_note(
                "Rest of line", len(line.encode())
            )
        self._emit(steps, source="system", message=message)

    def _open_call(self, event: dict[str, Any]) -> None:
        name = event.get("toolName")
        raw_input = event.get("rawInput")
        if isinstance(raw_input, dict):
            arguments: dict[str, Any] = raw_input
        elif isinstance(raw_input, str):
            arguments = {"raw_arguments": raw_input}
        else:
            arguments = {}
        call = {
            "tool_call_id": event["toolCallId"],
            "function_name": name if isinstance(name, str) else "tool",
            "arguments": arguments,
        }
        if len(json.dumps(call).encode()) > MAX_PENDING_TOOL_BYTES:
            call["arguments"] = {
                "raw_arguments": omitted_note(
                    "Tool input", len(json.dumps(arguments).encode())
                )
            }
        if len(self.pending_calls) >= MAX_OUTSTANDING_CALLS:
            raise TailLimitError("native pending tool call limit exceeded")
        title = event.get("title")
        self.pending_calls[call["tool_call_id"]] = (
            call,
            title if isinstance(title, str) else "",
        )

    def _flush_text(self, steps: list[dict[str, Any]]) -> None:
        if not self.pending_text:
            return
        message = "".join(self.pending_text)
        self.pending_text.clear()
        self.pending_bytes = 0
        if message:
            self._emit(steps, source="agent", message=message)

    def _flush_calls(self, steps: list[dict[str, Any]]) -> None:
        """Text or a new turn arrived: every outstanding call closes without output."""
        for call_id in list(self.pending_calls):
            self._flush_call(steps, call_id, None)

    def _flush_call(
        self, steps: list[dict[str, Any]], call_id: str, output: str | None
    ) -> None:
        call, title = self.pending_calls.pop(call_id)
        self._emit(
            steps,
            source="agent",
            message=title,
            tool_calls=[call],
            observation={
                "results": [
                    {
                        "source_call_id": call["tool_call_id"],
                        "content": output if output is not None else _NO_OUTPUT,
                    }
                ]
            },
        )

    def _emit(
        self,
        steps: list[dict[str, Any]],
        *,
        source: str,
        message: str,
        tool_calls: list[dict[str, Any]] | None = None,
        observation: dict[str, Any] | None = None,
    ) -> None:
        if self.next_step_id > MAX_PREVIEW_STEPS:
            raise TailLimitError("native preview step limit exceeded")
        step: dict[str, Any] = {
            "step_id": self.next_step_id,
            "timestamp": None,
            "source": source,
            "message": message,
        }
        if tool_calls:
            step["tool_calls"] = tool_calls
        if observation is not None:
            step["observation"] = observation
        steps.append(step)
        self.next_step_id += 1

    def _checked(self, steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if self.next_step_id - 1 > MAX_PREVIEW_STEPS:
            raise TailLimitError("native preview step limit exceeded")
        return steps


def _update_output(event: dict[str, Any], oversized: bool, line_bytes: int) -> str:
    if oversized:
        return omitted_note("Tool result", line_bytes)
    raw = event.get("rawOutput")
    if isinstance(raw, str):
        text = raw
    elif raw is None:
        text = json.dumps(event.get("content"))
    else:
        text = json.dumps(raw)
    if len(text.encode()) > MAX_PENDING_TOOL_BYTES:
        return omitted_note("Tool result", len(text.encode()))
    return text

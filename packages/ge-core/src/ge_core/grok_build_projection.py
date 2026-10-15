"""Deterministic grok-build JSONL to live-ATIF projection (414), moved from the
browser: text deltas coalesce, a call waits for its update, tracing lines are steps."""

from __future__ import annotations

import json
import re
from typing import Any

from ge_core.codex_projection import (
    CostEstimator,
    Projection,
    ProjectionState,
    join_loose_parts,
)

_NO_OUTPUT = "[no output recorded]"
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
    """Projects Grok Build's JSON stream into ATIF steps, one line at a time."""

    def __init__(
        self,
        *,
        next_step_id: int = 1,
        estimate_cost: CostEstimator | None = None,
    ) -> None:
        """Start an empty turn whose first step takes *next_step_id*; *estimate_cost*
        prices usage."""
        if next_step_id < 1:
            raise ValueError("next_step_id must be positive")
        self.next_step_id = next_step_id
        self._estimate_cost = estimate_cost
        self.model_name: str | None = None
        self.agent_version = "unknown"
        self.agent_extra: dict[str, Any] = {}
        self.total_usage: dict[str, Any] | None = None
        self.pending_text: list[str] = []
        self.loose_text = 0  # deltas appended since `pending_text` was last joined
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
        """Project one Grok Build line into the steps it completes; plain text becomes a
        system step."""
        steps: list[dict[str, Any]] = []
        if not line:
            return steps
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            self._consume_plain(line, steps)
            return steps
        if not isinstance(event, dict):
            return steps
        kind = event.get("type")
        if kind == "text" and isinstance(event.get("data"), str):
            self._flush_calls(steps)
            self.pending_text.append(event["data"])
            self.loose_text = join_loose_parts(self.pending_text, self.loose_text + 1)
            return steps
        self._flush_text(steps)
        if kind == "tool_call" and isinstance(event.get("toolCallId"), str):
            # A second call may open before the first update; both stay pending.
            self._open_call(event)
        elif kind == "tool_call_update" and isinstance(event.get("toolCallId"), str):
            if event["toolCallId"] in self.pending_calls:
                self._flush_call(
                    steps,
                    event["toolCallId"],
                    _update_output(event),
                )
            # An update for a call already flushed is dropped, as the browser did.
        elif kind == "error" and isinstance(event.get("message"), str):
            self._flush_calls(steps)
            self._emit(steps, source="agent", message=f"Error: {event['message']}")
        elif kind in _BOOKKEEPING:
            pass
        else:
            self._flush_calls(steps)
            self._emit(
                steps,
                source="agent",
                message=f"Status: Unrecognized grok event: {json.dumps(event)}",
            )
        return steps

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
        """Close the turn and show a plain-text line as a system step (tracing as
        Status)."""
        self._flush_text(steps)
        self._flush_calls(steps)
        plain = _ANSI.sub("", line)
        captured = _TRACING.match(plain)
        message = f"Status: {captured.group(1)}" if captured else plain
        self._emit(steps, source="system", message=message)

    def _open_call(self, event: dict[str, Any]) -> None:
        """Start a pending tool call from its opening event, keeping its input whole."""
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
        title = event.get("title")
        self.pending_calls[call["tool_call_id"]] = (
            call,
            title if isinstance(title, str) else "",
        )

    def _flush_text(self, steps: list[dict[str, Any]]) -> None:
        """Emit the joined text deltas as one agent step, if any, and reset them."""
        if not self.pending_text:
            return
        message = "".join(self.pending_text)
        self.pending_text.clear()
        self.loose_text = 0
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
        """Append one ATIF step with the next step id, and its calls and observation if
        given."""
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


def _update_output(event: dict[str, Any]) -> str:
    """A tool update's output, whole: a string `rawOutput` as is, else
    `rawOutput` or `content` as JSON."""
    raw = event.get("rawOutput")
    if isinstance(raw, str):
        return raw
    if raw is None:
        return json.dumps(event.get("content"))
    return json.dumps(raw)

"""Deterministic goose stream-json to live-ATIF preview projection (181)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from ge_cli_core.codex_projection import (
    CostEstimator,
    NativeProjector,
    Projection,
    ProjectionState,
    join_loose_parts,
)

_FALLBACK_RESULT = "[no output recorded]"


class GooseProjector:
    """Project the ATIF preview subset from a goose stream-json transcript."""

    def __init__(self, *, estimate_cost: CostEstimator | None = None) -> None:
        self._estimate_cost = estimate_cost

    def project(self, lines: list[str]) -> Projection:
        return IncrementalGooseProjector(estimate_cost=self._estimate_cost).feed(
            lines, finalize=True
        )


class IncrementalGooseProjector(NativeProjector):
    """Fold goose's one-event-per-line stream into ATIF steps by message id
    (181): one goose turn becomes one step, mirroring `IncrementalCodexProjector`."""

    def __init__(
        self,
        *,
        next_step_id: int = 1,
        estimate_cost: CostEstimator | None = None,
    ) -> None:
        """Start an empty turn whose first step takes *next_step_id*; goose is not
        priced, and *estimate_cost* only fits the factory protocol."""
        if next_step_id < 1:
            raise ValueError("next_step_id must be positive")
        self.next_step_id = next_step_id
        self._estimate_cost = estimate_cost
        self.model_name: str | None = None
        self.agent_version = "unknown"
        self.agent_extra: dict[str, Any] = {}
        self.total_usage: dict[str, Any] | None = None
        self.pending_id: str | None = None
        self.pending_thinking: list[str] = []
        self.pending_text: list[str] = []
        self.pending_tool_calls: list[dict[str, Any]] = []
        self.pending_call_ids: set[str] = set()  # each pending call's id
        self.pending_tool_results: dict[str, str] = {}
        self.pending_timestamp: str | None = None
        #: Deltas appended to each pending list since its last join, by list id.
        self.loose_parts: dict[int, int] = {}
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
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            # A non-JSON line is goose's recipe banner or "goose is ready", not
            # corruption: it stays its own step (181) and *strict* does not raise.
            self._flush_pending(steps)
            self._emit(steps, source="system", timestamp=None, message=line)
            return steps
        if isinstance(event, dict) and event.get("type") == "message":
            message = event.get("message")
            if isinstance(message, dict):
                self._consume_message(message, steps)
        return steps

    def export_state(self) -> dict[str, Any]:
        """Goose reports a model but no live token or cost totals."""
        return {"model_name": self.model_name}

    def restore_state(self, state: dict[str, Any], *, rotated: bool = False) -> None:
        """Carry the model label forward."""
        self.model_name = state.get("model_name")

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
        """Hold a toolRequest block as a pending call, indexed by its id."""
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
        self.pending_tool_calls.append(call)
        self.pending_call_ids.add(call_id)
        self.saw_content = True

    def _consume_tool_response(self, block: dict[str, Any]) -> None:
        """Keep a toolResponse's text for its pending call; one for no pending call is
        dropped."""
        call_id = block.get("id")
        result = block.get("toolResult")
        if not isinstance(call_id, str) or not isinstance(result, dict):
            return
        if call_id not in self.pending_call_ids:
            return  # a response for no pending call is never retained
        text = _tool_result_text(result)
        if text is None:
            return
        self.pending_tool_results[call_id] = text

    def _append_pending(self, parts: list[str], value: Any) -> None:
        """Add one non-empty fragment to *parts*, joining batches with no separator."""
        if not isinstance(value, str) or not value:
            return
        parts.append(value)
        self.loose_parts[id(parts)] = join_loose_parts(
            parts, self.loose_parts.get(id(parts), 0) + 1
        )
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
        """Emit the pending turn, reasoning then text, as one agent step with its
        calls, then reset."""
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
        self.pending_call_ids.clear()
        self.pending_tool_results.clear()
        self.pending_timestamp = None
        self.loose_parts.clear()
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

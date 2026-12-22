"""Deterministic codex exec JSONL (`agent/codex.txt`) to live-ATIF projection (414).

Moved from the browser (`projectCodexExecFrames`): the worker publishes
structured steps once, for every lane, instead of each viewer re-parsing text.
"""

from __future__ import annotations

import json
from typing import Any

from ge_cli_core.codex_projection import (
    CostEstimator,
    Projection,
    ProjectionState,
)

_NO_RESULT = "[no result recorded]"
_NO_OUTPUT = "[no output recorded]"


class CodexExecProjector:
    """Project the ATIF preview subset from a whole codex exec transcript."""

    def __init__(self, *, estimate_cost: CostEstimator | None = None) -> None:
        self._estimate_cost = estimate_cost

    def project(self, lines: list[str]) -> Projection:
        return IncrementalCodexExecProjector(estimate_cost=self._estimate_cost).feed(
            lines, finalize=True
        )


class IncrementalCodexExecProjector:
    """One completed exec item is one step; nothing is ever pending."""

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
        self.agent_extra: dict[str, Any] = {"originator": "codex_exec"}
        self.total_usage: dict[str, Any] | None = None

    @property
    def has_pending(self) -> bool:
        return False

    def feed(self, lines: list[str], *, finalize: bool = False) -> Projection:
        steps: list[dict[str, Any]] = []
        for line in lines:
            steps.extend(self.feed_line(line))
        return self.snapshot(steps)

    def feed_line(self, line: str, *, strict: bool = False) -> list[dict[str, Any]]:
        """Project one `codex exec --json` line into the steps it completes; plain text
        is skipped."""
        steps: list[dict[str, Any]] = []
        if not line:
            return steps
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            # Review finding shown invalid: codex prints its banner and warnings as
            # plain text, so *strict* does not raise; only its rollout file must parse.
            return steps
        if not isinstance(event, dict):
            return steps
        kind = event.get("type")
        if kind == "error" and isinstance(event.get("message"), str):
            self._emit(steps, message=f"Error: {event['message']}")
        elif kind == "turn.completed" and isinstance(event.get("usage"), dict):
            self.total_usage = event["usage"]
        elif kind == "item.completed":
            item = event.get("item")
            if isinstance(item, dict):
                self._consume_item(item, steps)
        return steps

    def snapshot(self, steps: list[dict[str, Any]]) -> Projection:
        """*steps* as a supported projection, with the run's tokens totalled so far."""
        usage = self.total_usage or {}
        total = (
            _count(usage.get("input_tokens")) + _count(usage.get("output_tokens"))
            if self.total_usage
            else None
        )
        return Projection(
            state=ProjectionState.SUPPORTED,
            agent={
                "name": "codex",
                "version": self.agent_version,
                "model_name": self.model_name,
                "extra": self.agent_extra,
            },
            steps=steps,
            total_tokens=total,
            estimated_cost_usd=None,
        )

    def _consume_item(self, item: dict[str, Any], steps: list[dict[str, Any]]) -> None:
        """Project one codex exec item into steps, its text and output whole."""
        kind = item.get("type")
        item_id = item.get("id")
        call_id = item_id if isinstance(item_id, str) else f"item-{self.next_step_id}"
        if kind in {"agent_message", "reasoning"} and isinstance(item.get("text"), str):
            self._emit(steps, message=item["text"])
        elif kind == "command_execution" and isinstance(item.get("command"), str):
            output = item.get("aggregated_output")
            self._emit(
                steps,
                message="",
                call_id=call_id,
                name="command_execution",
                arguments={"command": item["command"]},
                result=output if isinstance(output, str) else _NO_OUTPUT,
            )
        elif (
            kind == "mcp_tool_call"
            and isinstance(item.get("server"), str)
            and isinstance(item.get("tool"), str)
        ):
            arguments = item.get("arguments")
            self._emit(
                steps,
                message="",
                call_id=call_id,
                name=f"{item['server']}.{item['tool']}",
                arguments=arguments if isinstance(arguments, dict) else {},
                result=_mcp_result_text(item),
            )

    def _emit(
        self,
        steps: list[dict[str, Any]],
        *,
        message: str,
        call_id: str | None = None,
        name: str | None = None,
        arguments: dict[str, Any] | None = None,
        result: str | None = None,
    ) -> None:
        step: dict[str, Any] = {
            "step_id": self.next_step_id,
            "timestamp": None,
            "source": "agent",
            "message": message,
        }
        if call_id is not None and name is not None:
            content = result if result is not None else _NO_RESULT
            step["tool_calls"] = [
                {
                    "tool_call_id": call_id,
                    "function_name": name,
                    "arguments": arguments or {},
                }
            ]
            step["observation"] = {
                "results": [{"source_call_id": call_id, "content": content}]
            }
        steps.append(step)
        self.next_step_id += 1


def _mcp_result_text(item: dict[str, Any]) -> str:
    error = item.get("error")
    if isinstance(error, dict) and isinstance(error.get("message"), str):
        return error["message"]
    result = item.get("result")
    if result is None:
        return _NO_RESULT
    if not isinstance(result, dict):
        return str(result)
    content = result.get("content")
    if not isinstance(content, list):
        return json.dumps(result)
    rendered: list[str] = []
    for block in content:
        if not isinstance(block, dict):
            rendered.append(str(block))
        elif isinstance(block.get("text"), str):
            rendered.append(block["text"])
        else:
            rendered.append(json.dumps(block))
    return "\n".join(rendered)


def _count(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0

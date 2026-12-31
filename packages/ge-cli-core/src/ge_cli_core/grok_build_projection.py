"""Deterministic grok-build JSONL to live-ATIF projection (414): deltas coalesce, a call
waits for its update, tracing lines are steps, and usage is read as Harbor reads it."""

from __future__ import annotations

import json
import logging
import re
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ge_cli_core.codex_projection import (
    CostEstimator,
    Projection,
    ProjectionState,
    SessionUsageAccumulator,
    clean_cost,
    estimate_cost,
    join_loose_parts,
)

_NO_OUTPUT = "[no output recorded]"
_ANSI = re.compile("\x1b\\[[0-9;]*m")
_TRACING = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z\s+((?:WARN|ERROR|INFO|DEBUG|TRACE)\b.*)$"
)
_BOOKKEEPING = frozenset({"available_commands"})
#: Harbor's `GrokBuild._USD_TICKS_PER_DOLLAR`; `se` installs no Harbor.
_USD_TICKS_PER_DOLLAR = 10_000_000_000

logger = logging.getLogger(__name__)


class GrokUsage(BaseModel):
    """Harbor's `GrokUsage`, copied because `se` installs no Harbor; a ge_core test
    holds it to the installed one. `input_tokens` excludes both cache counts."""

    model_config = ConfigDict(extra="ignore")

    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    cache_read_input_tokens: int = Field(default=0, ge=0)
    cache_creation_input_tokens: int = Field(default=0, ge=0)
    reasoning_tokens: int = Field(default=0, ge=0)

    @property
    def prompt_tokens(self) -> int:
        """The whole prompt: fresh, cache-read and cache-write."""
        return (
            self.input_tokens
            + self.cache_read_input_tokens
            + self.cache_creation_input_tokens
        )

    @property
    def completion_tokens(self) -> int:
        """Billed output; `reasoning_tokens` is a detail inside it."""
        return self.output_tokens

    @classmethod
    def sum(cls, usages: list[GrokUsage]) -> GrokUsage | None:
        """Every bucket added up; None for no usages."""
        if not usages:
            return None
        return cls(
            **{
                name: sum(getattr(usage, name) for usage in usages)
                for name in cls.model_fields
            }
        )


class GrokBuildProjector:
    """Project the ATIF preview subset from a whole grok-build transcript."""

    def __init__(self, *, estimate_cost: CostEstimator | None = None) -> None:
        self._estimate_cost = estimate_cost

    def project(self, lines: list[str]) -> Projection:
        return IncrementalGrokBuildProjector(estimate_cost=self._estimate_cost).feed(
            lines, finalize=True
        )


class IncrementalGrokBuildProjector(SessionUsageAccumulator):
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
        super().__init__(None)
        self._estimate_calls = estimate_cost
        self.agent_version = "unknown"
        self.agent_extra: dict[str, Any] = {}
        self.pending_text: list[str] = []
        self.loose_text = 0  # deltas appended since `pending_text` was last joined
        #: `thought` deltas: the reasoning behind the next call or text step.
        self.pending_thought: list[str] = []
        self.loose_thought = 0
        #: Outstanding calls by id, in order, each with its title and reasoning: grok
        #: may open a second call before the first one's update arrives.
        self.pending_calls: dict[str, tuple[dict[str, Any], str, str | None]] = {}
        self.summed: GrokUsage | None = None
        self.settled: GrokUsage | None = None
        self.terminal = False

    def export_state(self) -> dict[str, Any]:
        """Keep call sums at the cursor separate from the last terminal snapshot."""
        return super().export_state() | {
            "summed": self.settled.model_dump() if self.settled else None,
            "terminal": self.terminal,
        }

    def restore_state(self, state: dict[str, Any], *, rotated: bool = False) -> None:
        """A replacement starts its own call sum after the prior file's last total."""
        super().restore_state(state, rotated=rotated)
        self.summed = self.settled = _usage({"usage": state.get("summed")})
        self.terminal = state.get("terminal", False)
        if rotated:
            if not self.terminal and self.settled:
                self._finish_session({})
                self.seal_usage()
            self.summed = self.settled = None
            self.terminal = False

    @property
    def has_pending(self) -> bool:
        """Whether text, reasoning or a tool call is still waiting to become a step."""
        return (
            bool(self.pending_text)
            or bool(self.pending_thought)
            or bool(self.pending_calls)
        )

    def feed(self, lines: list[str], *, finalize: bool = False) -> Projection:
        """Project *lines*, closing every pending step when *finalize*, and snapshot."""
        steps: list[dict[str, Any]] = []
        for line in lines:
            steps.extend(self.feed_line(line))
        if finalize:
            self._flush_text(steps)
            self._close_turn(steps)
            self.settled = self.summed
        return self.snapshot(steps)

    def feed_line(self, line: str, *, strict: bool = False) -> list[dict[str, Any]]:
        """Project one line into the steps it completes; usage settles where the tailer
        commits: past a quiet line, or before one that emits and stays open."""
        before = self.summed
        steps = self._project_line(line)
        if not self.has_pending:
            self.settled = self.summed
        elif steps:
            self.settled = before
        return steps

    def _price(self, usage: GrokUsage) -> float | None:
        """Include cache reads and writes in the estimator's prompt count."""
        return estimate_cost(
            self._estimate_calls,
            self.model_name,
            {
                "input_tokens": usage.prompt_tokens,
                "cached_input_tokens": usage.cache_read_input_tokens,
                "cache_write_input_tokens": usage.cache_creation_input_tokens,
                "output_tokens": usage.completion_tokens,
                "total_tokens": usage.prompt_tokens + usage.completion_tokens,
            },
        )

    def _finish_session(self, event: dict[str, Any]) -> None:
        """Replace running calls with the terminal total."""
        terminal = _usage(event)
        # Harbor keeps terminal usage even if incomplete. Calls can omit subagents.
        usage = terminal or self.summed
        if not self.terminal:
            # Without a checkpoint, flat totals have no session ID or terminal flag.
            # A same-file terminal replaces them to avoid counting open calls twice.
            self.total_usage = self.active_cost_usd = self.legacy_tokens = None
        if event.get("sessionId"):
            self.start_session(event["sessionId"])
        reported = (
            "total_cost_usd" in event
            or "total_cost_usd_ticks" in event
            or event.get("cost_is_partial") is True
        )
        price = _reported_cost(event) if reported else self.pending_reported_cost
        if (
            not reported
            and price is None
            and usage
            and (terminal is None or terminal == self.summed)
            and event.get("usage_is_incomplete") is not True
        ):
            price = self._price(usage)
        if usage:
            self.record_usage(
                {
                    "total_tokens": usage.prompt_tokens + usage.completion_tokens,
                    "input_tokens": usage.prompt_tokens,
                    "output_tokens": usage.completion_tokens,
                },
                price,
                cost_reported=reported,
            )
        else:
            self.record_usage(None, price, cost_reported=reported)
        self.terminal = True
        self.summed = None

    def _project_line(self, line: str) -> list[dict[str, Any]]:
        """Project one line into the steps it completes; plain text is a system step."""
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
        if kind in ("end", "error"):
            self._finish_session(event)
        if kind == "thought" and isinstance(event.get("data"), str):
            # A new model turn: like text, it closes calls still waiting for output.
            self._flush_calls(steps)
            self.pending_thought.append(event["data"])
            self.loose_thought = join_loose_parts(
                self.pending_thought, self.loose_thought + 1
            )
        elif kind == "usage":
            usage = _usage(event)
            if usage is not None:
                # A late call without a distinct ID cannot supersede a terminal.
                sid = event.get("sessionId")
                if (
                    self.terminal
                    and isinstance(sid, str)
                    and sid
                    and self.start_session(sid)
                ):
                    self.terminal = False
                    self.summed = self.settled = None
                self.summed = GrokUsage.sum([u for u in (self.summed, usage) if u])
        elif kind == "end":
            self._close_turn(steps)
        elif kind == "tool_call" and isinstance(event.get("toolCallId"), str):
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
            self._close_turn(steps)
            self._emit(steps, source="agent", message=f"Error: {event['message']}")
        elif kind in _BOOKKEEPING:
            pass
        else:
            self._close_turn(steps)
            self._emit(
                steps,
                source="agent",
                message=f"Status: Unrecognized grok event: {json.dumps(event)}",
            )
        return steps

    def snapshot(self, steps: list[dict[str, Any]]) -> Projection:
        """*steps* with the settled tokens and cost: the terminal event's when it has
        come, else the calls on top of any total a restore carried over."""
        total_tokens = self.session_tokens()
        estimated_cost = self.session_cost()
        if not self.terminal and self.settled:
            price = self._price(self.settled)
            estimated_cost = (
                None
                if price is None or self.cost_unknown or self.total_usage is not None
                else clean_cost((self.sealed_cost_usd or 0) + price)
            )
            if not self.tokens_unknown:
                total_tokens = (
                    (total_tokens or 0)
                    + self.settled.prompt_tokens
                    + self.settled.completion_tokens
                )
        return Projection(
            state=ProjectionState.SUPPORTED,
            agent={
                "name": "grok-build",
                "version": self.agent_version,
                "model_name": self.model_name,
                "extra": self.agent_extra,
            },
            steps=steps,
            total_tokens=total_tokens,
            estimated_cost_usd=estimated_cost,
        )

    def _consume_plain(self, line: str, steps: list[dict[str, Any]]) -> None:
        """Close the turn and show a plain-text line as a system step (tracing as
        Status)."""
        self._flush_text(steps)
        self._close_turn(steps)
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
            self._take_thought(),
        )

    def _flush_text(self, steps: list[dict[str, Any]]) -> None:
        """Emit the joined text deltas as one agent step, if any, and reset them."""
        if not self.pending_text:
            return
        message = "".join(self.pending_text)
        self.pending_text.clear()
        self.loose_text = 0
        if message:
            self._emit(
                steps, source="agent", message=message, reasoning=self._take_thought()
            )

    def _close_turn(self, steps: list[dict[str, Any]]) -> None:
        """A status, error or end closes the model turn: open calls and any reasoning
        not yet tied to a step become steps, so nothing is left pending."""
        self._flush_calls(steps)
        self._flush_thought(steps)

    def _take_thought(self) -> str | None:
        """The joined pending reasoning, cleared; None when there is none."""
        reasoning = "".join(self.pending_thought).strip()
        self.pending_thought.clear()
        self.loose_thought = 0
        return reasoning or None

    def _flush_thought(self, steps: list[dict[str, Any]]) -> None:
        """A run ended on reasoning alone: show it as its own agent step."""
        reasoning = self._take_thought()
        if reasoning:
            self._emit(steps, source="agent", message="", reasoning=reasoning)

    def _flush_calls(self, steps: list[dict[str, Any]]) -> None:
        """Text or a new turn arrived: every outstanding call closes without output."""
        for call_id in list(self.pending_calls):
            self._flush_call(steps, call_id, None)

    def _flush_call(
        self, steps: list[dict[str, Any]], call_id: str, output: str | None
    ) -> None:
        """Emit the pending call *call_id* as one step carrying *output*."""
        call, title, reasoning = self.pending_calls.pop(call_id)
        self._emit(
            steps,
            source="agent",
            message=title,
            reasoning=reasoning,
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
        reasoning: str | None = None,
        tool_calls: list[dict[str, Any]] | None = None,
        observation: dict[str, Any] | None = None,
    ) -> None:
        """Append one ATIF step with the next step id, and its reasoning, calls and
        observation if given."""
        step: dict[str, Any] = {
            "step_id": self.next_step_id,
            "timestamp": None,
            "source": source,
            "message": message,
        }
        if reasoning:
            step["reasoning_content"] = reasoning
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


def _usage(event: dict[str, Any]) -> GrokUsage | None:
    """An event's `usage` payload as Harbor reads it; None when absent or malformed."""
    payload = event.get("usage")
    if not isinstance(payload, dict):
        return None
    try:
        return GrokUsage.model_validate(payload)
    except ValidationError:
        return None


def _reported_cost(event: dict[str, Any]) -> float | None:
    """The run cost a terminal event reports, read as Harbor reads it; None when
    partial or absent."""
    if event.get("cost_is_partial") is True:
        return None
    ticks = event.get("total_cost_usd_ticks")
    if isinstance(ticks, int) and not isinstance(ticks, bool) and ticks >= 0:
        try:
            return ticks / _USD_TICKS_PER_DOLLAR
        except OverflowError:
            return None
    return clean_cost(event.get("total_cost_usd"))

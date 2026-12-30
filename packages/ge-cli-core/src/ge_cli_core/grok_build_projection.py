"""Deterministic grok-build JSONL to live-ATIF projection (414): deltas coalesce, a call
waits for its update, tracing lines are steps, and usage is read as Harbor reads it."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ge_cli_core.codex_projection import (
    CostEstimator,
    Projection,
    ProjectionState,
    clean_cost,
    clean_int,
    estimate_cost,
    join_loose_parts,
    session_key,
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
        #: `thought` deltas: the reasoning behind the next call or text step.
        self.pending_thought: list[str] = []
        self.loose_thought = 0
        #: Outstanding calls by id, in order, each with its title and reasoning: grok
        #: may open a second call before the first one's update arrives.
        self.pending_calls: dict[str, tuple[dict[str, Any], str, str | None]] = {}
        #: Usage as Harbor reads it: the calls' running sum, then the latest `end` or
        #: `error` total and reported cost, which replace it (subagents included).
        self.summed: GrokUsage | None = None
        self.terminal: GrokUsage | None = None
        self.reported_cost: float | None = None
        self.can_estimate = True
        self.active_session_id: str | None = None
        self.completed_tokens: int | None = None
        self.completed_cost: float | None = None
        self.named_sessions: dict[str, tuple[int | None, float | None]] = {}
        self.floor_tokens: int | None = None
        self.floor_cost: float | None = None
        #: The usage as of the tailer's last commit point, which a restore resumes from.
        self.settled: tuple[Any, ...] = self._accounting()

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
            self.settled = self._accounting()
        return self.snapshot(steps)

    def feed_line(self, line: str, *, strict: bool = False) -> list[dict[str, Any]]:
        """Project one line into the steps it completes; usage settles where the tailer
        commits: past a quiet line, or before one that emits and stays open."""
        before = self._accounting()
        steps = self._project_line(line)
        if not self.has_pending:
            self.settled = self._accounting()
        elif steps:
            self.settled = before
        return steps

    def restore_totals(
        self,
        total_tokens: int | None,
        estimated_cost_usd: float | None,
        *,
        rotated: bool = False,
    ) -> None:
        """Restore durable token/cost baselines on rotation or fallback recovery."""
        clean_tokens = clean_int(total_tokens)
        clean_cost_val = clean_cost(estimated_cost_usd)
        if rotated:
            self.completed_tokens = clean_tokens
            self.completed_cost = clean_cost_val
            self.floor_tokens = None
            self.floor_cost = None
        else:
            self.floor_tokens = clean_tokens
            self.floor_cost = clean_cost_val
        self.settled = self._accounting()

    def export_usage_state(self) -> dict[str, Any]:
        """Export settled multi-session Grok state for local crash recovery."""
        s, t, rc, ce, aid, ct, cc, named, ft, fc = self.settled
        return {
            "s": s.model_dump() if s is not None else None,
            "t": t.model_dump() if t is not None else None,
            "rc": rc,
            "ce": ce,
            "aid": aid,
            "ct": ct,
            "cc": cc,
            "named": {k: [tok, usd] for k, (tok, usd) in named.items()},
            "ft": ft,
            "fc": fc,
        }

    def load_usage_state(self, raw: Mapping[str, Any]) -> bool:
        """Restore settled multi-session Grok state from local crash recovery."""
        raw_named = raw.get("named")
        if not isinstance(raw_named, Mapping):
            return False
        named: dict[str, tuple[int | None, float | None]] = {}
        for k, v in raw_named.items():
            if not isinstance(k, str) or not isinstance(v, list) or len(v) != 2:
                return False
            named[k] = (clean_int(v[0]), clean_cost(v[1]))
        try:
            self.summed = (
                GrokUsage.model_validate(raw["s"]) if raw.get("s") is not None else None
            )
            self.terminal = (
                GrokUsage.model_validate(raw["t"]) if raw.get("t") is not None else None
            )
        except ValidationError:
            return False
        aid = raw.get("aid")
        self.reported_cost = clean_cost(raw.get("rc"))
        self.can_estimate = bool(raw.get("ce", True))
        self.active_session_id = aid if isinstance(aid, str) and aid else None
        self.completed_tokens, self.completed_cost = (
            clean_int(raw.get("ct")),
            clean_cost(raw.get("cc")),
        )
        self.named_sessions = named
        self.floor_tokens, self.floor_cost = (
            clean_int(raw.get("ft")),
            clean_cost(raw.get("fc")),
        )
        self.settled = self._accounting()
        return True

    def _accounting(self) -> tuple[Any, ...]:
        """The usage state now: completed, named, and active sessions plus floors."""
        return (
            self.summed,
            self.terminal,
            self.reported_cost,
            self.can_estimate,
            self.active_session_id,
            self.completed_tokens,
            self.completed_cost,
            dict(self.named_sessions),
            self.floor_tokens,
            self.floor_cost,
        )

    def _active_cost(
        self,
        summed: GrokUsage | None,
        terminal: GrokUsage | None,
        reported_cost: float | None,
        can_estimate: bool,
        *,
        carried: int | None,
    ) -> float | None:
        """Compute the active session's reported or estimated USD cost."""
        if reported_cost is not None:
            return reported_cost
        usage = terminal or summed
        if (
            usage is not None
            and carried is None
            and can_estimate
            and (terminal is None or summed == terminal)
        ):
            return estimate_cost(
                self._estimate_cost,
                self.model_name,
                {
                    "input_tokens": usage.prompt_tokens,
                    "cached_input_tokens": usage.cache_read_input_tokens,
                    "cache_write_input_tokens": usage.cache_creation_input_tokens,
                    "output_tokens": usage.completion_tokens,
                    "total_tokens": usage.prompt_tokens + usage.completion_tokens,
                },
            )
        return None

    @staticmethod
    def _merge_named(
        prev: tuple[int | None, float | None], tokens: int | None, cost: float | None
    ) -> tuple[int | None, float | None]:
        """Keep the monotonic max of `(tokens, cost)` for a named Grok session."""
        pt, pc = prev
        nt = tokens if tokens is not None and (pt is None or tokens >= pt) else pt
        nc = cost if cost is not None and (pc is None or cost >= pc) else pc
        return nt, nc

    def _seal_active_session(self) -> None:
        """Fold a finished active session into completed/named totals and reset it."""
        usage = self.terminal or self.summed
        tokens = (
            usage.prompt_tokens + usage.completion_tokens if usage is not None else None
        )
        cost = self._active_cost(
            self.summed,
            self.terminal,
            self.reported_cost,
            self.can_estimate,
            carried=None,
        )
        if self.active_session_id is not None:
            prev = self.named_sessions.get(self.active_session_id, (None, None))
            self.named_sessions[self.active_session_id] = self._merge_named(
                prev, tokens, cost
            )
        else:
            if tokens is not None:
                self.completed_tokens = (self.completed_tokens or 0) + tokens
            if cost is not None:
                self.completed_cost = (self.completed_cost or 0.0) + cost
        self.summed = self.terminal = None
        self.reported_cost = self.active_session_id = None
        self.can_estimate = True

    def _seal_if_ended(self) -> None:
        """Start a fresh session when new model activity arrives after `end`/`error`."""
        # Review finding (double-count after `end` -> text -> cumulative `end`) shown
        # invalid: real Grok Build writes `end` once at exit, so text after `end` is a
        # new cleared invocation whose totals must add even when larger than the first.
        if self.terminal is not None or self.reported_cost is not None:
            self._seal_active_session()

    @staticmethod
    def _pair_dropped(
        t1: int | None, c1: float | None, t2: int | None, c2: float | None
    ) -> bool:
        """True when either token or cost strictly dropped against the prior pair."""
        return (t1 is not None and t2 is not None and t1 < t2) or (
            c1 is not None and c2 is not None and c1 < c2
        )

    def _consume_terminal(self, event: dict[str, Any]) -> None:
        """Apply an `end` or `error` event, accumulating cleared sessions."""
        new_usage, new_cost = _usage(event), _reported_cost(event)
        new_can_est = not (
            event.get("usage_is_incomplete") is True
            or event.get("cost_is_partial") is True
        )
        raw_sid = event.get("sessionId") or event.get("session_id")
        new_sid = session_key(raw_sid) if isinstance(raw_sid, str) and raw_sid else None
        new_t = (
            new_usage.prompt_tokens + new_usage.completion_tokens
            if new_usage is not None
            else None
        )
        if new_t is None and new_cost is None and new_can_est:
            return
        if self.terminal is not None or self.reported_cost is not None:
            cur_t = (
                self.terminal.prompt_tokens + self.terminal.completion_tokens
                if self.terminal is not None
                else None
            )
            dropped = self._pair_dropped(new_t, new_cost, cur_t, self.reported_cost)
            if (new_sid is not None and new_sid != self.active_session_id) or (
                new_sid is None and dropped
            ):
                self._seal_active_session()
        if new_sid is not None and new_sid in self.named_sessions:
            self.named_sessions[new_sid] = self._merge_named(
                self.named_sessions[new_sid], new_t, new_cost
            )
            return
        if self.floor_tokens is not None or self.floor_cost is not None:
            if self._pair_dropped(new_t, new_cost, self.floor_tokens, self.floor_cost):
                if self.floor_tokens is not None:
                    self.completed_tokens = (
                        self.completed_tokens or 0
                    ) + self.floor_tokens
                if self.floor_cost is not None:
                    self.completed_cost = (self.completed_cost or 0.0) + self.floor_cost
            self.floor_tokens = self.floor_cost = None
        if new_sid is not None:
            self.active_session_id = new_sid
        if new_usage is not None or not new_can_est:
            self.terminal = new_usage
        if new_cost is not None or not new_can_est:
            self.reported_cost = new_cost
        self.can_estimate = new_can_est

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
            self._seal_if_ended()
            self._flush_calls(steps)
            self.pending_text.append(event["data"])
            self.loose_text = join_loose_parts(self.pending_text, self.loose_text + 1)
            return steps
        self._flush_text(steps)
        if kind in ("end", "error"):
            self._consume_terminal(event)
        if kind == "thought" and isinstance(event.get("data"), str):
            self._seal_if_ended()
            # A new model turn: like text, it closes calls still waiting for output.
            self._flush_calls(steps)
            self.pending_thought.append(event["data"])
            self.loose_thought = join_loose_parts(
                self.pending_thought, self.loose_thought + 1
            )
        elif kind == "usage":
            usage = _usage(event)
            if usage is not None:
                self.summed = GrokUsage.sum([u for u in (self.summed, usage) if u])
        elif kind == "end":
            self._close_turn(steps)
        elif kind == "tool_call" and isinstance(event.get("toolCallId"), str):
            self._seal_if_ended()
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
        """*steps* with settled tokens and cost across completed and active sessions."""
        (
            summed,
            terminal,
            reported_cost,
            can_estimate,
            _active_sid,
            completed_tokens,
            completed_cost,
            named_sessions,
            floor_tokens,
            floor_cost,
        ) = self.settled
        usage = terminal or summed
        restored = self.total_usage.get("total_tokens") if self.total_usage else None
        legacy_carried = (
            restored
            if terminal is None
            and floor_tokens is None
            and completed_tokens is None
            and isinstance(restored, int)
            and not isinstance(restored, bool)
            else None
        )
        carried = floor_tokens if terminal is None else None
        if carried is None:
            carried = legacy_carried
        active_tokens: int | None = None
        if usage is not None or carried is not None:
            active_tokens = (carried or 0) + (
                usage.prompt_tokens + usage.completion_tokens if usage else 0
            )
        token_parts = [
            value
            for value in (
                completed_tokens,
                *(tok for tok, _ in named_sessions.values()),
                active_tokens,
            )
            if value is not None
        ]
        total_tokens = sum(token_parts) if token_parts else None

        active_cost = self._active_cost(
            summed, terminal, reported_cost, can_estimate, carried=carried
        )
        if active_cost is None and terminal is None and floor_cost is not None:
            active_cost = floor_cost
        cost_parts = [
            value
            for value in (
                completed_cost,
                *(c for _, c in named_sessions.values()),
                active_cost,
            )
            if value is not None
        ]
        estimated_cost = sum(cost_parts) if cost_parts else None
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
        return ticks / _USD_TICKS_PER_DOLLAR
    cost = clean_cost(event.get("total_cost_usd"))
    return cost

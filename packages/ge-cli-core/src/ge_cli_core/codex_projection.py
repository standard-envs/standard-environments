"""Deterministic Codex JSONL to live-ATIF preview projection."""

from __future__ import annotations

import hashlib
import json
import logging
import math
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

from ge_cli_core.live_models import LiveStreamState

logger = logging.getLogger(__name__)

ProjectionState = LiveStreamState
CostEstimator = Callable[[str | None, dict[str, Any]], float | None]

COST_TOKEN_FIELDS = (
    "input_tokens",
    "output_tokens",
    "cache_write_input_tokens",
    "cached_input_tokens",
    "cache_write_1h_input_tokens",
)

#: Deltas joined into one string at a time: 25 MB of 8-character deltas measured
#: 172 MiB held separately (worker RSS +359 MiB) and 24 MiB joined.
PENDING_JOIN_PARTS = 4096

#: Marks a placeholder result for a call whose tool result never arrived.
MISSING_RESULT_KEY = "tool_result_missing"

#: Content block types carrying plain text in Codex tool outputs (matching Harbor).
_TEXT_PART_TYPES = frozenset({"text", "input_text"})


def _tool_output_text(output: Any) -> str | None:
    """Join a non-empty list of text tool-output parts with newlines, else None."""
    if (
        isinstance(output, list)
        and output
        and all(
            isinstance(block, dict)
            and _rollout_type(block) in _TEXT_PART_TYPES
            and isinstance(block.get("text"), str)
            for block in output
        )
    ):
        return "\n".join(block["text"] for block in output)
    return None


def estimate_cost(
    estimator: CostEstimator | None, model_name: str | None, usage: dict[str, Any]
) -> float | None:
    """The estimator's price for *usage*, or None when there is none or it fails or
    returns anything but a finite, non-negative number."""
    if estimator is None:
        return None
    try:
        candidate = estimator(model_name, usage)
    except Exception:
        logger.debug("unable to estimate live cost", exc_info=True)
        return None
    return clean_cost(candidate)


def clean_cost(candidate: Any) -> float | None:
    """Accept finite nonnegative dollar amounts, including zero."""
    if isinstance(candidate, bool) or not isinstance(candidate, (int, float)):
        return None
    try:
        return float(candidate) if candidate >= 0 and math.isfinite(candidate) else None
    except OverflowError:
        return None


def session_digest(key: Any) -> str | None:
    """Hash a session's native ID, or None when the record names none."""
    if not isinstance(key, str) or not key:
        return None
    return hashlib.sha256(key.encode("utf-8", "surrogatepass")).hexdigest()


def join_loose_parts(parts: list[str], loose: int, separator: str = "") -> int:
    """Join the last *loose* pieces of *parts* with *separator* once PENDING_JOIN_PARTS
    have arrived; returns how many pieces stay loose."""
    if loose < PENDING_JOIN_PARTS:
        return loose
    parts[-loose:] = [separator.join(parts[-loose:])]
    return 0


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


LIVE_PAUSED = "live view paused; full text when the run ends"


class TailLimitError(ValueError):
    """A native stream cannot be followed live; its full text appears at the end."""


class MalformedRolloutRecord(TailLimitError):
    """The rollout record itself cannot be decoded or projected."""


def _rollout_type(item: dict[str, Any]) -> Any:
    """Reject unhashable response and content types before a set lookup."""
    kind = item.get("type")
    if isinstance(kind, (dict, list)):
        raise MalformedRolloutRecord("invalid native response type")
    return kind


class NativeProjector:
    """Native projectors wait for an explicit boundary before flushing."""

    def flush_idle(self) -> list[dict[str, Any]]:
        """Keep the unfinished turn until the agent closes it."""
        return []


class SessionUsageAccumulator(NativeProjector):
    """Keep a sealed prefix and one active session."""

    token_fields: tuple[str, ...] = ("total_tokens",)

    def __init__(self, estimator: CostEstimator | None) -> None:
        """Start without a usage sample or price."""
        self._estimate_cost = estimator
        self.model_name: str | None = None
        self.sealed_tokens: int | None = None
        self.tokens_unknown = False
        self.sealed_cost_usd: float | None = None
        self.cost_unknown = False
        self.active_id: str | None = None
        self.active_incomplete = False
        self.total_usage: dict[str, Any] | None = None
        self.active_cost_usd: float | None = None
        self.active_model_name: str | None = None
        self.legacy_tokens: int | None = None

    def start_session(self, key: Any) -> bool:
        """Seal usage and return true on a new identity or anonymous start."""
        digest = session_digest(key)
        if digest is not None and digest == self.active_id:
            return False
        self.seal_usage()
        self.active_id = digest
        return True

    def seal_usage(self) -> None:
        """Add completed usage to the running totals and reset the counters."""
        if (
            self.total_usage is not None
            or self.active_cost_usd is not None
            or self.active_incomplete
        ):
            self.sealed_cost_usd = self.session_cost()
            self.sealed_tokens = self.session_tokens()
            self.tokens_unknown = self.sealed_tokens is None
            self.cost_unknown = self.sealed_cost_usd is None
        self.active_incomplete = False
        self.total_usage = None
        self.active_model_name = None
        self.active_cost_usd = None
        self.legacy_tokens = None

    @property
    def pending_reported_cost(self) -> float | None:
        """The active named session's reported price before its first count."""
        if self.active_id is not None and self.total_usage is None:
            return self.active_cost_usd
        return None

    def record_usage(
        self, usage: Any, cost: Any = None, *, cost_reported: bool = False
    ) -> None:
        """Merge cumulative counters, recognizing a reset without an explicit ID."""
        sample = self._counters(usage)
        price = clean_cost(cost)
        if not sample and price is None and not cost_reported:
            return
        old = self.total_usage or {}
        drops = any(v < old.get(k, 0) for k, v in sample.items())
        if drops and self.active_id is None:
            self.start_session(None)
            old = {}
            drops = False
        growing = any(v > old.get(k, 0) for k, v in sample.items())
        if sample:
            self.total_usage = old | {
                k: max(v, old.get(k, 0)) for k, v in sample.items()
            }
        if growing or sample == self.total_usage:
            self.active_incomplete = sample != self.total_usage
            self.active_model_name = self.model_name
            self.legacy_tokens = None
        if (cost_reported or growing or not old) and price is None:
            self.active_cost_usd = None
            # Retracting a cost-only report still leaves a gap in both totals.
            if self.total_usage is None:
                self.active_incomplete = True
        if price is not None and not drops:
            self.active_cost_usd = max(self.active_cost_usd or 0, price)

    def _counters(self, usage: Any) -> dict[str, int]:
        """Retain the native counters used for comparison and pricing."""
        if not isinstance(usage, dict):
            return {}
        return {
            k: usage[k]
            for k in (*COST_TOKEN_FIELDS, *self.token_fields, "total_tokens")
            if type(usage.get(k)) is int and usage[k] >= 0
        }

    def session_tokens(self) -> int | None:
        """Keep the total unknown if a priced session lacks a token count."""
        if self.tokens_unknown:
            return None
        active = self.total_usage or {}
        counts = [active[k] for k in self.token_fields if k in active]
        count = sum(counts) if counts else active.get("total_tokens")
        if count is None:
            if self.active_cost_usd is not None or self.active_incomplete:
                return None
            return self.sealed_tokens
        return (self.sealed_tokens or 0) + count

    def session_cost(self) -> float | None:
        """Return the combined price when each session has one."""
        if self.cost_unknown:
            return None
        price = self.active_cost_usd
        if (
            self.legacy_tokens is not None
            and self.session_tokens() != self.legacy_tokens
        ):
            price = None
        if self.active_incomplete and price is None:
            return None
        if self.total_usage is not None and price is None:
            price = estimate_cost(
                self._estimate_cost,
                self.active_model_name or self.model_name,
                dict(self.total_usage),
            )
            if price is None:
                return None
        if price is None:
            return self.sealed_cost_usd
        return clean_cost((self.sealed_cost_usd or 0) + price)

    def export_state(self) -> dict[str, Any]:
        """Save the current counter baseline and completed sessions' totals."""
        return dict(
            model_name=self.model_name,
            sealed_tokens=self.sealed_tokens,
            tokens_unknown=self.tokens_unknown,
            sealed_cost_usd=self.sealed_cost_usd,
            cost_unknown=self.cost_unknown,
            active_id=self.active_id,
            active_incomplete=self.active_incomplete,
            active_usage=self.total_usage,
            active_model_name=self.active_model_name,
            active_cost_usd=self.active_cost_usd,
            legacy_tokens=self.legacy_tokens,
        )

    def restore_state(self, state: dict[str, Any], *, rotated: bool = False) -> None:
        """Resume a checkpoint or a legacy batch containing flat totals."""
        self.model_name = state.get("model_name")
        self.sealed_tokens = state.get("sealed_tokens")
        self.tokens_unknown = state.get("tokens_unknown", False)
        self.sealed_cost_usd = state.get("sealed_cost_usd")
        self.cost_unknown = state.get("cost_unknown", False)
        self.active_id = state.get("active_id")
        self.active_model_name = state.get("active_model_name")
        self.active_cost_usd = state.get(
            "active_cost_usd", state.get("estimated_cost_usd")
        )
        self.active_incomplete = state.get("active_incomplete", False)
        self.total_usage = self._counters(state.get("active_usage")) or None
        self.legacy_tokens = state.get("legacy_tokens", state.get("total_tokens"))
        if self.legacy_tokens is not None:
            self.total_usage = {"total_tokens": self.legacy_tokens}
        # A flat count cannot serve as a baseline for separate input/output buckets.
        if rotated or (
            "total_tokens" in state and "total_tokens" not in self.token_fields
        ):
            self.start_session(None)


class IncrementalCodexProjector(SessionUsageAccumulator):
    """Incremental state machine matching Harbor's Codex grouping semantics."""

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
        super().__init__(estimate_cost)
        self.agent_version = "unknown"
        self.agent_extra: dict[str, Any] = {}
        self.pending_parts: list[str] = []
        self.loose_parts = 0  # messages since `pending_parts` was last joined
        self.pending_timestamp: str | None = None
        self.pending_tool_calls: list[dict[str, Any]] = []
        self.pending_call_by_id: dict[str, dict[str, Any]] = {}  # first call per id
        self.pending_tool_results: dict[str, str] = {}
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
        try:
            event = json.loads(line)
        except (ValueError, RecursionError) as exc:
            if strict:
                raise MalformedRolloutRecord(
                    "native log contains malformed JSON"
                ) from exc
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
        return steps

    def snapshot(self, steps: list[dict[str, Any]]) -> Projection:
        """Combine completed steps with usage across the rollout sessions."""
        return Projection(
            state=ProjectionState.SUPPORTED,
            agent={
                "name": "codex",
                "version": self.agent_version,
                "model_name": self.model_name,
                "extra": self.agent_extra,
            },
            steps=steps,
            total_tokens=self.session_tokens(),
            estimated_cost_usd=self.session_cost(),
        )

    def _consume_session_meta(self, payload: dict[str, Any]) -> None:
        """Read the session boundary and CLI metadata."""
        # Codex rewinds start a new file (trace-data.md). Within one file a
        # repeated ID may replay lower counters and must not count them twice.
        self.start_session(payload.get("id"))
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
        """Record cumulative usage and close completed turns."""
        kind = payload.get("type")
        if kind == "token_count":
            info = payload.get("info")
            if isinstance(info, dict):
                usage = info.get("total_token_usage")
                if isinstance(usage, dict):
                    self.record_usage(usage)
            if self.saw_model_output:
                self._flush_pending(steps)
        elif kind == "task_complete":
            self._flush_pending(steps)
        elif kind == "mcp_tool_call_end":
            completed = self._matched_mcp_result(payload)
            if completed is not None:
                call_id, content = completed
                self.pending_tool_results[call_id] = "\n".join(content)
                self.saw_model_output = True

    def _consume_response(
        self,
        payload: dict[str, Any],
        timestamp: Any,
        steps: list[dict[str, Any]],
    ) -> None:
        kind = _rollout_type(payload)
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
            if kind in {"function_call", "custom_tool_call"}:
                self._consume_tool_call(payload)
            elif kind in {"function_call_output", "custom_tool_call_output"}:
                self._consume_tool_result(payload)
            if self.pending_timestamp is None and isinstance(timestamp, str):
                self.pending_timestamp = timestamp
            self.saw_model_output = True

    def _consume_tool_call(self, payload: dict[str, Any]) -> None:
        """Hold a function call as pending, its arguments parsed when they arrive as
        JSON text."""
        call_id = payload.get("call_id")
        name = payload.get("name")
        if not isinstance(call_id, str) or not isinstance(name, str):
            return
        raw_arguments = payload.get("arguments", payload.get("input", {}))
        if isinstance(raw_arguments, str):
            try:
                parsed = json.loads(raw_arguments)
            except json.JSONDecodeError:
                arguments = {"raw_arguments": raw_arguments}
            else:
                arguments = parsed if isinstance(parsed, dict) else {}
        else:
            arguments = raw_arguments if isinstance(raw_arguments, dict) else {}
        call = {"tool_call_id": call_id, "function_name": name, "arguments": arguments}
        self.pending_tool_calls.append(call)
        self.pending_call_by_id.setdefault(call_id, call)

    def _consume_tool_result(self, payload: dict[str, Any]) -> None:
        """Store a tool result verbatim, as joined text for text-only lists, or JSON."""
        call_id = payload.get("call_id")
        output = payload.get("output")
        if not isinstance(call_id, str):
            return
        if isinstance(output, str):
            self.pending_tool_results[call_id] = output
        elif (joined := _tool_output_text(output)) is not None:
            self.pending_tool_results[call_id] = joined
        elif output is not None:
            self.pending_tool_results[call_id] = json.dumps(output, ensure_ascii=False)

    def _matched_mcp_result(
        self, payload: dict[str, Any]
    ) -> tuple[str, list[str]] | None:
        """The call id and text blocks of a well-formed MCP result for a pending call
        of the same tool, else None."""
        call_id = payload.get("call_id")
        invocation = payload.get("invocation")
        duration = payload.get("duration")
        result = payload.get("result")
        if (
            not isinstance(call_id, str)
            or not call_id
            or not isinstance(invocation, dict)
            or not isinstance(invocation.get("server"), str)
            or not invocation["server"]
            or not isinstance(invocation.get("tool"), str)
            or not invocation["tool"]
            or not isinstance(invocation.get("arguments"), dict)
            or not isinstance(duration, dict)
            or not self._is_non_negative_int(duration.get("secs"))
            or not self._is_non_negative_int(duration.get("nanos"))
            or not self._is_captured_mcp_result(result)
        ):
            return None
        pending_call = self.pending_call_by_id.get(call_id)
        if pending_call is None or pending_call["function_name"] != invocation["tool"]:
            return None
        assert isinstance(result, dict)
        return call_id, [block["text"] for block in result["Ok"]["content"]]

    @staticmethod
    def _is_non_negative_int(value: Any) -> bool:
        return isinstance(value, int) and not isinstance(value, bool) and value >= 0

    @staticmethod
    def _is_captured_mcp_result(result: Any) -> bool:
        """Whether *result* is an `Ok` MCP completion whose content is all text
        blocks."""
        if not isinstance(result, dict) or set(result) != {"Ok"}:
            return False
        completed = result["Ok"]
        if not isinstance(completed, dict) or not isinstance(
            completed.get("isError"), bool
        ):
            return False
        content = completed.get("content")
        return isinstance(content, list) and all(
            isinstance(block, dict)
            and block.get("type") == "text"
            and isinstance(block.get("text"), str)
            for block in content
        )

    def _add_pending(self, text: str, timestamp: Any) -> None:
        """Add one assistant message to the turn, joining batches with a blank line."""
        if text:  # the step joins only non-empty messages
            self.pending_parts.append(text)
            self.loose_parts = join_loose_parts(
                self.pending_parts, self.loose_parts + 1, "\n\n"
            )
        if isinstance(timestamp, str):
            self.pending_timestamp = timestamp

    def _flush_pending(self, steps: list[dict[str, Any]]) -> None:
        """Emit the pending turn as one agent step with its calls and results, then
        reset."""
        if self.saw_model_output:
            observations: list[dict[str, Any]] = []
            for call in self.pending_tool_calls:
                call_id = call["tool_call_id"]
                if call_id in self.pending_tool_results:
                    observations.append(
                        {
                            "source_call_id": call_id,
                            "content": self.pending_tool_results[call_id],
                        }
                    )
                else:
                    observations.append(
                        {
                            "source_call_id": call_id,
                            "content": "[no output recorded]",
                            "extra": {MISSING_RESULT_KEY: True},
                        }
                    )
            self._emit(
                steps,
                source="agent",
                timestamp=self.pending_timestamp,
                message="\n\n".join(part for part in self.pending_parts if part),
                tool_calls=list(self.pending_tool_calls),
                observation={"results": observations} if observations else None,
            )
        self.pending_parts.clear()
        self.loose_parts = 0
        self.pending_tool_calls.clear()
        self.pending_call_by_id.clear()
        self.pending_tool_results.clear()
        self.pending_timestamp = None
        self.saw_model_output = False

    def _emit(
        self,
        steps: list[dict[str, Any]],
        *,
        source: str,
        timestamp: Any,
        message: str,
        tool_calls: list[dict[str, Any]] | None = None,
        observation: dict[str, Any] | None = None,
    ) -> None:
        step: dict[str, Any] = {
            "step_id": self.next_step_id,
            "timestamp": timestamp if isinstance(timestamp, str) else None,
            "source": source,
            "message": message,
        }
        if tool_calls:
            step["tool_calls"] = tool_calls
        if observation is not None:
            step["observation"] = observation
        steps.append(step)
        self.next_step_id += 1


_PROJECTORS: dict[str, type[CodexProjector]] = {"codex": CodexProjector}


def projector_for(
    agent_name: str, *, estimate_cost: CostEstimator | None = None
) -> Projector | None:
    factory = _PROJECTORS.get(agent_name)
    return factory(estimate_cost=estimate_cost) if factory is not None else None

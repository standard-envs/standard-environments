"""Deterministic Codex JSONL to live-ATIF preview projection."""

from __future__ import annotations

import hashlib
import json
import logging
import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol

from ge_cli_core.live_models import LiveStreamState

logger = logging.getLogger(__name__)

ProjectionState = LiveStreamState
CostEstimator = Callable[[str | None, dict[str, Any]], float | None]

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
            and block.get("type") in _TEXT_PART_TYPES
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
    if (
        isinstance(candidate, (int, float))
        and not isinstance(candidate, bool)
        and candidate >= 0
        and math.isfinite(candidate)
    ):
        return float(candidate)
    return None


def clean_int(value: Any) -> int | None:
    """Return a non-negative integer count, excluding bools."""
    return value if type(value) is int and value >= 0 else None


def clean_cost(value: Any) -> float | None:
    """Return a finite non-negative float cost, excluding bools and overflow."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        candidate = float(value)
    except OverflowError:
        return None
    return candidate if candidate >= 0 and math.isfinite(candidate) else None


def session_key(session_id: str) -> str:
    """Hash a session id to a fixed 64-byte key to prevent key amplification."""
    return hashlib.sha256(session_id.encode("utf-8")).hexdigest()


def _clean_usage_dict(usage: Mapping[str, Any] | None) -> dict[str, int]:
    """Copy non-negative integer token fields from a raw usage mapping."""
    if not isinstance(usage, Mapping):
        return {}
    return {
        key: value
        for key, value in usage.items()
        if isinstance(key, str) and type(value) is int and value >= 0
    }


def _merge_usage_dicts(usages: list[dict[str, int]]) -> dict[str, int]:
    """Sum numeric token fields across independent usage mappings."""
    merged: dict[str, int] = {}
    for usage in usages:
        for key, value in usage.items():
            merged[key] = merged.get(key, 0) + value
    return merged


@dataclass(slots=True)
class _SessionTotals:
    """Cumulative token usage, total count, and cost for one session."""

    usage: dict[str, int] = field(default_factory=dict)
    tokens: int | None = None
    cost_usd: float | None = None
    model_name: str | None = None


class SessionUsageAccumulator:
    """Accumulate cumulative per-session totals across cleared sessions."""

    def __init__(self) -> None:
        """Start with empty sealed, named, and anonymous session totals."""
        self.sealed_usage: dict[str, int] = {}
        self.sealed_tokens: int | None = None
        self.sealed_cost_usd: float | None = None
        self.named: dict[str, _SessionTotals] = {}
        self.active_id: str | None = None
        self.replayed_id = False
        self.anon: _SessionTotals | None = None
        self.floor_tokens: int | None = None
        self.floor_cost_usd: float | None = None

    def _seal_anon(
        self,
        *,
        estimator: CostEstimator | None = None,
        fallback_model: str | None = None,
    ) -> None:
        """Fold any active anonymous session into the sealed prior-session baseline."""
        entry = self.anon
        if entry is None:
            return
        if entry.usage:
            self.sealed_usage = _merge_usage_dicts([self.sealed_usage, entry.usage])
        if entry.tokens is not None:
            self.sealed_tokens = (self.sealed_tokens or 0) + entry.tokens
        cost = entry.cost_usd
        if cost is None and estimator is not None and entry.usage:
            cost = estimate_cost(
                estimator, entry.model_name or fallback_model, dict(entry.usage)
            )
        if cost is not None:
            self.sealed_cost_usd = (self.sealed_cost_usd or 0.0) + cost
        self.anon = None

    def _seal_floor(self) -> None:
        """Promote a same-file restored floor into the sealed baseline."""
        if self.floor_tokens is not None:
            self.sealed_tokens = (self.sealed_tokens or 0) + self.floor_tokens
        if self.floor_cost_usd is not None:
            self.sealed_cost_usd = (self.sealed_cost_usd or 0.0) + self.floor_cost_usd
        self.floor_tokens = self.floor_cost_usd = None

    def _consume_floor(
        self, tokens: int | None, cost: float | None, *, has_estimator: bool = False
    ) -> None:
        """Either supersede or seal a same-file restored floor on new usage."""
        if self.floor_tokens is None and self.floor_cost_usd is None:
            return
        t_drop = (
            tokens is not None
            and self.floor_tokens is not None
            and tokens < self.floor_tokens
        )
        c_drop = (
            cost is not None
            and self.floor_cost_usd is not None
            and cost < self.floor_cost_usd
        )
        if t_drop or c_drop:
            self._seal_floor()
        else:
            if tokens is not None:
                self.floor_tokens = None
                if has_estimator:
                    self.floor_cost_usd = None
            if cost is not None:
                self.floor_cost_usd = None

    def start_session(
        self,
        session_id: str | None = None,
        *,
        estimator: CostEstimator | None = None,
        fallback_model: str | None = None,
    ) -> None:
        """Mark an explicit session start (init, session_meta, thread.started)."""
        self._seal_anon(estimator=estimator, fallback_model=fallback_model)
        self._seal_floor()
        if isinstance(session_id, str) and session_id:
            key = session_key(session_id)
            self.replayed_id = key in self.named
            self.named.setdefault(key, _SessionTotals())
            self.active_id = key
            return
        self.active_id = None
        self.replayed_id = False

    def record(
        self,
        usage: Mapping[str, Any] | None,
        *,
        total_tokens: int | None,
        cost_usd: Any = None,
        session_id: str | None = None,
        model_name: str | None = None,
        estimator: CostEstimator | None = None,
        fallback_model: str | None = None,
    ) -> None:
        """Record one cumulative usage/cost snapshot for the current or named
        session."""
        clean_usage = _clean_usage_dict(usage)
        clean_tokens = clean_int(total_tokens)
        clean_cost_val = clean_cost(cost_usd)
        if clean_tokens is None and clean_cost_val is None and not clean_usage:
            return
        has_estimator = estimator is not None
        explicit_id = (
            session_key(session_id)
            if isinstance(session_id, str) and session_id
            else None
        )
        if explicit_id is not None:
            self._seal_anon(estimator=estimator, fallback_model=fallback_model)
            self._consume_floor(
                clean_tokens, clean_cost_val, has_estimator=has_estimator
            )
            self.active_id = explicit_id
            self.replayed_id = False
            entry = self.named.setdefault(explicit_id, _SessionTotals())
            self._update_monotonic(
                entry, clean_usage, clean_tokens, clean_cost_val, model_name
            )
            return
        if self.active_id is not None:
            self._consume_floor(
                clean_tokens, clean_cost_val, has_estimator=has_estimator
            )
            entry = self.named[self.active_id]
            dropped = self._dropped(entry, clean_tokens, clean_cost_val)
            if dropped and not self.replayed_id:
                self.active_id = None
                self.anon = _SessionTotals()
                self._update_entry(
                    self.anon, clean_usage, clean_tokens, clean_cost_val, model_name
                )
                return
            self._update_monotonic(
                entry, clean_usage, clean_tokens, clean_cost_val, model_name
            )
            return
        self._consume_floor(clean_tokens, clean_cost_val, has_estimator=has_estimator)
        if self.anon is not None and self._dropped(
            self.anon, clean_tokens, clean_cost_val
        ):
            self._seal_anon(estimator=estimator, fallback_model=fallback_model)
        if self.anon is None:
            self.anon = _SessionTotals()
        self._update_entry(
            self.anon, clean_usage, clean_tokens, clean_cost_val, model_name
        )

    def restore(
        self,
        total_tokens: int | None,
        estimated_cost_usd: float | None,
        *,
        rotated: bool,
    ) -> None:
        """Seed baseline totals from a durable batch on rotation or fallback restore."""
        clean_tokens = clean_int(total_tokens)
        clean_cost_val = clean_cost(estimated_cost_usd)
        if rotated:
            if clean_tokens is not None:
                self.sealed_tokens = clean_tokens
            if clean_cost_val is not None:
                self.sealed_cost_usd = clean_cost_val
            return
        self.floor_tokens = clean_tokens
        self.floor_cost_usd = clean_cost_val

    def export_state(self) -> dict[str, Any]:
        """Serialize exact session-level totals for local crash-recovery restore."""
        a = self.anon
        return {
            "st": self.sealed_tokens,
            "sc": self.sealed_cost_usd,
            "su": self.sealed_usage,
            "named": {
                k: [v.tokens, v.cost_usd, v.model_name, v.usage]
                for k, v in self.named.items()
            },
            "aid": self.active_id,
            "rep": self.replayed_id,
            "anon": [a.tokens, a.cost_usd, a.model_name, a.usage] if a else None,
            "ft": self.floor_tokens,
            "fc": self.floor_cost_usd,
        }

    def load_state(self, raw: Mapping[str, Any]) -> bool:
        """Restore exact session-level totals from a local usage-state snapshot."""

        def unpack(v: Any) -> _SessionTotals | None:
            if not isinstance(v, list) or len(v) != 4:
                return None
            model = v[2] if isinstance(v[2], str) and v[2] else None
            return _SessionTotals(
                _clean_usage_dict(v[3]), clean_int(v[0]), clean_cost(v[1]), model
            )

        raw_named = raw.get("named")
        if not isinstance(raw_named, Mapping):
            return False
        named: dict[str, _SessionTotals] = {}
        for k, v in raw_named.items():
            if not isinstance(k, str) or not k or (e := unpack(v)) is None:
                return False
            named[k] = e
        raw_anon = raw.get("anon")
        anon = None if raw_anon is None else unpack(raw_anon)
        aid = raw.get("aid")
        if (raw_anon is not None and anon is None) or (
            aid is not None and (not isinstance(aid, str) or aid not in named)
        ):
            return False
        self.sealed_tokens, self.sealed_cost_usd = (
            clean_int(raw.get("st")),
            clean_cost(raw.get("sc")),
        )
        self.sealed_usage = _clean_usage_dict(raw.get("su"))
        self.named, self.active_id, self.replayed_id = named, aid, bool(raw.get("rep"))
        self.anon = anon
        self.floor_tokens, self.floor_cost_usd = (
            clean_int(raw.get("ft")),
            clean_cost(raw.get("fc")),
        )
        return True

    def total_tokens(self) -> int | None:
        """Accumulated token count across sealed, restored, named, and active
        sessions."""
        parts = [
            value
            for value in (
                self.sealed_tokens,
                self.floor_tokens,
                *(entry.tokens for entry in self.named.values()),
                self.anon.tokens if self.anon is not None else None,
            )
            if value is not None
        ]
        return sum(parts) if parts else None

    def total_cost_usd(
        self,
        *,
        estimator: CostEstimator | None = None,
        fallback_model: str | None = None,
    ) -> float | None:
        """Accumulated USD cost across all sessions, estimating per session when
        needed."""
        parts: list[float] = []
        if self.sealed_cost_usd is not None:
            parts.append(self.sealed_cost_usd)
        if self.floor_cost_usd is not None:
            parts.append(self.floor_cost_usd)
        entries = list(self.named.values())
        if self.anon is not None:
            entries.append(self.anon)
        for entry in entries:
            cost = entry.cost_usd
            if cost is None and estimator is not None and entry.usage:
                cost = estimate_cost(
                    estimator, entry.model_name or fallback_model, dict(entry.usage)
                )
            if cost is not None:
                parts.append(cost)
        return sum(parts) if parts else None

    def aggregate_usage(self) -> dict[str, int] | None:
        """Summed usage dictionary across all sessions, or None when empty."""
        usages = [
            u
            for u in (
                self.sealed_usage,
                *(entry.usage for entry in self.named.values()),
                self.anon.usage if self.anon is not None else {},
            )
            if u
        ]
        if usages:
            return _merge_usage_dicts(usages)
        tokens = self.total_tokens()
        return {"total_tokens": tokens} if tokens is not None else None

    @staticmethod
    def _dropped(entry: _SessionTotals, tokens: int | None, cost: float | None) -> bool:
        """True when a cumulative counter strictly decreased."""
        return (
            tokens is not None and entry.tokens is not None and tokens < entry.tokens
        ) or (cost is not None and entry.cost_usd is not None and cost < entry.cost_usd)

    @staticmethod
    def _update_entry(
        entry: _SessionTotals,
        usage: dict[str, int],
        tokens: int | None,
        cost: float | None,
        model_name: str | None,
    ) -> None:
        """Replace *entry* fields with the latest non-empty values."""
        if usage:
            entry.usage = usage
        if tokens is not None:
            entry.tokens = tokens
        if cost is not None:
            entry.cost_usd = cost
        if model_name:
            entry.model_name = model_name

    @staticmethod
    def _update_monotonic(
        entry: _SessionTotals,
        usage: dict[str, int],
        tokens: int | None,
        cost: float | None,
        model_name: str | None,
    ) -> None:
        """Update *entry* without letting an out-of-order lower snapshot regress it."""
        if tokens is not None and (entry.tokens is None or tokens >= entry.tokens):
            entry.tokens = tokens
            if usage:
                entry.usage = usage
        elif tokens is None and usage and entry.tokens is None:
            entry.usage = usage
        if cost is not None and (entry.cost_usd is None or cost >= entry.cost_usd):
            entry.cost_usd = cost
        if model_name:
            entry.model_name = model_name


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


class IncrementalCodexProjector:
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
        self._estimate_cost = estimate_cost
        self.model_name: str | None = None
        self.agent_version = "unknown"
        self.agent_extra: dict[str, Any] = {}
        self.total_usage: dict[str, Any] | None = None
        self._usage = SessionUsageAccumulator()
        self._last_aggregate_usage: dict[str, Any] | None = None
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
        return steps

    def restore_totals(
        self,
        total_tokens: int | None,
        estimated_cost_usd: float | None,
        *,
        rotated: bool = False,
    ) -> None:
        """Restore durable token/cost baselines on rotation or fallback recovery."""
        self._usage.restore(total_tokens, estimated_cost_usd, rotated=rotated)
        agg = self._usage.aggregate_usage()
        self.total_usage = dict(agg) if agg is not None else None
        self._last_aggregate_usage = dict(agg) if agg is not None else None

    def export_usage_state(self) -> dict[str, Any]:
        """Export exact session-level accumulator state for local crash recovery."""
        return self._usage.export_state()

    def load_usage_state(self, state: Mapping[str, Any]) -> bool:
        """Load exact session-level accumulator state from local crash recovery."""
        if not self._usage.load_state(state):
            return False
        agg = self._usage.aggregate_usage()
        self.total_usage = dict(agg) if agg is not None else None
        self._last_aggregate_usage = dict(agg) if agg is not None else None
        return True

    def snapshot(self, steps: list[dict[str, Any]]) -> Projection:
        """Return *steps* with accumulated Codex tokens and estimated USD cost."""
        if self.total_usage != self._last_aggregate_usage:
            total_tokens = None
            estimated_cost = None
            if self.total_usage is not None:
                value = self.total_usage.get("total_tokens")
                total_tokens = (
                    value
                    if isinstance(value, int) and not isinstance(value, bool)
                    else None
                )
                estimated_cost = estimate_cost(
                    self._estimate_cost, self.model_name, dict(self.total_usage)
                )
        else:
            total_tokens = self._usage.total_tokens()
            estimated_cost = self._usage.total_cost_usd(
                estimator=self._estimate_cost, fallback_model=self.model_name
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
            total_tokens=total_tokens,
            estimated_cost_usd=estimated_cost,
        )

    def _consume_session_meta(self, payload: dict[str, Any]) -> None:
        """Start a new Codex session and record its version and metadata."""
        session_id = payload.get("id")
        self._usage.start_session(
            session_id if isinstance(session_id, str) and session_id else None,
            estimator=self._estimate_cost,
            fallback_model=self.model_name,
        )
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
        """Fold one Codex event_msg (token_count, task_complete, or MCP result)."""
        kind = payload.get("type")
        if kind == "token_count":
            info = payload.get("info")
            if isinstance(info, dict):
                usage = info.get("total_token_usage")
                if isinstance(usage, dict):
                    raw_total = clean_int(usage.get("total_tokens"))
                    if raw_total is None:
                        inp = clean_int(usage.get("input_tokens"))
                        out = clean_int(usage.get("output_tokens"))
                        if inp is not None or out is not None:
                            raw_total = (inp or 0) + (out or 0)
                    self._usage.record(
                        usage,
                        total_tokens=raw_total,
                        model_name=self.model_name,
                        estimator=self._estimate_cost,
                        fallback_model=self.model_name,
                    )
                    agg = self._usage.aggregate_usage()
                    self.total_usage = dict(agg) if agg is not None else None
                    self._last_aggregate_usage = dict(agg) if agg is not None else None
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

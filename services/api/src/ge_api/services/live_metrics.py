"""The running metrics of a live agent session: what each batch adds to
`trace_sessions.metrics`, and the figures read from the totals (STA-1936)."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from ge_api.services.trace_metrics import measurement, step_token_extra
from ge_api.services.trace_outline import mapping, objects
from ge_api.services.trace_tool_metrics import tool_errors
from ge_core.harbor.trajectory_metrics import metric_number

#: CLIs whose session reader flags each failed result, so an unflagged one succeeded.
#: Codex's log says neither, so its results count only once its reader sends the flag.
_FLAGS_FAILURES = frozenset({"claude-code", "antigravity", "pi", "grok"})
_FAILED = "tool_result_is_error"
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MILLISECOND = timedelta(milliseconds=1)


@dataclass(frozen=True, slots=True)
class _Usage:
    """The tokens of a model call; `prompt` includes the cached and written ones."""

    prompt: int
    cached: int
    output: int
    #: None when the CLI did not say.
    written: int | None


@dataclass(frozen=True, slots=True)
class _Moment:
    """When a step was written, in milliseconds, and what its place says of time."""

    at: int
    agent: bool
    #: An agent's reply that called no tool, after which it has nothing left to do.
    idle: bool


@dataclass(frozen=True, slots=True)
class _Step:
    """What the counters read from one step."""

    calls: int
    usage: _Usage | None
    tool_calls: int
    tool_errors: int
    tool_results: int
    moment: _Moment | None


#: What each step adds to the session's totals; a new counter is a new row.
COUNTERS: dict[str, Callable[[_Step], int]] = {
    "steps": lambda step: 1,
    "timed_steps": lambda step: step.moment is not None,
    "model_calls": lambda step: step.calls,
    "usage_calls": lambda step: step.calls if step.usage else 0,
    "input_tokens": lambda step: step.usage.prompt if step.usage else 0,
    "cached_input_tokens": lambda step: step.usage.cached if step.usage else 0,
    "output_tokens": lambda step: step.usage.output if step.usage else 0,
    "cache_write_calls": lambda step: (
        step.calls if step.usage and step.usage.written is not None else 0
    ),
    "cache_write_input_tokens": lambda step: (
        step.usage.written or 0 if step.usage else 0
    ),
    # Cache writes stay in, as they are new input (STA-1928).
    "net_tokens": lambda step: (
        step.usage.prompt - step.usage.cached + step.usage.output if step.usage else 0
    ),
    "tool_calls": lambda step: step.tool_calls,
    "tool_results": lambda step: step.tool_results,
    "tool_errors": lambda step: step.tool_errors,
}


@dataclass(frozen=True, slots=True)
class BatchCounts:
    """One batch's totals, and the timed steps at its ends that join it to others."""

    totals: dict[str, int]
    first: _Moment | None
    last: _Moment | None


def _usage(step: dict[str, Any]) -> _Usage | None:
    """A call's tokens, or None when a count is missing or unusable. An absent cached
    count is 0, as in `trace_ingest._step_cost`."""
    metrics = mapping(step.get("metrics"))
    prompt, cached, output = (
        metric_number(value, count=True)
        for value in (
            metrics.get("prompt_tokens"),
            metrics.get("cached_tokens", 0),
            metrics.get("completion_tokens"),
        )
    )
    if prompt is None or cached is None or output is None or cached > prompt:
        return None
    written = step_token_extra(step, "cache_write_tokens")
    return _Usage(
        int(prompt), int(cached), int(output), None if written is None else int(written)
    )


def _moment(step: dict[str, Any], tool_calls: int) -> _Moment | None:
    """When the step was written, or None without a time that names its zone."""
    try:
        at = datetime.fromisoformat(step.get("timestamp"))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if at.tzinfo is None:
        return None
    agent = step.get("source") == "agent"
    return _Moment((at - _EPOCH) // _MILLISECOND, agent, agent and not tool_calls)


def _read(step: dict[str, Any], cli: str) -> _Step:
    """Everything the counters need of one step, read once."""
    calls = 0
    # Review (PR 5211), shown invalid: "False and 0.0 are not a valid 0". No session
    # reader sends either, and `actor_metrics` skips both for a finished trace too.
    if step.get("source") == "agent" and step.get("llm_call_count") != 0:
        calls = int(metric_number(step.get("llm_call_count"), count=True) or 1)
    tool_calls = len(objects(step.get("tool_calls")))
    results = objects(mapping(step.get("observation")).get("results"))
    if cli not in _FLAGS_FAILURES:
        results = [one for one in results if _FAILED in mapping(one.get("extra"))]
    # Every session reader writes Claude Code's flag, so its row judges them all.
    failed, recorded = tool_errors(results, "claude-code") or (0, 0)
    usage = _usage(step) if calls else None
    return _Step(calls, usage, tool_calls, failed, recorded, _moment(step, tool_calls))


def _gap(before: _Moment | None, after: _Moment | None) -> dict[str, int]:
    """The time between two timed steps: waiting after an agent's last reply until
    someone else's step, else part of a turn. A clock that went back adds none."""
    gap = {"waiting_ms": 0, "turn_ms": 0}
    if before is not None and after is not None:
        waited = before.idle and not after.agent
        gap["waiting_ms" if waited else "turn_ms"] = max(after.at - before.at, 0)
    return gap


def add_totals(left: Mapping[str, int], right: Mapping[str, int]) -> dict[str, int]:
    """Two totals as one. A counter that either lacks is left out, so that totals
    stored before it existed never read as a whole count."""
    return {key: left[key] + right[key] for key in left if key in right}


def count_batch(steps: list[dict[str, Any]], cli: str) -> BatchCounts:
    """Count the steps of one batch; reads every step, so not for the event loop."""
    totals = dict.fromkeys((*COUNTERS, "waiting_ms", "turn_ms"), 0)
    first = last = None
    for raw in steps:
        step = _read(raw, cli)
        for key, count in COUNTERS.items():
            totals[key] += count(step)
        if step.moment is not None:
            for key, spent in _gap(last, step.moment).items():
                totals[key] += spent
            first, last = first or step.moment, step.moment
    return BatchCounts(totals, first, last)


def totals_through(stored: Any, last_batch: int) -> dict[str, int] | None:
    """The totals in `trace_sessions.metrics` when they count every batch up to the
    row's *last_batch*, else None: an older server takes a batch without counting it."""
    if not isinstance(stored, dict) or stored.get("last_batch") != last_batch:
        return None
    # Review, shown invalid: "a value without `totals` raises". Only `fold` writes one.
    return stored["totals"]


def fold(stored: Any, batch: BatchCounts, number: int) -> dict[str, Any] | None:
    """The session's metrics after batch *number*, in the same time however long it is.
    None when an earlier batch went uncounted, as for a cost that began too late."""
    totals, last = batch.totals, batch.last
    if number > 1:
        kept = totals_through(stored, number - 1)
        if kept is None:
            return None
        before = _Moment(**stored["last_step"]) if stored["last_step"] else None
        joined = {**totals, **add_totals(totals, _gap(before, batch.first))}
        totals, last = add_totals(kept, joined), last or before
    return {
        "last_batch": number,
        "last_step": last and {"at": last.at, "agent": last.agent, "idle": last.idle},
        "totals": totals,
    }


def _hit_rate(totals: Mapping[str, int]) -> float | None:
    """Cached over all input tokens; None when no input was reported."""
    prompt = totals["input_tokens"]
    return totals["cached_input_tokens"] / prompt if prompt else None


def _total(key: str) -> Callable[[Mapping[str, int]], int]:
    """The figure that is one of the totals."""
    return lambda totals: totals[key]


_BY_CALL = ("usage_calls", "model_calls")
_BY_WRITE = ("cache_write_calls", "model_calls")
_BY_STEP = ("timed_steps", "steps")
#: Each figure a page shows, its formula, and the totals that say how much it covers.
MEASURES: dict[str, tuple[Callable[[Mapping[str, int]], Any], tuple[str, str]]] = {
    "model_calls": (_total("model_calls"), ("model_calls", "model_calls")),
    "input_tokens": (_total("input_tokens"), _BY_CALL),
    "cached_input_tokens": (_total("cached_input_tokens"), _BY_CALL),
    "output_tokens": (_total("output_tokens"), _BY_CALL),
    "cache_write_input_tokens": (_total("cache_write_input_tokens"), _BY_WRITE),
    "net_tokens": (_total("net_tokens"), _BY_CALL),
    "cache_hit_rate": (_hit_rate, _BY_CALL),
    "tool_calls": (_total("tool_calls"), ("tool_calls", "tool_calls")),
    "tool_errors": (_total("tool_errors"), ("tool_results", "tool_calls")),
    "waiting_ms": (_total("waiting_ms"), _BY_STEP),
    "turn_ms": (_total("turn_ms"), _BY_STEP),
}


def measures(totals: Mapping[str, int]) -> dict[str, dict[str, Any]]:
    """Every figure of a session's totals, or of several sessions' `add_totals`. One
    is None, not 0, when there was something to cover and nothing covers it."""
    found = {}
    for key, (formula, (covered, eligible)) in MEASURES.items():
        try:
            seen, whole = totals[covered], totals[eligible]
            value = formula(totals) if seen or not whole else None
        except KeyError:  # stored before this counter existed
            seen, whole, value = 0, 0, None
        found[key] = measurement(value, "live session steps", seen, whole)
    return found

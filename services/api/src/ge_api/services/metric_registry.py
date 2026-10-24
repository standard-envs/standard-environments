"""One registry row per stored trial metric: how the page describes it and how one
trial's stored facts produce its value, so a new metric is a row and not a reader."""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from functools import cached_property
from typing import Any, Literal, NamedTuple

from ge_api.services.results import GATEWAY_USAGE_KEY
from ge_api.services.trace_tool_metrics import (
    TOOL_CLASS_NAMES,
    has_tool_classes,
    reports_mcp_servers,
    reports_skills,
    tool_class,
)

Direction = Literal["higher", "lower", "neutral"]
Needs = Literal["stored", "trajectory", "k"]
#: Prefix of the metric key of each scored reward dimension a trial recorded.
REWARD_PREFIX = "reward:"
#: Every metric `answer_key_metrics` returns; a row naming another fails at import.
ANSWER_KEY_NAMES = (
    "weighted_recall",
    "key_recall",
    "key_precision",
    "key_f1",
    "weighted_key_f1",
    "known_bugs",
    "matched_bugs",
    "submitted_findings",
)
#: Stop reasons meaning a turn hit its output or context limit (Anthropic, OpenAI).
TRUNCATED_STOP_REASONS = frozenset(
    {"max_tokens", "model_context_window_exceeded", "length"}
)


class Measured(NamedTuple):
    """One stored value, and whether every part of it was measured."""

    value: float
    complete: bool = True


class RewardInput(NamedTuple):
    """One `trial_rewards` row."""

    dimension: str
    value: float | None
    status: str


class CriterionInput(NamedTuple):
    """One `trial_criterion_results` row."""

    criterion_id: str
    dimension: str
    score: float | None
    passed: bool | None
    status: str
    error: str | None


@dataclass(frozen=True)
class TrialMetricInput:
    """Everything the registry reads for one trial; absent facts stay None or empty."""

    agent_name: str | None = None
    n_input_tokens: int | None = None
    n_cache_tokens: int | None = None
    n_output_tokens: int | None = None
    cost_usd: float | None = None
    runtime_seconds: float | None = None
    harbor_payload: Any = None
    #: Distinct trials of this trial's job, which decides whether job usage is its own.
    job_trial_count: int = 1
    rewards: Sequence[RewardInput] = ()
    criteria: Sequence[CriterionInput] = ()
    #: The current `trial_metric_projections.document`; None when there is none.
    trace: Mapping[str, Any] | None = None

    @cached_property
    def tool_counts(self) -> Counter[str]:
        """Tool calls by class, from a trace whose coverage was complete."""
        counts: Counter[str] = Counter()
        trace = self.trace
        if trace is None or trace.get("trace_status") != "available":
            return counts
        # `inner_tools` is `tool_usage` over every call: a code-mode exec is unpacked
        # into its inner tools and every direct call is kept as itself, so a direct
        # call beside an exec is counted here; `tools` is only a fallback.
        tools = trace.get("inner_tools") or trace.get("tools") or {}
        harness = self.agent_name or _mapping(trace.get("trace_metadata")).get("agent")
        if not has_tool_classes(harness):
            return counts
        for name, count in tools.items():
            if isinstance(count, int):
                counts[tool_class(harness, str(name))] += count
        # Shell calls that only read or search (`shell_classes`) move from run.
        shell = _mapping(trace.get("shell_classes"))
        moved = {k: n for k in ("read", "search") if isinstance(n := shell.get(k), int)}
        shifted = min(counts["run"], sum(moved.values()))
        if shifted:
            reads = min(moved.get("read", 0), shifted)
            counts["read"] += reads
            counts["search"] += shifted - reads
            counts["run"] -= shifted
        return counts

    @cached_property
    def scored_rewards(self) -> dict[str, float | None]:
        """Each named dimension's first scored value, indexed once per trial."""
        scored: dict[str, float | None] = {}
        for reward in self.rewards:
            if reward.dimension and reward.status == "scored":
                scored.setdefault(reward.dimension, reward.value)
        return scored

    @cached_property
    def answer_key(self) -> dict[str, float | None]:
        """The answer-key metrics, derived once for every answer-key row."""
        return answer_key_metrics(self)


@dataclass(frozen=True)
class MetricRow:
    """How one metric is described, aggregated and extracted."""

    key: str
    label: str
    unit: str
    direction: Direction
    group: str
    method: str
    extract: Callable[[TrialMetricInput], Measured | None]
    #: How a task's trials combine into the task value, then a column's tasks.
    task_aggregate: Literal["mean"] = "mean"
    config_aggregate: Literal["mean", "median"] = "mean"
    needs: Needs = "stored"
    #: Set by the counted grade, so a regrade's own value; others are the run's.
    graded: bool = False


def _mapping(value: Any) -> Mapping[str, Any]:
    """A JSON object, or an empty one for anything else."""
    return value if isinstance(value, Mapping) else {}


def _number(value: Any) -> float | None:
    """A finite JSON number, excluding bools."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) else None


def _seconds(phase: Any) -> float | None:
    """Elapsed seconds of a Harbor timing; unordered or malformed ones are unknown."""
    timing = _mapping(phase)
    start, end = timing.get("started_at"), timing.get("finished_at")
    if not isinstance(start, str) or not isinstance(end, str):
        return None
    try:
        seconds = (
            datetime.fromisoformat(end) - datetime.fromisoformat(start)
        ).total_seconds()
    except (ValueError, TypeError):
        return None
    return seconds if math.isfinite(seconds) and seconds >= 0 else None


def _phase_total(whole: Any, steps: Sequence[Any]) -> Measured | None:
    """A phase's seconds from the whole run, else summed over the steps that
    recorded one, complete only when every step did."""
    total = _seconds(whole)
    if total is not None or not steps:
        return None if total is None else Measured(total)
    parts = [seconds for step in steps if (seconds := _seconds(step)) is not None]
    return Measured(sum(parts), len(parts) == len(steps)) if parts else None


def _payload_steps(source: TrialMetricInput, phase: str) -> list[Any]:
    """The named phase of each of the payload's `step_results`."""
    steps = _mapping(source.harbor_payload).get("step_results")
    return (
        [_mapping(step).get(phase) for step in steps] if isinstance(steps, list) else []
    )


def _phase_metric(name: str, *, summed: bool = False, partial_ok: bool = False):
    """An extractor for one Harbor timing, optionally summed over step results."""

    def extract(source: TrialMetricInput) -> Measured | None:
        """The named timing of this trial's payload."""
        payload = _mapping(source.harbor_payload)
        if not summed:
            seconds = _seconds(payload.get(name))
            return None if seconds is None else Measured(seconds)
        total = _phase_total(payload.get(name), _payload_steps(source, name))
        return total if total is not None and (total.complete or partial_ok) else None

    return extract


def _gateway(field_name: str) -> Callable[[TrialMetricInput], Measured | None]:
    """An extractor for one gateway count, unless job-wide usage is shared."""

    def extract(source: TrialMetricInput) -> Measured | None:
        """Job-scoped usage is copied into each trial, so it is this trial's own
        only when the job ran one trial."""
        usage = _mapping(_mapping(source.harbor_payload).get(GATEWAY_USAGE_KEY))
        if usage.get("scope") == "job" and source.job_trial_count > 1:
            return None
        number = _number(usage.get(field_name))
        return None if number is None else Measured(number)

    return extract


def _column(name: str) -> Callable[[TrialMetricInput], Measured | None]:
    """An extractor for one numeric `Trial` field."""

    def extract(source: TrialMetricInput) -> Measured | None:
        """The trial's own recorded value, measured zero included."""
        number = _number(getattr(source, name))
        return None if number is None else Measured(number)

    return extract


def _cache_hit_rate(source: TrialMetricInput) -> Measured | None:
    """Cached over input tokens; the trial's input count includes the cached ones."""
    cached, total = _number(source.n_cache_tokens), _number(source.n_input_tokens)
    return Measured(cached / total) if cached is not None and total else None


def _uncached_input(source: TrialMetricInput) -> Measured | None:
    """Input tokens the provider did not serve from cache: input minus cached, only
    when both were reported, as an unreported cache count is not zero."""
    cached, total = _number(source.n_cache_tokens), _number(source.n_input_tokens)
    if cached is None or total is None:
        return None
    return Measured(max(total - cached, 0.0))


def _thinking_share(source: TrialMetricInput) -> Measured | None:
    """Reasoning over output tokens; complete when every turn's reasoning was read."""
    reasoning = _trace_count("reasoning_tokens")(source)
    output = _number(source.n_output_tokens)
    if reasoning is None or not output:
        return None
    return Measured(reasoning.value / output, reasoning.complete)


def _trace_count(key: str) -> Callable[[TrialMetricInput], Measured | None]:
    """An extractor for one counted measurement of the trace projection."""

    def extract(source: TrialMetricInput) -> Measured | None:
        """The projection's value, complete when every eligible source was read."""
        entry = _mapping(_mapping(_mapping(source.trace).get("metrics")).get(key))
        value = _number(entry.get("value"))
        if value is None:
            return None
        return Measured(value, entry.get("covered") == entry.get("eligible"))

    return extract


def _tool_error_rate(source: TrialMetricInput) -> Measured | None:
    """Failed tool results over results whose harness recorded success or failure."""
    entry = _mapping(_mapping(_mapping(source.trace).get("metrics")).get("tool_errors"))
    errored, recorded = _number(entry.get("value")), _number(entry.get("covered"))
    if errored is None or not recorded:
        return None
    return Measured(errored / recorded, entry.get("covered") == entry.get("eligible"))


def _available_map(source: TrialMetricInput, field: str) -> Mapping[str, Any] | None:
    """One count map of a full trace, or None when the trace is partial or absent."""
    trace = _mapping(source.trace)
    if trace.get("trace_status") != "available":
        return None
    return _mapping(trace.get(field))


def _harness(source: TrialMetricInput) -> str | None:
    """The trial's harness, else the one its trace recorded."""
    return source.agent_name or _mapping(
        _mapping(source.trace).get("trace_metadata")
    ).get("agent")


def _invoked(field: str, *, distinct: bool = False):
    """An extractor for calls to skills or MCP servers, or how many distinct ones."""

    def extract(source: TrialMetricInput) -> Measured | None:
        """Unknown when the harness's skill loads or MCP calls do not show apart."""
        counts = _available_map(source, field)
        reports = reports_mcp_servers if field == "mcp_servers" else reports_skills
        if counts is None or not reports(_harness(source)):
            return None
        calls = [n for n in counts.values() if isinstance(n, int)]
        return Measured(float(len(calls) if distinct else sum(calls)))

    return extract


def _truncated_turns(source: TrialMetricInput) -> Measured | None:
    """Turns stopped by an output or context limit, where stop reasons were recorded."""
    reasons = _available_map(source, "stop_reasons")
    if not reasons:
        return None
    counts = {r: n for r, n in reasons.items() if isinstance(n, int)}
    turns = _mapping(source.trace).get("trace_steps")
    truncated = sum(n for r, n in counts.items() if r in TRUNCATED_STOP_REASONS)
    complete = isinstance(turns, list) and sum(counts.values()) == len(turns)
    return Measured(float(truncated), complete)


def _models_used(source: TrialMetricInput) -> Measured | None:
    """Distinct models that ran the trajectory's agent turns, where turns name one."""
    models = _available_map(source, "models")
    if not models:
        return None
    turns = _mapping(source.trace).get("trace_steps")
    named = sum(n for n in models.values() if isinstance(n, int))
    return Measured(float(len(models)), isinstance(turns, list) and named == len(turns))


def _turns(source: TrialMetricInput) -> Measured | None:
    """Agent turns: the projection's per-turn rows, present only for a full trace."""
    trace = _mapping(source.trace)
    steps = trace.get("trace_steps")
    if trace.get("trace_status") != "available" or not isinstance(steps, list):
        return None
    return Measured(float(len(steps)))


def _commands(source: TrialMetricInput) -> Measured | None:
    """Shell commands run, summed over the programs the projection counted."""
    trace = _mapping(source.trace)
    if trace.get("trace_status") != "available":
        return None
    counts = _mapping(trace.get("commands"))
    return Measured(float(sum(n for n in counts.values() if isinstance(n, int))))


def _share(name: str) -> Callable[[TrialMetricInput], Measured | None]:
    """An extractor for one tool class's share of all tool calls."""

    def extract(source: TrialMetricInput) -> Measured | None:
        """Calls of this class over all calls; no calls, no share."""
        total = source.tool_counts.total()
        return Measured(source.tool_counts[name] / total) if total else None

    return extract


def _read_edit_ratio(source: TrialMetricInput) -> Measured | None:
    """(read + search) calls per edit call, as issue #42796 counts it."""
    counts = source.tool_counts
    return (
        Measured((counts["read"] + counts["search"]) / counts["edit"])
        if counts["edit"]
        else None
    )


def _scored_reward(source: TrialMetricInput, name: str) -> float | None:
    """The first scored value of one reward dimension."""
    return source.scored_rewards.get(name)


def answer_key_criteria(criteria: Sequence[CriterionInput]) -> list[CriterionInput]:
    """Known-bug criteria: the plain `recall` dimension, else one namespaced
    `<step>/recall`; several namespaces stay ambiguous."""
    plain = [c for c in criteria if c.dimension == "recall"]
    if plain:
        return plain
    namespaced = [c for c in criteria if c.dimension.endswith("/recall")]
    return namespaced if len({c.dimension for c in namespaced}) == 1 else []


def answer_key_metrics(source: TrialMetricInput) -> dict[str, float | None]:
    """Recall, precision and F1 against the known-bug key, from explicit recall and
    finding counts and never a generic judge score; unrecorded parts stay None."""
    result: dict[str, float | None] = dict.fromkeys(ANSWER_KEY_NAMES)
    recall = _scored_reward(source, "recall")
    submitted = _scored_reward(source, "findings")
    if (
        recall is None
        or not math.isfinite(recall)
        or not 0 <= recall <= 1
        or submitted is None
        or not math.isfinite(submitted)
        or submitted != int(submitted)
        or submitted < 0
    ):
        return result
    result.update(weighted_recall=recall, submitted_findings=submitted)
    criteria = answer_key_criteria(source.criteria)
    ids = [c.criterion_id for c in criteria]
    if (
        not criteria
        or any(not i for i in ids)
        or len(set(ids)) != len(ids)
        or any(
            c.score not in (0, 1) or c.error or c.status != "scored" for c in criteria
        )
    ):
        return result
    matched = sum(c.score == 1 for c in criteria)
    result.update(
        known_bugs=len(criteria),
        matched_bugs=matched,
        key_recall=matched / len(criteria),
    )
    if submitted == 0 or matched > submitted:
        return result
    precision = matched / submitted
    result["key_precision"] = precision
    for name, sensitivity in (
        ("key_f1", result["key_recall"]),
        ("weighted_key_f1", recall),
    ):
        assert sensitivity is not None
        both = precision + sensitivity
        result[name] = 2 * precision * sensitivity / both if both else 0.0
    return result


def _answer_key(name: str) -> Callable[[TrialMetricInput], Measured | None]:
    """An extractor for one answer-key metric."""
    if name not in ANSWER_KEY_NAMES:
        raise ValueError(f"answer_key_metrics has no {name!r}")

    def extract(source: TrialMetricInput) -> Measured | None:
        """The named metric of this trial's answer key, when it can be computed."""
        value = source.answer_key[name]
        return None if value is None else Measured(value)

    return extract


def _criterion_pass_fraction(source: TrialMetricInput) -> Measured | None:
    """Scored criteria that passed, complete only while none is unscored."""
    scored = [c for c in source.criteria if c.status == "scored"]
    if not scored:
        return None
    passed = sum(bool(c.passed) for c in scored)
    return Measured(passed / len(scored), len(scored) == len(source.criteria))


def _criterion_all_pass(source: TrialMetricInput) -> Measured | None:
    """1 when every criterion passed, 0 once one failed; unscored leaves it unknown."""
    scored = [c for c in source.criteria if c.status == "scored"]
    if any(not c.passed for c in scored):
        return Measured(0.0)
    return Measured(1.0) if scored and len(scored) == len(source.criteria) else None


def _row(
    key: str,
    label: str,
    unit: str,
    direction: Direction,
    group: str,
    method: str,
    extract: Callable[[TrialMetricInput], Measured | None],
    config_aggregate: Literal["mean", "median"] = "mean",
    graded: bool = False,
) -> MetricRow:
    """One registry row, in the order the columns read; every Quality row is graded."""
    return MetricRow(
        key,
        label,
        unit,
        direction,
        group,
        method,
        extract,
        config_aggregate=config_aggregate,
        graded=graded or group == _QUALITY,
    )


_QUALITY, _RELIABILITY = "Quality", "Reliability"
_EFFICIENCY, _BEHAVIOUR = "Efficiency and cost", "Behaviour"
_SHARE_METHOD = (
    "Calls of this tool class divided by all tool calls, classed by the harness's "
    "own tool names; a shell call running only cat, rg, ls and similar counts as "
    "a read or search."
)
STORED_METRICS: tuple[MetricRow, ...] = (
    _row(
        "criterion_pass_fraction",
        "Criteria passed",
        "fraction",
        "higher",
        _QUALITY,
        "Scored criteria that passed divided by scored criteria.",
        _criterion_pass_fraction,
    ),
    _row(
        "criterion_all_pass",
        "All criteria passed",
        "fraction",
        "higher",
        _QUALITY,
        "1 when every criterion passed and 0 once one failed; unknown while a "
        "criterion is unscored.",
        _criterion_all_pass,
    ),
    _row(
        "weighted_recall",
        "Weighted recall",
        "fraction",
        "higher",
        _QUALITY,
        "Recorded recall reward: importance-weighted known-bug coverage. This is not a"
        " generic LLM judge score.",
        _answer_key("weighted_recall"),
    ),
    _row(
        "key_recall",
        "Count recall",
        "fraction",
        "higher",
        _QUALITY,
        "Binary known-bug matches divided by known bugs. Every bug counts equally, "
        "independently of its importance weight.",
        _answer_key("key_recall"),
    ),
    _row(
        "key_precision",
        "Key precision",
        "fraction",
        "higher",
        _QUALITY,
        "Binary known-bug matches divided by submitted findings. This is an answer-key"
        " proxy, not overall finding validity; novel valid findings can be unmatched. "
        "Zero submissions or more matches than findings are unavailable.",
        _answer_key("key_precision"),
    ),
    _row(
        "key_f1",
        "Key F1",
        "fraction",
        "higher",
        _QUALITY,
        "2 × key precision × count recall / (key precision + count recall). Count "
        "recall is matched bugs / known bugs. Both inputs zero yields zero; missing "
        "inputs stay unavailable.",
        _answer_key("key_f1"),
    ),
    _row(
        "weighted_key_f1",
        "Key F1 · weighted recall",
        "fraction",
        "higher",
        _QUALITY,
        "2 × key precision × weighted recall / (key precision + weighted recall). This"
        " mixes count precision with importance-weighted recall, so it differs from "
        "conventional count-based F1.",
        _answer_key("weighted_key_f1"),
    ),
    _row(
        "known_bugs",
        "Known bugs",
        "count",
        "neutral",
        _QUALITY,
        "Criteria in the answer key.",
        _answer_key("known_bugs"),
    ),
    _row(
        "matched_bugs",
        "Matched bugs",
        "count",
        "higher",
        _QUALITY,
        "Answer-key criteria the trial matched.",
        _answer_key("matched_bugs"),
    ),
    _row(
        "submitted_findings",
        "Submitted findings",
        "count",
        "neutral",
        _QUALITY,
        "Findings the trial submitted, from the findings reward.",
        _answer_key("submitted_findings"),
    ),
    _row(
        "gateway_requests",
        "Gateway requests",
        "count",
        "neutral",
        _RELIABILITY,
        "Model requests the gateway logged for this trial; unrecorded when a job's "
        "usage is shared by several trials.",
        _gateway("requests"),
    ),
    _row(
        "gateway_failed_requests",
        "Gateway request failures",
        "count",
        "lower",
        _RELIABILITY,
        "Gateway requests that failed; unrecorded when a job's usage is shared by "
        "several trials.",
        _gateway("failed_requests"),
    ),
    _row(
        "tool_errors",
        "Tool errors",
        "count",
        "lower",
        _RELIABILITY,
        "Tool results the harness marked as failed. Recorded by Claude Code, "
        "Antigravity, and the MCP results of Cline and OpenHands; other harnesses "
        "do not record failures.",
        _trace_count("tool_errors"),
    ),
    _row(
        "tool_error_rate",
        "Tool error rate",
        "fraction",
        "lower",
        _RELIABILITY,
        "Failed tool results divided by the results whose success or failure the "
        "harness recorded.",
        _tool_error_rate,
    ),
    _row(
        "truncated_turns",
        "Truncated turns",
        "count",
        "lower",
        _RELIABILITY,
        "Agent turns stopped by an output or context limit (max_tokens, length, "
        "model_context_window_exceeded), where the harness records stop reasons.",
        _truncated_turns,
    ),
    _row(
        "input_tokens",
        "Input tokens",
        "tokens",
        "lower",
        _EFFICIENCY,
        "Total input tokens including cached ones, as Harbor reports them.",
        _column("n_input_tokens"),
        "median",
    ),
    _row(
        "output_tokens",
        "Output tokens",
        "tokens",
        "lower",
        _EFFICIENCY,
        "Total output tokens, as Harbor reports them.",
        _column("n_output_tokens"),
        "median",
    ),
    _row(
        "cached_tokens",
        "Cached tokens",
        "tokens",
        "neutral",
        _EFFICIENCY,
        "Input tokens served from the provider's cache.",
        _column("n_cache_tokens"),
        "median",
    ),
    _row(
        "reasoning_tokens",
        "Reasoning tokens",
        "tokens",
        "neutral",
        _EFFICIENCY,
        "Output tokens spent on reasoning, summed over the turns that recorded them "
        "(Claude Code thinking, Codex and OpenCode reasoning).",
        _trace_count("reasoning_tokens"),
        "median",
    ),
    _row(
        "cache_write_tokens",
        "Cache write tokens",
        "tokens",
        "neutral",
        _EFFICIENCY,
        "Input tokens written to the provider's cache, summed over the turns that "
        "recorded them; priced apart from cache reads.",
        _trace_count("cache_write_tokens"),
        "median",
    ),
    _row(
        "uncached_input_tokens",
        "Uncached input tokens",
        "tokens",
        "lower",
        _EFFICIENCY,
        "Input tokens minus cached tokens: the input the provider processed at the "
        "full rate.",
        _uncached_input,
        "median",
    ),
    _row(
        "thinking_share",
        "Thinking share",
        "fraction",
        "neutral",
        _EFFICIENCY,
        "Reasoning tokens divided by output tokens, where the harness records "
        "reasoning per turn.",
        _thinking_share,
    ),
    _row(
        "cache_hit_rate",
        "Cache hit rate",
        "fraction",
        "higher",
        _EFFICIENCY,
        "Cached tokens divided by input tokens.",
        _cache_hit_rate,
    ),
    _row(
        "cost_usd",
        "Cost",
        "usd",
        "lower",
        _EFFICIENCY,
        "Cost of the trial in US dollars, as recorded with its measurement source.",
        _column("cost_usd"),
    ),
    _row(
        "wall_seconds",
        "Wall time",
        "seconds",
        "lower",
        _EFFICIENCY,
        "Trial finish minus trial start.",
        _column("runtime_seconds"),
    ),
    _row(
        "agent_execution_seconds",
        "Agent time",
        "seconds",
        "lower",
        _EFFICIENCY,
        "Harbor's agent execution time, or the sum over the steps that recorded one.",
        _phase_metric("agent_execution", summed=True, partial_ok=True),
    ),
    _row(
        "setup_seconds",
        "Environment setup time",
        "seconds",
        "lower",
        _EFFICIENCY,
        "Harbor's environment setup time.",
        _phase_metric("environment_setup"),
    ),
    _row(
        "agent_setup_seconds",
        "Agent setup time",
        "seconds",
        "lower",
        _EFFICIENCY,
        "Harbor's agent setup time.",
        _phase_metric("agent_setup"),
    ),
    _row(
        "verifier_seconds",
        "Verifier time",
        "seconds",
        "lower",
        _EFFICIENCY,
        "Harbor's verifier time, or the sum over steps when every step recorded one.",
        _phase_metric("verifier", summed=True),
        graded=True,
    ),
    _row(
        "turns",
        "Turns",
        "count",
        "neutral",
        _BEHAVIOUR,
        "Agent turns in the primary trajectory.",
        _turns,
    ),
    _row(
        "tool_calls",
        "Tool calls",
        "count",
        "neutral",
        _BEHAVIOUR,
        "Tool calls in the primary trajectory.",
        _trace_count("tool_calls"),
    ),
    _row(
        "llm_calls",
        "LLM calls",
        "count",
        "neutral",
        _BEHAVIOUR,
        "Model calls the trajectory's agent steps recorded.",
        _trace_count("llm_calls"),
    ),
    _row(
        "commands",
        "Commands",
        "count",
        "neutral",
        _BEHAVIOUR,
        "Shell commands run, counted by program across the trajectory.",
        _commands,
    ),
    *(
        _row(
            f"share_{name}",
            f"{name.capitalize()} share",
            "fraction",
            "neutral",
            _BEHAVIOUR,
            _SHARE_METHOD,
            _share(name),
        )
        for name in TOOL_CLASS_NAMES
    ),
    _row(
        "skill_calls",
        "Skill calls",
        "count",
        "neutral",
        _BEHAVIOUR,
        "Skills invoked: Claude Code's Skill tool, or a skill's SKILL.md read through "
        "the shell.",
        _invoked("skills"),
    ),
    _row(
        "skills_used",
        "Skills used",
        "count",
        "neutral",
        _BEHAVIOUR,
        "Distinct skills invoked.",
        _invoked("skills", distinct=True),
    ),
    _row(
        "mcp_calls",
        "MCP calls",
        "count",
        "neutral",
        _BEHAVIOUR,
        "Calls to MCP servers, named by the harness's MCP tool names or dispatcher.",
        _invoked("mcp_servers"),
    ),
    _row(
        "mcp_servers_used",
        "MCP servers used",
        "count",
        "neutral",
        _BEHAVIOUR,
        "Distinct MCP servers called.",
        _invoked("mcp_servers", distinct=True),
    ),
    _row(
        "models_used",
        "Models used",
        "count",
        "neutral",
        _BEHAVIOUR,
        "Distinct models that ran the agent's turns.",
        _models_used,
    ),
    _row(
        "read_edit_ratio",
        "Read:edit ratio",
        "ratio",
        "neutral",
        _BEHAVIOUR,
        "Read plus search calls divided by edit calls.",
        _read_edit_ratio,
    ),
)
_BY_KEY = {row.key: row for row in STORED_METRICS}


def _reward_row(dimension: str) -> MetricRow:
    """The row of one recorded reward dimension."""

    def extract(source: TrialMetricInput) -> Measured | None:
        """This dimension's scored value."""
        value = _scored_reward(source, dimension)
        return None if value is None else Measured(value)

    return _row(
        f"{REWARD_PREFIX}{dimension}",
        dimension,
        "reward",
        "higher",
        _QUALITY,
        f"The trial's scored {dimension} reward.",
        extract,
    )


def metric_row(key: str) -> MetricRow | None:
    """The row describing one stored key, a reward dimension's included."""
    if key.startswith(REWARD_PREFIX):
        return (
            _reward_row(key[len(REWARD_PREFIX) :])
            if key[len(REWARD_PREFIX) :]
            else None
        )
    return _BY_KEY.get(key)


def extract_metrics(source: TrialMetricInput) -> dict[str, Measured]:
    """Every metric one trial has a value for, keyed by metric key."""
    rows = [
        *STORED_METRICS,
        *(
            _reward_row(dimension)
            for dimension in dict.fromkeys(r.dimension for r in source.rewards)
            if dimension
        ),
    ]
    values = ((row.key, row.extract(source)) for row in rows)
    return {key: measured for key, measured in values if measured is not None}

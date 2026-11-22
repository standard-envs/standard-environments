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

from ge_api.services.trace_tool_metrics import (
    CODE_MODE_MCP,
    TOOL_CLASS_NAMES,
    has_tool_classes,
    reports_mcp_servers,
    reports_skills,
    tool_class,
)
from ge_core.harbor.attempt_outcome import GATEWAY_USAGE_KEY
from ge_core.harbor.step_agents import steps_with_agent

Direction = Literal["higher", "lower", "neutral"]
Needs = Literal["stored", "trajectory", "k"]
#: Prefix of the metric key of each scored reward dimension a trial recorded.
REWARD_PREFIX = "reward:"
#: Stored beside the registry's keys, not in it: a failed-or-scored trial's 1/0, and on
#: a run's root trial what its earlier, retried attempts spent (`retried:<usage key>`)
#: and how many there were. The board's value feed skips all three; cells read them.
AGENT_FAILURE = "agent_failure"
RETRIED_PREFIX = "retried:"
RETRIED_ATTEMPTS = "retried_attempts"
#: The usage measures a board sums per round, and the retried spend stores per key.
USAGE_KEYS = (
    "cost_usd",
    "input_tokens",
    "cached_tokens",
    "output_tokens",
    "reasoning_tokens",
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
    #: A comparison's measured verdict reports this metric beside mean reward.
    verdict: bool = False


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
    """The named phase of each of the payload's `step_results`; a step that started
    no agent has no agent phase to count."""
    steps = _mapping(source.harbor_payload).get("step_results")
    if not isinstance(steps, list):
        return []
    recorded = steps_with_agent(steps) if phase == "agent_execution" else steps
    return [_mapping(step).get(phase) for step in recorded]


def _environment_setup(source: TrialMetricInput) -> Measured | None:
    """Harbor's environment setup phase, else its trial start to agent setup's start,
    which matched the phase within 2 s at p95 on 1,837 trials (2026-11-04)."""
    payload = _mapping(source.harbor_payload)
    recorded = _seconds(payload.get("environment_setup"))
    if recorded is not None:
        return Measured(recorded)
    gap = _seconds(
        {
            "started_at": payload.get("started_at"),
            "finished_at": _mapping(payload.get("agent_setup")).get("started_at"),
        }
    )
    return None if gap is None else Measured(gap)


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


#: Agent working time, shared by the agent time and output speed rows.
_agent_time = _phase_metric("agent_execution", summed=True, partial_ok=True)


def _output_speed(source: TrialMetricInput) -> Measured | None:
    """Output tokens per second of agent time; incomplete when agent time is."""
    output, seconds = _number(source.n_output_tokens), _agent_time(source)
    if output is None or seconds is None or not seconds.value:
        return None
    return Measured(output / seconds.value, seconds.complete)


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
        harness = _harness(source)
        if field == "mcp_servers":
            tools = _mapping(_mapping(source.trace).get("tools"))
            # A code-mode script's counts are call sites, and one in a loop runs more
            # than once, so only the servers it names are known.
            known = reports_mcp_servers(harness, tools) and (
                distinct or (harness or "") not in CODE_MODE_MCP
            )
        else:
            known = reports_skills(harness)
        if counts is None or not known:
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
    verdict: bool = False,
) -> MetricRow:
    """One registry row, in the order the columns read; every Quality and Rubric row is
    graded."""
    return MetricRow(
        key,
        label,
        unit,
        direction,
        group,
        method,
        extract,
        config_aggregate=config_aggregate,
        graded=graded or group in (_QUALITY, _RUBRIC),
        verdict=verdict,
    )


_QUALITY, _RUBRIC, _RELIABILITY = "Quality", "Rubric", "Reliability"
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
        _RUBRIC,
        "Scored criteria that passed divided by scored criteria.",
        _criterion_pass_fraction,
    ),
    _row(
        "criterion_all_pass",
        "All criteria passed",
        "fraction",
        "higher",
        _RUBRIC,
        "1 when every criterion passed and 0 once one failed; unknown while a "
        "criterion is unscored.",
        _criterion_all_pass,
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
        verdict=True,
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
        _agent_time,
    ),
    _row(
        "output_tokens_per_second",
        "Output speed",
        "tokens_per_second",
        "higher",
        _EFFICIENCY,
        "Output tokens divided by agent time. Agent time includes tool runs, so this "
        "is the agent's output rate, not the model's raw generation speed.",
        _output_speed,
    ),
    _row(
        "setup_seconds",
        "Environment setup time",
        "seconds",
        "lower",
        _EFFICIENCY,
        "Harbor's environment setup time: its recorded phase, or the time from the "
        "trial's start to agent setup's start where the lane records no phase.",
        _environment_setup,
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


@dataclass(frozen=True)
class VerdictMeasure:
    """One line of a comparison's measured verdict and which way is better."""

    key: str
    label: str
    direction: Direction


#: A task's reward at or above this passes, on the verdict's pass@k line.
VERDICT_PASS_LINE = 0.5
REWARD_MEASURE = VerdictMeasure("reward", "Mean reward", "higher")
PASS_MEASURE = VerdictMeasure(
    f"pass@{VERDICT_PASS_LINE}", f"Pass at {VERDICT_PASS_LINE}", "higher"
)
#: Mean reward first and pass@k its own line; a metric row joins with `verdict=True`.
VERDICT_MEASURES: tuple[VerdictMeasure, ...] = (
    REWARD_MEASURE,
    PASS_MEASURE,
    *(
        VerdictMeasure(row.key, row.label, row.direction)
        for row in STORED_METRICS
        if row.verdict
    ),
)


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


#: The rows each criterion dimension a trial recorded gets: key prefix, label and
#: method templates, unit, direction, and the value from passed and scored counts.
CRITERIA_ROWS: tuple[
    tuple[str, str, str, str, Direction, Callable[[int, int], float]], ...
] = (
    (
        "criteria_passed:",
        "{} criteria passed",
        "Scored {} criteria that passed.",
        "count",
        "higher",
        lambda passed, scored: passed,
    ),
    (
        "criteria_scored:",
        "{} criteria scored",
        "Scored {} criteria.",
        "count",
        "neutral",
        lambda passed, scored: scored,
    ),
    (
        "criteria_pass:",
        "{} pass rate",
        "Scored {} criteria that passed divided by scored {} criteria.",
        "fraction",
        "higher",
        lambda passed, scored: passed / scored,
    ),
)
#: The key prefixes of each grader's own dimensions: its reward and criteria rows, and
#: its judge criteria, whose keys `analyze_queries.BASE` builds.
GRADER_PREFIXES: tuple[str, ...] = (
    REWARD_PREFIX,
    *(spec[0] for spec in CRITERIA_ROWS),
    "judge:",
)


def _criteria_row(
    spec: tuple[str, str, str, str, Direction, Callable[[int, int], float]],
    dimension: str,
) -> MetricRow:
    """One of the rows of one recorded criterion dimension."""
    prefix, label, method, unit, direction, value = spec

    def extract(source: TrialMetricInput) -> Measured | None:
        """This dimension's scored criteria, complete while none of them is unscored."""
        # Review finding (PR 1174, quadratic criteria scan) does not apply: no
        # measurement shows this scan costing anything at the criteria counts
        # production records.
        rows = [c for c in source.criteria if c.dimension == dimension]
        scored = [c for c in rows if c.status == "scored"]
        if not scored:
            return None
        passed = sum(bool(c.passed) for c in scored)
        return Measured(float(value(passed, len(scored))), len(scored) == len(rows))

    return _row(
        f"{prefix}{dimension}",
        label.format(dimension),
        unit,
        direction,
        _RUBRIC,
        method.format(dimension, dimension),
        extract,
    )


def metric_row(key: str) -> MetricRow | None:
    """The row describing one stored key, a recorded reward or criterion dimension's
    included."""
    if key.startswith(REWARD_PREFIX):
        return (
            _reward_row(key[len(REWARD_PREFIX) :])
            if key[len(REWARD_PREFIX) :]
            else None
        )
    for spec in CRITERIA_ROWS:
        if key.startswith(spec[0]):
            return (
                _criteria_row(spec, key[len(spec[0]) :])
                if key[len(spec[0]) :]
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
        *(
            _criteria_row(spec, dimension)
            for dimension in dict.fromkeys(c.dimension for c in source.criteria)
            if dimension
            for spec in CRITERIA_ROWS
        ),
    ]
    values = ((row.key, row.extract(source)) for row in rows)
    return {key: measured for key, measured in values if measured is not None}

"""Combine retained agent trajectories without counting summaries twice."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from typing import Any

RETAINED_METRICS_KEY = "_ge_retained_metrics"
ESTIMATED_COST_SOURCES = frozenset({"litellm_estimate"})
METRIC_FIELDS = (
    ("total_prompt_tokens", "prompt_tokens"),
    ("total_cached_tokens", "cached_tokens"),
    ("total_completion_tokens", "completion_tokens"),
    ("total_cost_usd", "cost_usd"),
)


def metric_number(value: object, *, count: bool = False) -> int | float | None:
    """Accept finite nonnegative measurements, excluding bools and fractional counts."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        if (
            not math.isfinite(value)
            or value < 0
            or (count and not isinstance(value, int))
        ):
            return None
    except OverflowError:
        return None
    return value


def cost_is_estimated(metrics: Mapping[str, Any]) -> bool:
    """Recognize explicit estimate provenance without guessing untagged costs."""
    extra = metrics.get("extra")
    source = extra.get("cost_source") if isinstance(extra, Mapping) else None
    return isinstance(source, str) and source in ESTIMATED_COST_SOURCES


def trajectory_metrics(document: Mapping[str, Any] | None) -> dict[str, Any]:
    """Prefer sealed totals; otherwise sum per-call metrics only with full coverage."""
    if document is None:
        return {}
    final = document.get("final_metrics")
    metrics = dict(final) if isinstance(final, Mapping) else {}
    estimated_cost = cost_is_estimated(metrics)
    if estimated_cost:
        metrics["estimated_cost_usd"] = metrics.pop("total_cost_usd", None)
    steps = document.get("steps")
    calls = (
        [
            step
            for step in steps
            if isinstance(step, Mapping) and step.get("source") == "agent"
        ]
        if isinstance(steps, list)
        else []
    )
    for total, field in METRIC_FIELDS:
        if field == "cost_usd" and estimated_cost:
            continue
        if metric_number(metrics.get(total), count=field != "cost_usd") is not None:
            continue
        values = [
            metric_number(
                (step.get("metrics") or {}).get(field), count=field != "cost_usd"
            )
            if isinstance(step.get("metrics"), Mapping)
            else None
            for step in calls
        ]
        if values and all(value is not None for value in values):
            metrics[total] = sum(value for value in values if value is not None)
    return metrics


def summarize_trajectories(
    documents: Sequence[Mapping[str, Any] | None],
    metrics: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Keep known subtotals and coverage separate from complete trial totals."""
    values = (
        list(metrics)
        if metrics is not None
        else [trajectory_metrics(d) for d in documents]
    )
    summary: dict[str, Any] = {
        "total_trajectories": len(documents),
        "observed_trajectories": sum(d is not None for d in documents),
        "estimated_trajectories": 0,
        "estimated_cost_usd": None,
        "model_names": sorted(
            {
                agent["model_name"]
                for d in documents
                if d is not None
                and isinstance(agent := d.get("agent"), Mapping)
                and isinstance(agent.get("model_name"), str)
            }
        ),
    }
    for total, field in METRIC_FIELDS:
        measured = [
            metric_number(m.get(total), count=field != "cost_usd") for m in values
        ]
        known = [value for value in measured if value is not None]
        summary[f"known_{field}"] = sum(known) if known else None
        summary[f"{field}_covered_trajectories"] = len(known)
    if any(metric_number(m.get("estimated_cost_usd")) is not None for m in values):
        costs = [
            metric_number(m.get("total_cost_usd"))
            if metric_number(m.get("total_cost_usd")) is not None
            else metric_number(m.get("estimated_cost_usd"))
            for m in values
        ]
        summary["estimated_cost_usd"] = sum(v for v in costs if v is not None)
        summary["estimated_trajectories"] = sum(v is not None for v in costs)
        summary["pricing_basis"] = (
            "Harness token price estimate "
            "(litellm_estimate; price observation not recorded)"
        )
    return summary


def complete_metrics(summary: Mapping[str, Any]) -> dict[str, Any]:
    """Expose a total only when every expected trajectory supplies that metric."""
    if summary.get("missing_trajectory_inventory"):
        return {}
    expected = summary.get("total_trajectories", 0)
    return {
        total: summary[f"known_{field}"]
        for total, field in METRIC_FIELDS
        if expected and summary.get(f"{field}_covered_trajectories") == expected
    }


def harness_estimate_total(summary: Mapping[str, Any]) -> int | float | None:
    """Identify a complete copied cost total containing explicitly tagged estimates."""
    trajectories = summary.get("trajectories")
    if (
        summary.get("missing_trajectory_inventory")
        or not isinstance(trajectories, list)
        or not trajectories
        or len(trajectories) != summary.get("total_trajectories")
    ):
        return None
    costs: list[int | float] = []
    estimated = False
    for trajectory in trajectories:
        metrics = trajectory.get("metrics") if isinstance(trajectory, Mapping) else None
        if not isinstance(metrics, Mapping):
            return None
        tagged = cost_is_estimated(metrics)
        value = metric_number(
            metrics.get("estimated_cost_usd" if tagged else "total_cost_usd")
        )
        if value is None:
            return None
        costs.append(value)
        estimated |= tagged
    return metric_number(sum(costs)) if estimated else None


def with_recorded_job_cost(
    summary: Mapping[str, Any] | None, cost: int | float | None
) -> dict[str, Any] | None:
    """Keep recorded aggregate currency separate from per-trajectory usage."""
    if summary is None:
        return None
    result = dict(summary)
    measured = metric_number(cost)
    if measured is not None:
        result.update(
            known_cost_usd=measured,
            cost_usd_covered_trajectories=result.get("total_trajectories", 0),
            recorded_cost_scope="job",
            estimated_cost_usd=None,
            estimated_trajectories=0,
            pricing_basis=None,
        )
    return result


def combine_summaries(summaries: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
    """Combine trial coverage and estimates without upgrading partial measurements."""
    if not summaries:
        return None
    combined: dict[str, Any] = {}
    if any(s.get("recorded_cost_scope") == "job" for s in summaries):
        combined["recorded_cost_scope"] = "job"
    if any(s.get("missing_trajectory_inventory") for s in summaries):
        combined["missing_trajectory_inventory"] = True
    for field in (
        "total_trajectories",
        "observed_trajectories",
        "estimated_trajectories",
    ):
        combined[field] = sum(int(s.get(field, 0)) for s in summaries)
    for _, field in METRIC_FIELDS:
        combined[f"{field}_covered_trajectories"] = sum(
            int(s.get(f"{field}_covered_trajectories", 0)) for s in summaries
        )
    for field in (
        "estimated_cost_usd",
        *(f"known_{field}" for _, field in METRIC_FIELDS),
    ):
        known = [s[field] for s in summaries if s.get(field) is not None]
        combined[field] = sum(known) if known else None
    if any(s.get("estimated_cost_usd") is not None for s in summaries):
        combined["estimated_cost_usd"] = sum(
            s.get("estimated_cost_usd")
            if s.get("estimated_cost_usd") is not None
            else (s.get("known_cost_usd") or 0)
            for s in summaries
        )
        combined["estimated_trajectories"] = sum(
            s.get("estimated_trajectories", 0)
            if s.get("estimated_cost_usd") is not None
            else s.get("cost_usd_covered_trajectories", 0)
            for s in summaries
        )
    bases = sorted({s["pricing_basis"] for s in summaries if s.get("pricing_basis")})
    combined["pricing_basis"] = "; ".join(bases) or None
    return combined if combined["total_trajectories"] else None


def combine_trajectories(
    named_documents: Sequence[tuple[str, Mapping[str, Any] | None]],
) -> dict[str, Any] | None:
    """Join playback with source boundaries and distinct call IDs."""
    present = [(name, d) for name, d in named_documents if d is not None]
    if not present:
        return None
    first = present[0][1]
    combined = {
        k: v
        for k, v in first.items()
        if k not in ("steps", "final_metrics", "session_id")
    }
    steps: list[dict[str, Any]] = []
    for name, document in present:
        original_steps = document.get("steps")
        for original in original_steps if isinstance(original_steps, list) else []:
            if not isinstance(original, Mapping):
                continue
            step = dict(original)
            step["extra"] = {
                **(step["extra"] if isinstance(step.get("extra"), Mapping) else {}),
                "trajectory_name": name,
                "original_step_id": step.get("step_id"),
            }
            for field, id_field in (
                ("tool_calls", "tool_call_id"),
                ("observation", "source_call_id"),
            ):
                entries = step.get(field)
                if isinstance(entries, list):
                    step[field] = [
                        {**entry, id_field: f"{name}:{entry[id_field]}"}
                        if isinstance(entry, Mapping) and entry.get(id_field)
                        else entry
                        for entry in entries
                    ]
                elif isinstance(entries, Mapping) and entries.get(id_field):
                    step[field] = {**entries, id_field: f"{name}:{entries[id_field]}"}
            observation = step.get("observation")
            was_string = isinstance(observation, str)
            if isinstance(observation, str):
                try:
                    observation = json.loads(observation)
                except (ValueError, RecursionError):
                    observation = None
            if isinstance(observation, Mapping) and isinstance(
                observation.get("results"), list
            ):
                rewritten = {
                    **observation,
                    "results": [
                        {
                            **result,
                            "source_call_id": f"{name}:{result['source_call_id']}",
                        }
                        if isinstance(result, Mapping) and result.get("source_call_id")
                        else result
                        for result in observation["results"]
                    ],
                }
                step["observation"] = json.dumps(rewritten) if was_string else rewritten
            steps.append(step)
    combined["steps"] = [
        {**step, "step_id": index + 1} for index, step in enumerate(steps)
    ]
    summary = summarize_trajectories([d for _, d in named_documents])
    combined["final_metrics"] = complete_metrics(summary) or None
    combined["extra"] = {
        **(combined["extra"] if isinstance(combined.get("extra"), Mapping) else {}),
        RETAINED_METRICS_KEY: summary,
    }
    return combined

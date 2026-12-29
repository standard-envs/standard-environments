"""Combine retained agent trajectories without counting summaries twice."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from typing import Any

MAX_METRIC_COUNT = (1 << 63) - 1
RETAINED_METRICS_KEY = "_ge_retained_metrics"
HUB_COVERAGE_FIELDS = ("known_cost_source", "priced_requests", "total_requests")
ESTIMATED_COST_SOURCES = frozenset({"litellm_estimate"})
#: A sealed cache-write total under either name harnesses use.
WRITE_TOTAL_KEYS = (
    "total_cache_write_input_tokens",
    "total_cache_creation_input_tokens",
)

#: The summary of a trial or job none of whose trajectories were read.
MISSING_INVENTORY: Mapping[str, Any] = {
    "total_trajectories": 0,
    "observed_trajectories": 0,
    "missing_trajectory_inventory": True,
}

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
            or (count and (not isinstance(value, int) or value > MAX_METRIC_COUNT))
        ):
            return None
    except OverflowError:
        return None
    return value


def served_by_calls(value: object) -> dict[str, int] | None:
    """A `{provider: calls}` mapping, or None if any name or count is unusable."""
    if not isinstance(value, Mapping):
        return None
    counts: dict[str, int] = {}
    for provider, calls in value.items():
        count = metric_number(calls, count=True)
        if not isinstance(provider, str) or not provider or count is None:
            return None
        counts[provider] = int(count)
    return counts


def metric_sum(
    values: Sequence[int | float], *, count: bool = False
) -> int | float | None:
    """Reject aggregate overflow under the same bounds as individual measurements."""
    return metric_number(sum(values), count=count) if values else None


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
            total = "estimated_cost_usd"
        if metric_number(metrics.get(total), count=field != "cost_usd") is not None:
            continue
        metrics.pop(total, None)
        values = [
            metric_number(
                (step.get("metrics") or {}).get(field), count=field != "cost_usd"
            )
            if isinstance(step.get("metrics"), Mapping)
            else None
            for step in calls
        ]
        if values and all(value is not None for value in values):
            combined = metric_sum(
                [value for value in values if value is not None],
                count=field != "cost_usd",
            )
            if combined is not None:
                metrics[total] = combined
    extra = (
        dict(metrics.get("extra") or {})
        if isinstance(metrics.get("extra"), Mapping)
        else {}
    )
    write_keys = WRITE_TOTAL_KEYS
    sealed_write = next((extra[key] for key in write_keys if key in extra), None)
    if metric_number(sealed_write, count=True) is None:
        writes = []
        for call in calls:
            call_metrics = call.get("metrics")
            call_extra = (
                call_metrics.get("extra") if isinstance(call_metrics, Mapping) else None
            )
            writes.append(
                next(
                    (
                        call_extra[key]
                        for key in (
                            "cache_write_input_tokens",
                            "cache_creation_input_tokens",
                        )
                        if key in call_extra
                    ),
                    None,
                )
                if isinstance(call_extra, Mapping)
                else None
            )
        if any(value is not None for value in writes) or any(
            key in extra for key in write_keys
        ):
            known = [metric_number(value, count=True) for value in writes]
            total_write = metric_sum(
                [value for value in known if value is not None], count=True
            )
            if (
                known
                and all(value is not None for value in known)
                and total_write is not None
            ):
                extra["total_cache_write_input_tokens"] = total_write
                extra.pop("cache_write_input_tokens_incomplete", None)
            else:
                extra["cache_write_input_tokens_incomplete"] = True
    projected: dict[str, Any] = {
        total: value
        for total, field in METRIC_FIELDS
        if (value := metric_number(metrics.get(total), count=field != "cost_usd"))
        is not None
    }
    estimated = metric_number(metrics.get("estimated_cost_usd"))
    if estimated is not None:
        projected["estimated_cost_usd"] = estimated
    retained_extra: dict[str, Any] = {
        key: value
        for key in write_keys
        if (value := metric_number(extra.get(key), count=True)) is not None
    }
    if extra.get("cache_write_input_tokens_incomplete") is True:
        retained_extra["cache_write_input_tokens_incomplete"] = True
    if cost_is_estimated({"extra": extra}):
        retained_extra["cost_source"] = extra["cost_source"]
    if retained_extra:
        projected["extra"] = retained_extra
    return projected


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
        summary[f"known_{field}"] = metric_sum(known, count=field != "cost_usd")
        summary[f"{field}_covered_trajectories"] = (
            len(known) if summary[f"known_{field}"] is not None else 0
        )
    if any(metric_number(m.get("estimated_cost_usd")) is not None for m in values):
        costs = [
            metric_number(m.get("total_cost_usd"))
            if metric_number(m.get("total_cost_usd")) is not None
            else metric_number(m.get("estimated_cost_usd"))
            for m in values
        ]
        known_costs = [value for value in costs if value is not None]
        summary["estimated_cost_usd"] = metric_sum(known_costs)
        summary["estimated_trajectories"] = (
            len(known_costs) if summary["estimated_cost_usd"] is not None else 0
        )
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


def retained_cache_writes(summary: Mapping[str, Any] | None) -> int | None:
    """A trial's cache-write total from its retained summary; None unless every
    trajectory reports a complete count, so an unknown count keeps input pricing."""
    trajectories = summary.get("trajectories") if summary else None
    if (
        summary is None
        or summary.get("missing_trajectory_inventory")
        or not isinstance(trajectories, list)
        or not trajectories
        or len(trajectories) != summary.get("total_trajectories")
    ):
        return None
    writes: list[int | float] = []
    for trajectory in trajectories:
        metrics = trajectory.get("metrics") if isinstance(trajectory, Mapping) else None
        extra = metrics.get("extra") if isinstance(metrics, Mapping) else None
        value = (
            metric_number(
                next((extra[k] for k in WRITE_TOTAL_KEYS if k in extra), None),
                count=True,
            )
            if isinstance(extra, Mapping)
            else None
        )
        if value is None:
            return None
        writes.append(value)
    total = metric_sum(writes, count=True)
    return int(total) if total is not None else None


def checked_cache_writes(
    summary: Mapping[str, Any] | None, *, n_input: int | None, n_cache: int | None
) -> int | None:
    """Retained cache-write total, or None when unknown or when reads plus writes
    exceed the input. The harness writes its trajectory, so a bad count is dropped."""
    written = retained_cache_writes(summary)
    if written is not None and (n_cache or 0) + written > (n_input or 0):
        return None
    return written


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


def _without_hub_coverage(summary: Mapping[str, Any]) -> dict[str, Any]:
    """Discard the request counts when another reading replaces the hub subtotal."""
    result = dict(summary)
    for field in HUB_COVERAGE_FIELDS:
        result.pop(field, None)
    return result


def with_measured_trial_cost(
    summary: Mapping[str, Any], cost: int | float
) -> dict[str, Any]:
    """`summary` with the trial's measured cost covering every trajectory and any
    estimate cleared, as ingestion and the pricing backfill both record it."""
    result = _without_hub_coverage(summary)
    result.update(
        known_cost_usd=cost,
        cost_usd_covered_trajectories=result.get("total_trajectories", 0),
        estimated_cost_usd=None,
        estimated_trajectories=0,
        pricing_basis=None,
    )
    return result


def with_known_trial_cost(
    summary: Mapping[str, Any] | None,
    cost: int | float,
    *,
    known_cost_source: str | None = None,
    priced_requests: int | None = None,
    total_requests: int | None = None,
) -> dict[str, Any]:
    """Keep a partial amount and its own coverage, dropping any lower estimate."""
    result = _without_hub_coverage(MISSING_INVENTORY if summary is None else summary)
    covered = result.get("cost_usd_covered_trajectories", 0)
    if known_cost_source == "hub":
        covered = 0
        result["known_cost_source"] = known_cost_source
        if (
            total_requests
            and priced_requests is not None
            and 0 <= priced_requests <= total_requests
        ):
            result.update(
                priced_requests=priced_requests, total_requests=total_requests
            )
    short = max(result.get("total_trajectories", 0) - 1, 0)
    result.update(
        known_cost_usd=cost, cost_usd_covered_trajectories=min(covered, short)
    )
    result.pop("recorded_cost_scope", None)
    estimate = metric_number(result.get("estimated_cost_usd"))
    if estimate is not None and estimate * (1 + 1e-12) < cost:
        result.update(
            estimated_cost_usd=None, estimated_trajectories=0, pricing_basis=None
        )
        result.pop("pricing_sources", None)
    return result


def with_known_trial_tokens(
    summary: Mapping[str, Any], counts: Sequence[int | None]
) -> dict[str, Any]:
    """`summary` with input, cached and output *counts* known but not whole, so one
    trajectory at least is short of each: readers take full coverage for a total."""
    result = dict(summary)
    short = max(result.get("total_trajectories", 0) - 1, 0)
    for (_, field), count in zip(METRIC_FIELDS[:3], counts, strict=True):
        covered = f"{field}_covered_trajectories"
        result[covered] = min(result.get(covered, 0), short)
        if count is not None:
            result[f"known_{field}"] = count
    return result


def with_recorded_job_cost(
    summary: Mapping[str, Any] | None, cost: int | float | None
) -> dict[str, Any] | None:
    """Keep recorded aggregate currency separate from per-trajectory usage."""
    if summary is None:
        return None
    measured = metric_number(cost)
    if measured is None:
        return dict(summary)
    result = _without_hub_coverage(summary)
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
    if all(
        metric_number(s.get("known_cost_usd")) is not None
        and (
            s.get("recorded_cost_scope") == "job"
            or "total_cost_usd" in complete_metrics(s)
        )
        for s in summaries
    ):
        combined["recorded_cost_scope"] = "job"
    if any(s.get("missing_trajectory_inventory") for s in summaries):
        combined["missing_trajectory_inventory"] = True
    for field in (
        "total_trajectories",
        "observed_trajectories",
        "estimated_trajectories",
    ):
        counts = [metric_number(s.get(field, 0), count=True) for s in summaries]
        combined[field] = (
            metric_sum([value for value in counts if value is not None], count=True)
            or 0
        )
        if field == "total_trajectories" and (
            any(value is None for value in counts) or not combined[field]
        ):
            combined["missing_trajectory_inventory"] = True
    for _, field in METRIC_FIELDS:
        covered = [
            value
            for s in summaries
            if (
                value := metric_number(
                    s.get(f"{field}_covered_trajectories", 0), count=True
                )
            )
            is not None
            and metric_number(s.get(f"known_{field}"), count=field != "cost_usd")
            is not None
        ]
        combined[f"{field}_covered_trajectories"] = metric_sum(covered, count=True) or 0
    for field in (
        "estimated_cost_usd",
        *(f"known_{field}" for _, field in METRIC_FIELDS),
    ):
        known = [
            value
            for s in summaries
            if (value := metric_number(s.get(field), count=not field.endswith("usd")))
            is not None
        ]
        combined[field] = metric_sum(known, count=not field.endswith("usd"))
        if combined[field] is None and field.startswith("known_"):
            combined[f"{field.removeprefix('known_')}_covered_trajectories"] = 0
    if any(metric_number(s.get("estimated_cost_usd")) is not None for s in summaries):
        costs = [
            estimated
            if (estimated := metric_number(s.get("estimated_cost_usd"))) is not None
            else metric_number(s.get("known_cost_usd"))
            for s in summaries
        ]
        combined["estimated_cost_usd"] = metric_sum(
            [value for value in costs if value is not None]
        )
        counts = [
            metric_number(
                s.get("estimated_trajectories", 0)
                if metric_number(s.get("estimated_cost_usd")) is not None
                else s.get("cost_usd_covered_trajectories", 0),
                count=True,
            )
            for s in summaries
        ]
        combined["estimated_trajectories"] = (
            (
                metric_sum([value for value in counts if value is not None], count=True)
                or 0
            )
            if combined["estimated_cost_usd"] is not None
            else 0
        )
    bases = sorted({s["pricing_basis"] for s in summaries if s.get("pricing_basis")})
    combined["pricing_basis"] = "; ".join(bases) or None
    # Review finding shown invalid: run_groups' no-metrics fallback omits
    # `total_trajectories`, so `== 0` keeps complete cost-only jobs returning None.
    has_known_receipt = any(
        summary.get("total_trajectories") == 0
        and summary.get("missing_trajectory_inventory") is True
        and metric_number(summary.get(f"known_{field}")) is not None
        for summary in summaries
        for _, field in METRIC_FIELDS
    )
    return combined if combined["total_trajectories"] or has_known_receipt else None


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

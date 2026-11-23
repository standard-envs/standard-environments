"""Pure step-outline and result helpers for trace metrics."""

from __future__ import annotations

import json
from typing import Any

from ge_api.services.trace_tool_metrics import (
    TraceProjectionLimitExceeded,
    label_key,
    tool_errors,
)
from ge_api.services.trial_artifacts import (
    MAX_TRAJECTORY_STRUCTURE,
    trajectory_structure_budget,
)
from ge_core.harbor.trajectory_metrics import metric_number


def mapping(value: Any) -> dict[str, Any]:
    """Treat malformed optional trajectory objects as absent."""
    return value if isinstance(value, dict) else {}


def objects(value: Any) -> list[dict[str, Any]]:
    """Read dictionary entries from an optional trajectory array."""
    return (
        [item for item in value if isinstance(item, dict)]
        if isinstance(value, list)
        else []
    )


def step_results(steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Every step's observation results, decoding JSON-string observations within the
    combiner's structure budget so one embedded payload cannot balloon on decode."""
    remaining = MAX_TRAJECTORY_STRUCTURE
    results: list[dict[str, Any]] = []
    for step in steps:
        observation = step.get("observation")
        if isinstance(observation, str):
            remaining = trajectory_structure_budget(
                observation.encode("utf-8", errors="surrogatepass"), remaining
            )
            if remaining < 0:
                raise TraceProjectionLimitExceeded("projection_limit")
            try:
                observation = json.loads(observation)
            except (ValueError, RecursionError):
                observation = None
        results.extend(objects(mapping(observation).get("results")))
    return results


def trajectory_harness(document: dict[str, Any]) -> str | None:
    """The harness a trajectory names, as the per-harness registries key it."""
    name = mapping(document.get("agent")).get("name")
    return str(name) if name is not None else None


def step_outline(
    document: dict[str, Any], offset: int, limit: int
) -> list[dict[str, Any]]:
    """One row per step of a page, with no transcript text; `index` is its position."""
    harness = trajectory_harness(document)
    steps = document["steps"][offset : offset + limit]
    return [outline_row(i, step, harness) for i, step in enumerate(steps, offset)]


def outline_row(
    index: int, step: dict[str, Any], harness: str | None
) -> dict[str, Any]:
    """A step's tools, tokens and size; errors stay None if no result recorded them."""
    metrics = mapping(step.get("metrics"))
    try:
        failures = tool_errors(step_results([step]), harness)
    except TraceProjectionLimitExceeded:
        failures = None
    return {
        "index": index,
        "step_id": step.get("step_id"),
        "source": step.get("source"),
        # Review (PR 1359): no bound on a page's names. The most tool calls any of the
        # 6,035 recorded trials made is 1,328, so a page sits far under a chat's 4 MiB
        # reply limit, and a cap needs a measured reason.
        "tool_names": [
            label_key(str(call.get("function_name", "unknown")))
            for call in objects(step.get("tool_calls"))
        ],
        "prompt_tokens": metric_number(metrics.get("prompt_tokens"), count=True),
        "completion_tokens": metric_number(
            metrics.get("completion_tokens"), count=True
        ),
        "cached_tokens": metric_number(metrics.get("cached_tokens"), count=True),
        "size_chars": len(json.dumps(step)),
        "tool_errors": failures[0] if failures and failures[1] else None,
    }

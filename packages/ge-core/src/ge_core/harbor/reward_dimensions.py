"""Flatten finite Harbor rewards using the same root and step namespaces."""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Mapping
from typing import Any


def collect_reward_dimensions(
    trial_result: Mapping[str, Any],
    *,
    failed_attempt_rewrite: bool = False,
) -> tuple[dict[str, float], bool]:
    """Return finite reward dimensions and whether any explicit reward map exists."""
    dimensions: dict[str, float] = {}
    authoritative = False

    def add_rewards(record: Mapping[str, Any], namespace: str | None) -> None:
        """Validate one verifier map and add its finite, namespaced dimensions."""
        nonlocal authoritative
        verifier = record.get("verifier_result")
        if verifier is None:
            verifier = {}
        if not isinstance(verifier, Mapping):
            raise ValueError("verifier_result must be an object")
        rewards = verifier.get("rewards")
        if isinstance(rewards, Mapping):
            authoritative = True
        elif rewards is None:
            return
        else:
            raise ValueError("verifier rewards must be an object")
        for dimension, value in rewards.items():
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError("reward values must be numeric")
            try:
                number = float(value)
            except OverflowError as exc:
                raise ValueError("reward values must be finite") from exc
            if not math.isfinite(number):
                raise ValueError("reward values must be finite")
            name = str(dimension) if namespace is None else f"{namespace}/{dimension}"
            if (
                not failed_attempt_rewrite
                and name in dimensions
                and dimensions[name] != number
            ):
                raise ValueError("duplicate reward dimension has conflicting values")
            dimensions[name] = number

    add_rewards(trial_result, None)
    steps = trial_result.get("step_results") or []
    if not isinstance(steps, list):
        raise ValueError("step_results must be an array")
    step_names: list[str | None] = []
    for step in steps:
        if not isinstance(step, Mapping):
            raise ValueError("step_results entries must be objects")
        name = step.get("step_name")
        if name is not None and not isinstance(name, str):
            raise ValueError("step_name must be a string")
        step_names.append(name if name and name.strip() else None)
    counts = Counter(name for name in step_names if name is not None)
    occupied = {name for name in step_names if name is not None}
    for ordinal, (step, name) in enumerate(zip(steps, step_names, strict=True), 1):
        if name is not None and counts[name] == 1:
            namespace = name
        else:
            namespace = f"{name or 'step'}[{ordinal}]"
            while namespace in occupied:
                namespace = f"@{namespace}"
        occupied.add(namespace)
        add_rewards(step, namespace)
    return dimensions, authoritative

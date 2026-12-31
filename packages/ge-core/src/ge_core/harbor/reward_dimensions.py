"""Flatten finite Harbor rewards using the same root and step namespaces."""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Mapping, Sequence
from typing import Any

from harbor.environments.base import EgressPolicyFatalError

from ge_cli_core.harbor.seat_scores import team_rewards

_FATAL_EGRESS_ERROR = EgressPolicyFatalError.__name__


def is_fatal_egress_trial(trial_result: Mapping[str, Any]) -> bool:
    """Return whether a trial or any step recorded EgressPolicyFatalError."""
    steps = trial_result.get("step_results") or []
    if not isinstance(steps, list):
        raise ValueError("step_results must be an array")
    for record in (trial_result, *steps):
        if isinstance(record, Mapping):
            info = record.get("exception_info")
            if (
                isinstance(info, Mapping)
                and info.get("exception_type") == _FATAL_EGRESS_ERROR
            ):
                return True
    return False


def collect_reward_dimensions(
    trial_result: Mapping[str, Any],
    *,
    failed_attempt_rewrite: bool = False,
) -> tuple[dict[str, float], bool]:
    """Return the team's finite reward dimensions, which leave out declared seat
    scores, and whether any explicit reward map exists."""
    if is_fatal_egress_trial(trial_result):
        return {}, False
    steps = trial_result.get("step_results") or []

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
        for dimension, value in team_rewards(rewards).items():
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
    for step, namespace in zip(steps, step_namespaces(steps), strict=True):
        add_rewards(step, namespace)
    return dimensions, authoritative


def step_namespaces(steps: Sequence[Mapping[str, Any]]) -> list[str]:
    """Name steps in execution order, escaping repeated and absent names."""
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
    namespaces = []
    for ordinal, name in enumerate(step_names, 1):
        if name is not None and counts[name] == 1:
            namespace = name
        else:
            namespace = f"{name or 'step'}[{ordinal}]"
            while namespace in occupied:
                namespace = f"@{namespace}"
        occupied.add(namespace)
        namespaces.append(namespace)
    return namespaces

"""Validation helpers for Harbor gateway-smoke trial results."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from typing import Any


def exception_label(info: object) -> str:
    """Return a safe exception type label without raw messages or secrets."""
    if not isinstance(info, Mapping):
        return "present"
    raw = info.get("exception_type") or info.get("type")
    if not isinstance(raw, str):
        return "present"
    stripped = raw.strip()
    if not stripped:
        return "present"
    first_line = stripped.splitlines()[0]
    if (
        not first_line.isprintable()
        or "sk-" in first_line
        or any(ch.isspace() for ch in first_line)
    ):
        return "present"
    return first_line


def _numeric_reward(score: object) -> tuple[float | None, str]:
    """Convert *score* to a finite float and safe label, or None when invalid."""
    if score is None or isinstance(score, bool):
        return None, repr(score)
    if not isinstance(score, (int, float)):
        return None, f"<{type(score).__name__}>"
    try:
        numeric = float(score)
    except OverflowError:
        return None, "<int overflow>"
    if not math.isfinite(numeric):
        return None, repr(score)
    return numeric, repr(score)


def check_trial_reward(trial: Mapping[str, Any]) -> None:
    """Require an explicitly valid verifier reward of 1.0."""
    # Single-step pass/fail smokes require reward 1.0; partial scores and
    # multi-step aggregation are excluded (--judge is not the self-hosted gate).
    verifier = trial.get("verifier_result")
    rewards = verifier.get("rewards") if isinstance(verifier, Mapping) else None
    score = rewards.get("reward") if isinstance(rewards, Mapping) else None
    numeric, score_label = _numeric_reward(score)
    if trial.get("reward_valid") is False or (
        isinstance(verifier, Mapping) and verifier.get("reward_valid") is False
    ):
        raise ValueError(
            f"gateway smoke trial failed verification: reward={score_label} "
            "(reward_valid=False)"
        )
    if numeric is None or numeric != 1.0:
        raise ValueError(
            f"gateway smoke trial failed verification: reward={score_label} "
            "(expected 1.0)"
        )


def _positive_int(value: object) -> int:
    """Return *value* when it is a positive non-bool integer, else 0."""
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return value if value > 0 else 0


def trial_agent_tokens(payload: bytes) -> int:
    """Sum positive input and output tokens reported in one Harbor trial result."""
    try:
        trial = json.loads(payload)
    except (TypeError, ValueError, json.JSONDecodeError):
        return 0
    if not isinstance(trial, Mapping):
        return 0
    agent_result = trial.get("agent_result")
    if not isinstance(agent_result, Mapping):
        return 0
    total = _positive_int(agent_result.get("n_input_tokens")) + _positive_int(
        agent_result.get("n_output_tokens")
    )
    if total > 0:
        return total
    model_usage = agent_result.get("model_usage")
    if not isinstance(model_usage, Mapping):
        return 0
    usage_total = 0
    for entry in model_usage.values():
        if not isinstance(entry, Mapping):
            continue
        usage_total += max(
            _positive_int(entry.get("n_input_tokens")),
            _positive_int(entry.get("input_tokens")),
            _positive_int(entry.get("prompt_tokens")),
        ) + max(
            _positive_int(entry.get("n_output_tokens")),
            _positive_int(entry.get("output_tokens")),
            _positive_int(entry.get("completion_tokens")),
        )
    return usage_total


__all__ = ["check_trial_reward", "exception_label", "trial_agent_tokens"]

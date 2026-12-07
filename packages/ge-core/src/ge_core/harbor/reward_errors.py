"""Parse the non-numeric reward outcomes written by ``ge-rewardkit``.

Harbor requires every value in ``reward.json`` to be numeric. Ticket 016's
resilient verifier therefore writes terminal dimension failures beside it in
``reward-errors.json``. Both the local CLI gate and server ingestion consume
that sidecar; parsing it twice would let one ignore an error the other voids.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Literal

from ge_core.harbor.safe_read import read_confined_text
from ge_core.task_tree import TaskPath

REWARD_ERRORS_FILE = "reward-errors.json"
VERIFIER_REWARD_ERRORS = Path("verifier") / REWARD_ERRORS_FILE
INVALID_REWARD_DIMENSION = "__verifier__"
INVALID_REWARD_MESSAGE = "reward-errors.json is present but unreadable or malformed"


class InvalidRewardErrors(ValueError):
    """The sidecar exists but cannot be trusted as a dimension-error map."""


RewardErrorCategory = Literal["judge", "aggregate", "verifier"]
PERSISTED_REWARD_ERROR_KINDS = frozenset(
    {
        "agent",
        "aggregate",
        "jev",
        "llm",
        "pending",
        "programmatic",
        "unknown",
        "verifier",
    }
)


#: The kinds a judge records (the pinned rewardkit's LLM, agent and Jev judges), as
#: against a programmatic check or an aggregate.
JUDGE_KINDS = frozenset({"agent", "jev", "llm"})


def normalize_reward_error_kind(kind: object) -> str:
    """Return only taxonomy-safe metadata suitable for durable persistence."""
    if isinstance(kind, str) and kind in PERSISTED_REWARD_ERROR_KINDS:
        return kind
    return "unknown"


def reward_error_category(dimension: str, kind: object) -> RewardErrorCategory:
    """Classify a terminal dimension without mistaking aggregates for causes.

    ``JUDGE_KINDS`` are the only judge-side causes. ``aggregate`` is a
    dependent summary (often the top-level ``reward``) and is neutral: the
    underlying dimensions decide whether the rung lost a judge or verifier.
    Everything else fails closed as verifier evidence, including missing or
    future kinds and the reserved malformed-sidecar dimension.
    """
    if dimension == INVALID_REWARD_DIMENSION or dimension.endswith(
        f"/{INVALID_REWARD_DIMENSION}"
    ):
        return "verifier"
    if isinstance(kind, str) and kind in JUDGE_KINDS:
        return "judge"
    if kind == "aggregate":
        return "aggregate"
    return "verifier"


def parse_reward_errors(payload: object) -> dict[str, dict[str, Any]]:
    """Validate and return terminal dimension outcomes, preserving metadata."""
    if not isinstance(payload, dict):
        raise InvalidRewardErrors("reward-errors.json must contain a JSON object")

    parsed: dict[str, dict[str, Any]] = {}
    for dimension, outcome in payload.items():
        if not isinstance(dimension, str) or not dimension:
            raise InvalidRewardErrors(
                "reward-error dimensions must be non-empty strings"
            )
        if not isinstance(outcome, dict):
            raise InvalidRewardErrors(
                f"reward-error dimension {dimension!r} must contain an object"
            )
        if outcome.get("status") != "errored":
            raise InvalidRewardErrors(
                f"reward-error dimension {dimension!r} must have status 'errored'"
            )
        error = outcome.get("error")
        if not isinstance(error, str) or not error.strip():
            raise InvalidRewardErrors(
                f"reward-error dimension {dimension!r} must name its error"
            )
        attempts = outcome.get("attempts")
        if attempts is not None and (
            not isinstance(attempts, int) or isinstance(attempts, bool) or attempts < 0
        ):
            raise InvalidRewardErrors(
                f"reward-error dimension {dimension!r} has invalid attempts"
            )
        parsed[dimension] = dict(outcome)
    return parsed


def read_reward_errors(
    path: TaskPath, *, root: TaskPath | None = None
) -> dict[str, dict[str, Any]]:
    """Read one sidecar, distinguishing absence from malformed evidence."""
    read_root = root if root is not None else path.parent
    try:
        text = read_confined_text(path, root=read_root, encoding="utf-8")
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeError) as exc:
        raise InvalidRewardErrors(f"cannot read {path.name}: {exc}") from exc

    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise InvalidRewardErrors(f"{path.name} is not valid JSON: {exc.msg}") from exc
    return parse_reward_errors(payload)


def invalid_reward_errors(prefix: str | None = None) -> dict[str, dict[str, Any]]:
    """Represent an unreadable sidecar as a terminal verifier dimension."""
    dimension = (
        f"{prefix}/{INVALID_REWARD_DIMENSION}" if prefix else INVALID_REWARD_DIMENSION
    )
    return {
        dimension: {
            "status": "errored",
            "kind": "verifier",
            "error": INVALID_REWARD_MESSAGE,
            "attempts": 0,
        }
    }


def collect_reward_errors(trial_dir: TaskPath) -> dict[str, dict[str, Any]]:
    """Collect root and every step sidecar using numeric-reward namespacing.

    A present but malformed sidecar is itself terminal verifier evidence. It
    is never ignored: doing so would let surviving numeric dimensions turn an
    incomplete grade into an apparent success.
    """
    collected: dict[str, dict[str, Any]] = {}
    try:
        collected.update(
            read_reward_errors(trial_dir / VERIFIER_REWARD_ERRORS, root=trial_dir)
        )
    except InvalidRewardErrors:
        collected.update(invalid_reward_errors())

    steps_dir = trial_dir / "steps"
    if isinstance(steps_dir, Path) and steps_dir.is_symlink():
        collected.update(invalid_reward_errors("steps"))
        step_dirs = []
    else:
        try:
            step_dirs = sorted(path for path in steps_dir.iterdir() if path.is_dir())
        except FileNotFoundError:
            step_dirs = []
        except OSError:
            collected.update(invalid_reward_errors("steps"))
            step_dirs = []

    for step_dir in step_dirs:
        try:
            errors = read_reward_errors(
                step_dir / VERIFIER_REWARD_ERRORS, root=trial_dir
            )
        except InvalidRewardErrors:
            collected.update(invalid_reward_errors(step_dir.name))
            continue
        for dimension, outcome in errors.items():
            collected[f"{step_dir.name}/{dimension}"] = outcome
    return collected


__all__ = [
    "InvalidRewardErrors",
    "INVALID_REWARD_DIMENSION",
    "INVALID_REWARD_MESSAGE",
    "PERSISTED_REWARD_ERROR_KINDS",
    "REWARD_ERRORS_FILE",
    "VERIFIER_REWARD_ERRORS",
    "collect_reward_errors",
    "invalid_reward_errors",
    "normalize_reward_error_kind",
    "parse_reward_errors",
    "read_reward_errors",
    "reward_error_category",
]

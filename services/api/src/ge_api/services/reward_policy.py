"""Shared policy for presenting Harbor reward dimensions."""

from __future__ import annotations

from collections.abc import Iterable

from ge_core.models.trial import PREFERRED_REWARD_DIMENSION


def pick_reward(
    rewards: Iterable[tuple[str, float | None]],
    preferred: str = PREFERRED_REWARD_DIMENSION,
) -> tuple[str | None, float | None]:
    """Prefer *preferred* (the task's score), then `reward`, then the highest score."""
    scored = [(dimension, value) for dimension, value in rewards if value is not None]
    if not scored:
        return (None, None)
    for name in (preferred, PREFERRED_REWARD_DIMENSION):
        for dimension, value in scored:
            if dimension == name:
                return (dimension, value)
    return max(scored, key=lambda pair: pair[1])

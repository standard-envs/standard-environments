"""Shared policy for presenting Harbor reward dimensions."""

from __future__ import annotations

from collections.abc import Iterable

from ge_core.models.trial import PREFERRED_REWARD_DIMENSION


def pick_reward(
    rewards: Iterable[tuple[str, float | None]],
) -> tuple[str | None, float | None]:
    """Prefer the primary dimension, then the highest available display score."""
    scored = [(dimension, value) for dimension, value in rewards if value is not None]
    if not scored:
        return (None, None)
    for dimension, value in scored:
        if dimension == PREFERRED_REWARD_DIMENSION:
            return (dimension, value)
    return max(scored, key=lambda pair: pair[1])

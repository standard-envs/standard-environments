"""Shared policy for presenting Harbor reward dimensions."""

from __future__ import annotations

from collections.abc import Iterable

PREFERRED_REWARD_DIMENSION = "reward"
DISPLAY_REWARD_DIMENSIONS = ("mean_score", PREFERRED_REWARD_DIMENSION)


def pick_reward(
    rewards: Iterable[tuple[str, float | None]],
) -> tuple[str | None, float | None]:
    """Prefer rubric partial credit, then the primary reward, then another score."""
    scored = [(dimension, value) for dimension, value in rewards if value is not None]
    if not scored:
        return (None, None)
    for preferred in DISPLAY_REWARD_DIMENSIONS:
        for dimension, value in scored:
            if dimension == preferred:
                return (dimension, value)
    return max(scored, key=lambda pair: pair[1])

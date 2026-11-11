"""A board rebuild run to find only what a change touched: the same page builders, their
samples narrowed to the configurations a changed trial belongs to, and the result kept
as the board's stored inputs rather than a stored page."""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

import sqlalchemy as sa


@dataclass
class Follow:
    """One follow run: the evaluation-config digests that changed, the families they
    changed in, and each board it found: table, board id, `computed_at` read, inputs."""

    digests: frozenset[str]
    families: frozenset[tuple[str, str]]
    #: The changed digests and every other digest of a stored configuration holding
    #: one, so a model group whose sample left one digest is rebuilt from the rest.
    narrowing: frozenset[str] = frozenset()
    found: list[tuple[Any, UUID, Any, Any]] = field(default_factory=list)

    @property
    def held(self) -> frozenset[str]:
        """The digests a configuration must hold to be rebuilt, and so to be stored."""
        return self.narrowing or self.digests


FOLLOW: ContextVar[Follow | None] = ContextVar("analyze_follow", default=None)


def narrowed(samples: sa.CTE) -> sa.CTE:
    """*samples* limited, while a follow runs, to the configurations holding a changed
    digest now or when last stored, whole: a configuration's rounds need every sample
    of all its digests."""
    follow = FOLLOW.get()
    if follow is None:
        return samples
    held = (
        sa.select(samples.c.config_key)
        .where(samples.c.config_digest.in_(sorted(follow.held)))
        .distinct()
    )
    return (
        sa.select(samples).where(samples.c.config_key.in_(held)).cte("followed_samples")
    )

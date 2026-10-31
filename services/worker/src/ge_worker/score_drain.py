"""The score worker's activity, which projects queued changes one family per commit."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from temporalio import activity

from ge_api.services.score_projection import drain_queued, queue_waits
from ge_worker.activity_heartbeat import heartbeating
from ge_worker.workflows.score_drain import ScoreDrainInput


class ScoreDrainActivities:
    """One pass over the queue; a family that fails keeps its row and is not retried
    here, so the pass returns instead of raising."""

    def __init__(self, sessions: Any) -> None:
        """The worker's sessionmaker, from which each family takes its own commit."""
        self.sessions = sessions

    @activity.defn(name="score_drain_pass")
    async def drain(self, request: ScoreDrainInput) -> bool:
        """Project what is queued; True when a change arrived during the pass."""
        del request
        async with heartbeating():
            await drain_queued(self.sessions)
            return await queue_waits(self.sessions)

    def all(self) -> list[Callable[..., Any]]:
        """Every activity this class registers."""
        return [self.drain]


__all__ = ["ScoreDrainActivities"]

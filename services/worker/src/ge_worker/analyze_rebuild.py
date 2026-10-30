"""The control-queue activity that rebuilds one owner's marked Analyze boards."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any
from uuid import UUID

from temporalio import activity

from ge_api.services.analyze_rebuild import rebuild_owner
from ge_worker.activity_heartbeat import heartbeating
from ge_worker.workflows.analyze_rebuild import AnalyzeRebuildInput


class AnalyzeRebuildActivities:
    """One pass over an owner's boards; each board commits apart, and one that fails
    keeps its mark, so the pass returns instead of raising."""

    def __init__(self, sessions: Any) -> None:
        """The worker's sessionmaker, from which each board takes its own commit."""
        self.sessions = sessions

    @activity.defn(name="analyze_rebuild_pass")
    async def rebuild(self, request: AnalyzeRebuildInput) -> bool:
        """Rebuild the owner's marked boards; True when a mark arrived meanwhile."""
        async with heartbeating():
            return await rebuild_owner(
                self.sessions, request.kind, UUID(request.owner_id)
            )

    def all(self) -> list[Callable[..., Any]]:
        """Every activity this class registers."""
        return [self.rebuild]

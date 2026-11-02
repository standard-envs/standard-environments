"""The control-queue activity that rebuilds one owner's marked Analyze boards."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID

from temporalio import activity

from ge_api.services.analyze_rebuild import rebuild_owner
from ge_worker.activity_heartbeat import heartbeating
from ge_worker.workflows.analyze_rebuild import AnalyzeRebuildInput


class AnalyzeRebuildActivities:
    """One pass over an owner's boards; each board commits apart, and one that fails
    keeps its mark, so the pass returns instead of raising."""

    def __init__(
        self,
        sessions: Any,
        launch_watched: Callable[[str, UUID], Awaitable[bool]] | None = None,
    ) -> None:
        """The worker's sessionmaker, from which each board takes its own commit, and
        the check of an owner's watched groups, which a pass with no mark ends on."""
        self.sessions = sessions
        self.launch_watched = launch_watched

    @activity.defn(name="analyze_rebuild_pass")
    async def rebuild(self, request: AnalyzeRebuildInput) -> bool:
        """Rebuild the owner's marked boards; True when a mark arrived or a launch ran,
        since a run finishing during a launch asks of this workflow and goes unread."""
        owner = UUID(request.owner_id)
        async with heartbeating():
            again = await rebuild_owner(self.sessions, request.kind, owner)
            if not again and self.launch_watched is not None:
                again = await self.launch_watched(request.kind, owner)
            return again

    def all(self) -> list[Callable[..., Any]]:
        """Every activity this class registers."""
        return [self.rebuild]

"""The control-queue activity that rebuilds one owner's marked Analyze boards."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID

from temporalio import activity

from ge_api.services.analyze_rebuild import follow_owner_changes, rebuild_owner
from ge_api.services.public_benchmarks import refresh_listed
from ge_worker.activity_heartbeat import heartbeating
from ge_worker.workflows.analyze_rebuild import AnalyzeFollowInput, AnalyzeRebuildInput


class AnalyzeRebuildActivities:
    """One pass over an owner's boards; each board commits apart, and one that fails
    keeps its mark, so only a watched group's failed check or a listing's failed
    refresh raises, for a retry. A follow recalculates only the stored inputs a burst
    of scored trials touched."""

    def __init__(
        self,
        sessions: Any,
        launch_watched: Callable[[str, UUID], Awaitable[None]] | None = None,
    ) -> None:
        """The worker's sessionmaker, from which each board takes its own commit, and
        the check of an owner's watched groups, which a pass with no mark ends on."""
        self.sessions = sessions
        self.launch_watched = launch_watched

    @activity.defn(name="analyze_rebuild_pass")
    async def rebuild(self, request: AnalyzeRebuildInput) -> bool:
        """Rebuild the owner's marked boards; True when a mark arrived meanwhile."""
        owner = UUID(request.owner_id)
        async with heartbeating():
            again = await rebuild_owner(self.sessions, request.kind, owner)
            try:
                if not again and self.launch_watched is not None:
                    await self.launch_watched(request.kind, owner)
            finally:
                # Review (PR 1529, refresh after score-follow passes) does not hold:
                # since #1525 the score drain asks for this pass for every benchmark
                # it marked (score_projection), so a scored run reaches the listing.
                if request.kind == "benchmark":
                    await refresh_listed(self.sessions, owner)
            return again

    @activity.defn(name="analyze_follow_pass")
    async def follow(self, request: AnalyzeFollowInput) -> None:
        """Recalculate the stored inputs of the owner's boards one burst touched."""
        async with heartbeating():
            await follow_owner_changes(
                self.sessions,
                request.kind,
                UUID(request.owner_id),
                [(org, name, list(digests)) for org, name, digests in request.changes],
            )

    def all(self) -> list[Callable[..., Any]]:
        """Every activity this class registers."""
        return [self.rebuild, self.follow]

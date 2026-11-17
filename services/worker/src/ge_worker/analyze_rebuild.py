"""The control-queue activity that rebuilds one owner's marked Analyze boards."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID

from temporalio import activity
from temporalio.exceptions import ApplicationError

from ge_api.services.analyze_rebuild import rebuild_owner
from ge_api.services.pass_timing import pass_lap, timed_pass
from ge_api.services.public_benchmarks import refresh_listed
from ge_worker.activity_heartbeat import heartbeating
from ge_worker.workflows.analyze_rebuild import AnalyzeRebuildInput


class AnalyzeRebuildActivities:
    """One pass over an owner's boards, each committed apart; a board that fails keeps
    its mark and fails the pass once the rest are done, and the workflow reruns it."""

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
        """Rebuild the owner's marked boards; True when a mark arrived meanwhile. A
        failed step raises a non-retryable error; the workflow waits and reruns it."""
        owner = UUID(request.owner_id)
        with timed_pass(request.kind, owner) as tally:
            async with heartbeating():
                rebuilt = await rebuild_owner(self.sessions, request.kind, owner)
                tally.counts["again"] = int(rebuilt.again)
                try:
                    # Review (PR 04, a failed pass still launches watched groups) does
                    # not hold: main did too, a watched group on a marked board raises
                    # instead of launching, and a launched group's digest skips it on
                    # the rerun.
                    if not rebuilt.again and self.launch_watched is not None:
                        with pass_lap("watched"):
                            await self.launch_watched(request.kind, owner)
                finally:
                    # Review (PR 1529, refresh after score-follow passes) does not hold:
                    # since #1525 the score drain asks for this pass for every benchmark
                    # it marked (score_projection), so a scored run reaches the listing.
                    if request.kind == "benchmark":
                        with pass_lap("listing"):
                            await refresh_listed(self.sessions, owner)
                if rebuilt.failed:
                    raise ApplicationError(
                        "a rebuild step failed and kept its marks",
                        type="AnalyzeRebuildStepFailed",
                        non_retryable=True,
                    )
                return rebuilt.again

    def all(self) -> list[Callable[..., Any]]:
        """Every activity this class registers."""
        return [self.rebuild]

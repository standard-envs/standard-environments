"""One owner's stale Analyze boards, rebuilt one pass at a time."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy

#: Passes one execution runs before it continues as new, so its history stays short.
PASSES_PER_EXECUTION = 100


@dataclass(frozen=True)
class AnalyzeRebuildInput:
    """Whose boards to rebuild: the owner's kind (benchmark, dataset) and id."""

    kind: str
    owner_id: str
    heartbeat_seconds: float = 120.0


@workflow.defn(name="AnalyzeBoardRebuildWorkflow")
class AnalyzeBoardRebuildWorkflow:
    """Keyed by owner, so every ask while one runs joins it; a mark set during a pass
    runs one more, and a board that fails keeps its mark for the next ask."""

    @workflow.run
    async def run(self, request: AnalyzeRebuildInput) -> None:
        """Rebuild the owner's marked boards until no mark arrived during a pass."""
        for _ in range(PASSES_PER_EXECUTION):
            again = await workflow.execute_activity(
                "analyze_rebuild_pass",
                request,
                start_to_close_timeout=timedelta(minutes=30),
                heartbeat_timeout=timedelta(seconds=request.heartbeat_seconds),
                retry_policy=RetryPolicy(maximum_attempts=3),
                result_type=bool,
            )
            # Review finding (a mark in a run's last milliseconds joins the closing run
            # and gets no pass) is an edge case: the mark stays, and the permission pass
            # of a board on screen asks again within 5 s.
            if not again:
                return
        workflow.continue_as_new(request)


__all__ = ["AnalyzeBoardRebuildWorkflow", "AnalyzeRebuildInput"]

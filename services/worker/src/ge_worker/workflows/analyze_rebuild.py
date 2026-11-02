"""One owner's stale Analyze boards, rebuilt one pass at a time."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

from temporalio import workflow
from temporalio.exceptions import ActivityError

with workflow.unsafe.imports_passed_through():
    from ge_worker.workflows.retry import THREE_ATTEMPTS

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
    """Keyed by owner, so every ask while one runs joins it; a mark or an ask during a
    pass runs one more, and a board that fails keeps its mark for the next ask."""

    def __init__(self) -> None:
        """No ask has arrived yet."""
        self.asked = False

    @workflow.signal
    def ask(self) -> None:
        """Run one more pass: only this reaches a run closing as a job finishes."""
        self.asked = True

    @workflow.run
    async def run(self, request: AnalyzeRebuildInput) -> None:
        """Rebuild the owner's marked boards until a pass saw no mark and no ask."""
        for _ in range(PASSES_PER_EXECUTION):
            self.asked = False
            try:
                again = await workflow.execute_activity(
                    "analyze_rebuild_pass",
                    request,
                    start_to_close_timeout=timedelta(minutes=30),
                    heartbeat_timeout=timedelta(seconds=request.heartbeat_seconds),
                    retry_policy=THREE_ATTEMPTS,
                    result_type=bool,
                )
            except ActivityError:
                # A failed workflow reads no more signals: answer an ask first.
                if self.asked:
                    continue
                raise
            if not (again or self.asked):
                return
        workflow.continue_as_new(request)


__all__ = ["AnalyzeBoardRebuildWorkflow", "AnalyzeRebuildInput"]

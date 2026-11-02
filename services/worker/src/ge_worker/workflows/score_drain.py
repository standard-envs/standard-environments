"""Queued score changes, projected one pass at a time on the score worker."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

from temporalio import workflow

with workflow.unsafe.imports_passed_through():
    from ge_worker.workflows.retry import THREE_ATTEMPTS

#: Passes one execution runs before it continues as new, so its history stays short.
PASSES_PER_EXECUTION = 100


@dataclass(frozen=True)
class ScoreDrainInput:
    """How often the pass must report that it is still alive."""

    heartbeat_seconds: float = 120.0


@workflow.defn(name="ScoreDrainWorkflow")
class ScoreDrainWorkflow:
    """One per deployment, so every ask while it runs joins it; a change arriving
    during a pass runs one more, and a failed family keeps its row for later."""

    @workflow.run
    async def run(self, request: ScoreDrainInput) -> None:
        """Project queued changes until a pass leaves none waiting."""
        for _ in range(PASSES_PER_EXECUTION):
            again = await workflow.execute_activity(
                "score_drain_pass",
                start_to_close_timeout=timedelta(minutes=30),
                heartbeat_timeout=timedelta(seconds=request.heartbeat_seconds),
                retry_policy=THREE_ATTEMPTS,
                result_type=bool,
            )
            if not again:
                return
        workflow.continue_as_new(request)


__all__ = ["ScoreDrainInput", "ScoreDrainWorkflow"]

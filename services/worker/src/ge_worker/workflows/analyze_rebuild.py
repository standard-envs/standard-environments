"""One owner's stale Analyze boards, rebuilt one pass at a time."""

from __future__ import annotations

from contextlib import suppress
from dataclasses import dataclass
from datetime import timedelta

from temporalio import workflow
from temporalio.exceptions import ActivityError

with workflow.unsafe.imports_passed_through():
    from ge_worker.workflows.retry import THREE_ATTEMPTS

#: Passes one execution runs before it continues as new, so its history stays short.
PASSES_PER_EXECUTION = 100
#: Passes a run begun after HISTORY_CHECK runs before a rollover. Run ee2ed085
#: (2026-11-15) had a history of about 1.2 million events, likely behind its failures.
PASSES_WITH_HISTORY_CHECK = 50
#: The wait after each pass, so a run's job ends share the next one. 207 production
#: passes on RandomBench, the largest owner, took a median 36 s and at most 272 s.
REBUILD_GAP = timedelta(seconds=30)
#: Runs begun before the gap replay the path they took, with no timer.
GAPPED_PASSES = "analyze-rebuild-gap"
#: Runs begun after this marker continue as new when Temporal suggests it.
HISTORY_CHECK = "analyze-rebuild-history-check"


@dataclass(frozen=True)
class AnalyzeRebuildInput:
    """Whose boards to rebuild: the owner's kind (benchmark, dataset) and id."""

    kind: str
    owner_id: str
    heartbeat_seconds: float = 120.0


@workflow.defn(name="AnalyzeBoardRebuildWorkflow")
class AnalyzeBoardRebuildWorkflow:
    """Keyed by owner, so an ask while one runs joins it for one pass more after the
    gap; a failed board keeps its mark, and a run's last job skips what gap is left."""

    def __init__(self) -> None:
        """No ask has arrived yet."""
        self.asked = False
        self.run_finished = False

    @workflow.signal
    def ask(self, run_finished: bool = False) -> None:
        """Run one more pass: only this reaches a run closing as a job finishes."""
        self.asked = True
        self.run_finished = self.run_finished or run_finished

    async def _wait_out_the_gap(self) -> None:
        """Stay open through the gap, so an ask joins this run instead of starting one
        that would pass at once; a run finishing ends the wait."""
        with suppress(TimeoutError):
            await workflow.wait_condition(
                lambda: self.run_finished, timeout=REBUILD_GAP
            )

    @workflow.run
    async def run(self, request: AnalyzeRebuildInput) -> None:
        """Rebuild the owner's marked boards until a pass and its gap saw no mark and no
        ask."""
        gapped = workflow.patched(GAPPED_PASSES)
        history_check_enabled = workflow.patched(HISTORY_CHECK)
        passes = (
            PASSES_WITH_HISTORY_CHECK if history_check_enabled else PASSES_PER_EXECUTION
        )
        for index in range(passes):
            # Only a pass after the first runs with a mark or ask pending. A run that
            # rolls over here starts its next pass at once, which reads the marks.
            if (
                history_check_enabled
                and index
                and workflow.info().is_continue_as_new_suggested()
            ):
                workflow.continue_as_new(request)
            # Review finding (PR 1525, a starting run-finished ask is lost here) does
            # not hold: that ask's pass runs next, with no gap before it, and reads
            # the job.
            self.asked = False
            self.run_finished = False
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
            if gapped:
                await self._wait_out_the_gap()
            if not (again or self.asked):
                return
        workflow.continue_as_new(request)


__all__ = [
    "AnalyzeBoardRebuildWorkflow",
    "AnalyzeRebuildInput",
]

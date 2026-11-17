"""One owner's stale Analyze boards, rebuilt one pass at a time."""

from __future__ import annotations

from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import timedelta

from temporalio import workflow
from temporalio.exceptions import ActivityError

with workflow.unsafe.imports_passed_through():
    from ge_worker.workflows.retry import THREE_ATTEMPTS

#: Passes one execution runs before it continues as new, so its history stays short.
PASSES_PER_EXECUTION = 100
#: The wait after each pass, so a run's job ends share the next one. 207 production
#: passes on RandomBench, the largest owner, took a median 36 s and at most 272 s.
REBUILD_GAP = timedelta(seconds=30)
#: A timer's range: protobuf's Duration ends at 315,576,000,000 s, and a doubled wait
#: past it waits for an ask with no timer, since `timedelta` overflows soon after.
LONGEST_TIMER = timedelta(seconds=315_576_000_000)
#: Runs begun before the gap replay the path they took, with no timer.
GAPPED_PASSES = "analyze-rebuild-gap"
#: Patch id prefix; each pass appends its number (see `_handed_over`).
SUGGESTED_HAND_OVER = "analyze-rebuild-suggested-hand-over"
#: Gates the wait after a failed pass, so a run begun before it replays its old path.
FAILED_PASS_WAIT = "analyze-rebuild-failed-pass-wait"


@dataclass(frozen=True)
class AnalyzeRebuildInput:
    """Whose boards to rebuild: the owner's kind (benchmark, dataset) and id, and the
    passes failed in a row, kept across continue-as-new so the wait still doubles."""

    kind: str
    owner_id: str
    heartbeat_seconds: float = 120.0
    failed_passes: int = 0


@workflow.defn(name="AnalyzeBoardRebuildWorkflow")
class AnalyzeBoardRebuildWorkflow:
    """Keyed by owner: an ask joins the running pass for one more after the gap, a
    failed pass reruns after a doubling wait, and a run's last job skips the gap."""

    def __init__(self) -> None:
        """No ask has arrived yet."""
        self.asked = False
        self.run_finished = False

    @workflow.signal
    def ask(self, run_finished: bool = False) -> None:
        """Run one more pass: only this reaches a run closing as a job finishes."""
        self.asked = True
        self.run_finished = self.run_finished or run_finished

    @staticmethod
    def _handed_over(passes: int) -> bool:
        """True once the server suggests continuing as new, whatever filled the history.
        A patch id per pass lets a run begun earlier adopt it at its next live pass."""
        return workflow.info().is_continue_as_new_suggested() and workflow.patched(
            f"{SUGGESTED_HAND_OVER}/{passes}"
        )

    async def _wait_out_the_gap(self) -> None:
        """Stay open through the gap, so an ask joins this run instead of starting one
        that would pass at once; a run finishing ends the wait."""
        with suppress(TimeoutError):
            await workflow.wait_condition(
                lambda: self.run_finished, timeout=REBUILD_GAP
            )

    async def _wait_after_failure(self, failed: int) -> None:
        """Wait `REBUILD_GAP`, doubled for each earlier failed pass in a row, before the
        pass runs again; an ask ends it, and past the longest timer only an ask does."""
        doubled = 2 ** (failed - 1)
        endless = doubled > LONGEST_TIMER / REBUILD_GAP
        with suppress(TimeoutError):
            await workflow.wait_condition(
                lambda: self.asked, timeout=None if endless else REBUILD_GAP * doubled
            )

    @workflow.run
    async def run(self, request: AnalyzeRebuildInput) -> None:
        """Run passes over the owner's marked boards until one does not fail and no mark
        or ask arrives during it or its gap."""
        gapped = workflow.patched(GAPPED_PASSES)
        retried = workflow.patched(FAILED_PASS_WAIT)
        failed = request.failed_passes
        for passes in range(PASSES_PER_EXECUTION):
            # The next execution opens with a pass, which answers any ask pending here.
            # A suggestion on a fresh run's first task cannot loop with no pass:
            # that task holds four events. Asks inside one pass or gap grow the run
            # unread, since no workflow code can refuse a signal mid-pass.
            if self._handed_over(passes):
                break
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
                # A failed step or three failed tries left a mark owed: wait, rerun.
                # Review (PR 04, a permanent error now loops) does not hold: point 9
                # reruns every failed pass, each logs a WARNING, and the doubling wait
                # makes a lasting failure rarer each time, until an ask or a write.
                # A run begun before the wait adopts it at its first live failure;
                # a patch id per pass keeps an older history's failure replaying.
                retried = retried or workflow.patched(f"{FAILED_PASS_WAIT}/{passes}")
                if retried:
                    failed += 1
                    await self._wait_after_failure(failed)
                    continue
                # A failed workflow reads no more signals: answer an ask first.
                if self.asked:
                    continue
                raise
            failed = 0
            if gapped:
                await self._wait_out_the_gap()
            if not (again or self.asked):
                return
        workflow.continue_as_new(
            replace(request, failed_passes=failed) if retried else request
        )


__all__ = [
    "AnalyzeBoardRebuildWorkflow",
    "AnalyzeRebuildInput",
]

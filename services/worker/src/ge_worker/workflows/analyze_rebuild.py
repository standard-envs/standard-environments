"""One owner's stale Analyze boards, rebuilt one pass at a time."""

from __future__ import annotations

from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import timedelta
from itertools import count

from temporalio import workflow
from temporalio.exceptions import ActivityError, is_cancelled_exception

with workflow.unsafe.imports_passed_through():
    from ge_worker.workflows.retry import THREE_ATTEMPTS, wait_after_failure

#: The wait after each pass, so a run's job ends share the next one. 207 production
#: passes on RandomBench, the largest owner, took a median 36 s and at most 272 s.
# Review (PR 04a, this and `FIRST_FAILURE_WAIT` state one 30 s fact) does not hold: this
# gap batches job ends after a clean pass, the other backs off a failed one in both
# workflows; they are equal by choice, and changing one need not change the other.
REBUILD_GAP = timedelta(seconds=30)
#: Runs begun before the gap replay the path they took, with no timer.
GAPPED_PASSES = "analyze-rebuild-gap"
#: Patch id prefix; each pass appends its number (see `_handed_over`).
SUGGESTED_HAND_OVER = "analyze-rebuild-suggested-hand-over"
#: Events above which a run continues as new, server suggestion or not. Measured
#: 2026-11-20: runs of 1,350 to 4,200 events took 5 to 10 s per task (TMPRL1101).
HISTORY_BOUND = 1000
#: Patch id prefix for the history bound; each pass appends its number.
#: 2026-11-20: one rebuild run passed event 4000 before its next pass; the cause is not proven.
HISTORY_HAND_OVER = "analyze-rebuild-history-hand-over"
#: Gates the wait after a failed pass, so a run begun before it replays its old path;
#: with `/<pass>` appended, such a run adopts the wait at its first live failure.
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

    @staticmethod
    def _past_history_bound(passes: int) -> bool:
        """True once this run's history passes `HISTORY_BOUND`, suggested or not. A patch
        id per pass lets a run begun earlier adopt it at its next live pass and replay."""
        return workflow.info().get_current_history_length() > HISTORY_BOUND and (
            workflow.patched(f"{HISTORY_HAND_OVER}/{passes}")
        )

    async def _wait_out_the_gap(self) -> None:
        """Stay open through the gap, so an ask joins this run instead of starting one
        that would pass at once; a run finishing ends the wait."""
        with suppress(TimeoutError):
            await workflow.wait_condition(
                lambda: self.run_finished, timeout=REBUILD_GAP
            )

    async def _wait_after_failure(self, failed: int) -> None:
        """The shared wait before a failed pass runs again (`retry.wait_after_failure`),
        which an ask to this run ends."""
        await wait_after_failure(failed, lambda: self.asked)

    @workflow.run
    async def run(self, request: AnalyzeRebuildInput) -> None:
        """Run passes over the owner's marked boards until one does not fail and no mark
        or ask arrives during it or its gap."""
        gapped = workflow.patched(GAPPED_PASSES)
        retried = workflow.patched(FAILED_PASS_WAIT)
        failed = request.failed_passes
        # Review (headless, replay of 100-pass continue-as-new) stands: ContinueAsNew is
        # terminal and closes its run, so no open workflow history holds one; passes
        # 0..99 emit identical activity/timer commands, and pass 101 runs live.
        for passes in count():
            # The next execution opens with a pass, which answers any ask pending here.
            # A suggestion on a fresh run's first task cannot loop with no pass:
            # that task holds four events. Asks inside one pass or gap grow the run
            # unread, since no workflow code can refuse a signal mid-pass.
            if self._handed_over(passes) or self._past_history_bound(passes):
                workflow.continue_as_new(
                    replace(request, failed_passes=failed) if retried else request
                )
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
            except ActivityError as error:
                # A cancelled run ends, before any wait or the old path's ask check.
                if is_cancelled_exception(error):
                    raise
                # A failed step or three failed tries left a mark owed: wait, rerun.
                # Review (PR 04, a permanent error now loops) does not hold: point 9
                # reruns every failed pass, each logs a WARNING, and the doubling wait
                # makes a lasting failure rarer each time, until an ask or a write.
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


__all__ = [
    "AnalyzeBoardRebuildWorkflow",
    "AnalyzeRebuildInput",
]

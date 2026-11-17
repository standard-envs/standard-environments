"""Queued score changes, projected one pass at a time on the score worker."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import timedelta

from temporalio import workflow
from temporalio.exceptions import ActivityError, is_cancelled_exception

with workflow.unsafe.imports_passed_through():
    from ge_worker.workflows.retry import THREE_ATTEMPTS, wait_after_failure

#: Passes one execution runs before it continues as new, so its history stays short.
PASSES_PER_EXECUTION = 100
#: Gates the ask, the failed-pass wait and the suggested hand-over: a run begun before
#: them replays its old path, and with `/<pass>` adopts them at its next live pass.
ASKS_AND_FAILED_PASS_WAIT = "score-drain-asks-and-failed-pass-wait"


@dataclass(frozen=True)
class ScoreDrainInput:
    """How often the pass must report that it is still alive, and the passes failed in
    a row, kept across continue-as-new so the wait still doubles."""

    heartbeat_seconds: float = 120.0
    failed_passes: int = 0


@workflow.defn(name="ScoreDrainWorkflow")
class ScoreDrainWorkflow:
    """One per deployment, so every ask while it runs joins it; a change or an ask
    arriving during a pass runs one more, and a failed pass reruns after a wait."""

    def __init__(self) -> None:
        """No ask has arrived yet."""
        self.asked = False

    @workflow.signal
    def ask(self) -> None:
        """Run one more pass: each start that joins this run sends it."""
        self.asked = True

    @workflow.run
    async def run(self, request: ScoreDrainInput) -> None:
        """Project queued changes until a pass does not fail, leaves none waiting, and
        no ask arrived during it."""
        adopted = workflow.patched(ASKS_AND_FAILED_PASS_WAIT)

        def adopt(passes: int) -> bool:
            """Whether this run takes the asks, the wait and the hand-over; a run begun
            before them takes them from this pass on."""
            nonlocal adopted
            adopted = adopted or workflow.patched(
                f"{ASKS_AND_FAILED_PASS_WAIT}/{passes}"
            )
            return adopted

        failed = request.failed_passes
        for passes in range(PASSES_PER_EXECUTION):
            # Asks grow the history without spending passes, so the server's suggestion
            # hands over too; the next execution opens with a pass that answers them.
            if workflow.info().is_continue_as_new_suggested() and adopt(passes):
                break
            self.asked = False
            try:
                again = await workflow.execute_activity(
                    "score_drain_pass",
                    start_to_close_timeout=timedelta(minutes=30),
                    heartbeat_timeout=timedelta(seconds=request.heartbeat_seconds),
                    retry_policy=THREE_ATTEMPTS,
                    result_type=bool,
                )
            except ActivityError as error:
                # A cancelled run ends; three failed tries left changes queued, so wait
                # and run the pass again.
                # Review (PR 04a, each commit's ask ends the wait) does not hold: an
                # ask is new work (design point 4), and on main a failed run let the
                # next commit start a new one at once: no ask passes sooner than before.
                if is_cancelled_exception(error) or not adopt(passes):
                    raise
                failed += 1
                await wait_after_failure(failed, lambda: self.asked)
                continue
            failed = 0
            # An ask may arrive after the pass's last read, even as the run closes.
            if not (again or (self.asked and adopt(passes))):
                return
        workflow.continue_as_new(replace(request, failed_passes=failed))


__all__ = ["ScoreDrainInput", "ScoreDrainWorkflow"]

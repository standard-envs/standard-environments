"""One deployment's gateway cleanup, run one pass at a time."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import timedelta

from temporalio import workflow
from temporalio.exceptions import ActivityError, is_cancelled_exception

with workflow.unsafe.imports_passed_through():
    from ge_worker.workflows.retry import THREE_ATTEMPTS, wait_after_failure


@dataclass(frozen=True)
class GatewayCleanupInput:
    """How often the pass must report that it is still alive, and the passes failed in
    a row, kept across continue-as-new so the wait still doubles."""

    heartbeat_seconds: float = 120.0
    failed_passes: int = 0


@workflow.defn(name="GatewayCleanupWorkflow")
class GatewayCleanupWorkflow:
    """One per deployment, so every ask while it runs joins it: an ask arriving during a
    pass runs one more, and a pass that left work refused reruns after a wait."""

    def __init__(self) -> None:
        """No ask has arrived yet."""
        self.asked = False

    @workflow.signal
    def ask(self) -> None:
        """Run one more pass: each start that joins this run sends it."""
        self.asked = True

    @workflow.run
    async def run(self, request: GatewayCleanupInput) -> None:
        """Clean until a pass leaves nothing refused and no ask arrived during it."""
        failed = request.failed_passes
        # Review (headless, replay of 100-pass continue-as-new) stands: ContinueAsNew is
        # terminal and closes its run, so no open workflow history holds one; passes
        # 0..99 emit identical activity/timer commands, and pass 101 runs live.
        while True:
            # Asks grow the history without spending passes, so the server's suggestion
            # hands over; the next execution opens with a pass that answers them.
            if workflow.info().is_continue_as_new_suggested():
                # Review (2026-11-19), shown invalid: main already handed over here on
                # the suggestion (break, then continue_as_new), so replay issues the
                # same command and no patch is needed.
                workflow.continue_as_new(replace(request, failed_passes=failed))
            self.asked = False
            try:
                await workflow.execute_activity(
                    "gateway_cleanup_pass",
                    start_to_close_timeout=timedelta(minutes=30),
                    heartbeat_timeout=timedelta(seconds=request.heartbeat_seconds),
                    retry_policy=THREE_ATTEMPTS,
                )
            except ActivityError as error:
                # A cancel ends the run; a pass that left a refusal waits, then reruns.
                if is_cancelled_exception(error):
                    raise
                # Review (a row no deployment clears doubles the wait to hours) does not
                # hold: each worker's orphan reconcile asks, which ends the wait
                # (`test_an_ask_ends_the_wait_after_a_refused_pass_at_once`).
                failed += 1
                await wait_after_failure(failed, lambda: self.asked)
                continue
            failed = 0
            # An ask may arrive after the pass's last read, even as the run closes.
            if not self.asked:
                return


__all__ = ["GatewayCleanupInput", "GatewayCleanupWorkflow"]

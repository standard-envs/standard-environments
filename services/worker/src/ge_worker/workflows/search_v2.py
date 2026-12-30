"""One Search v2 builder per deployment on the control queue."""

from __future__ import annotations

from datetime import timedelta
from itertools import count

from temporalio import workflow
from temporalio.exceptions import ActivityError, is_cancelled_exception

with workflow.unsafe.imports_passed_through():
    from ge_worker.workflows.retry import ONE_ATTEMPT, RESTART_SAFE, wait_after_failure

#: Patch id guarding the 60 s batch gap and backoff for pre-patch replay histories.
BATCHED_BACKOFF_PATCH = "search-v2-batched-backoff-v1"
#: Wait before a build so a burst of catalog changes shares one snapshot.
# polling-allowed: event-batch SearchV2IndexWorkflow.run one wait after an ask
BUILD_GAP = timedelta(seconds=60)
#: Minimum gap after a failed build so asks cannot tight-loop retries.
FAILED_BUILD_GAP = timedelta(minutes=2)


@workflow.defn
class SearchV2IndexWorkflow:
    """Coalesce change bursts into one build and back off exponentially on failure."""

    def __init__(self) -> None:
        """Start with one pending pass."""
        self.asked = True

    @workflow.signal
    def ask(self) -> None:
        """Remember changes committed during the gap or an active build."""
        self.asked = True

    @workflow.run
    async def run(self, failed_passes: int = 0) -> None:
        """Wait out the batch gap and build until a pass lands with no new ask."""
        if not workflow.patched(BATCHED_BACKOFF_PATCH):
            while self.asked:
                if workflow.info().is_continue_as_new_suggested():
                    workflow.continue_as_new()
                self.asked = False
                await workflow.execute_activity(
                    "search_v2_build",
                    start_to_close_timeout=timedelta(minutes=30),
                    heartbeat_timeout=timedelta(minutes=2),
                    retry_policy=RESTART_SAFE,
                )
            return
        failed = failed_passes
        for _ in count():
            if workflow.info().is_continue_as_new_suggested():
                workflow.continue_as_new(failed)
            await workflow.sleep(FAILED_BUILD_GAP if failed else BUILD_GAP)
            # Every ask before this line is served by the snapshot about to be read.
            self.asked = False
            try:
                await workflow.execute_activity(
                    "search_v2_build",
                    start_to_close_timeout=timedelta(minutes=30),
                    heartbeat_timeout=timedelta(minutes=2),
                    retry_policy=ONE_ATTEMPT,
                )
            except ActivityError as error:
                if is_cancelled_exception(error):
                    raise
                failed += 1
                await wait_after_failure(failed, lambda: self.asked)
                continue
            failed = 0
            if not self.asked:
                return

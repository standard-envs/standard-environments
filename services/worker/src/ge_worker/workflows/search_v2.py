"""One Search v2 builder per deployment on the control queue."""

from datetime import timedelta

from temporalio import workflow

with workflow.unsafe.imports_passed_through():
    from ge_worker.workflows.retry import RESTART_SAFE


@workflow.defn
class SearchV2IndexWorkflow:
    """Coalesce requests while a worker builds the current snapshot."""

    def __init__(self) -> None:
        """Start with one pending pass."""
        self.asked = True

    @workflow.signal
    def ask(self) -> None:
        """Remember changes committed during an activity."""
        self.asked = True

    @workflow.run
    async def run(self) -> None:
        """Build again when a signal may have arrived after the snapshot."""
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

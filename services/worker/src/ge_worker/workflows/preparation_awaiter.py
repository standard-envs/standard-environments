"""One awaiter per shared image build: it waits for the build, not each job."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy

with workflow.unsafe.imports_passed_through():
    from ge_worker.workflows.payloads import AwaiterInput, AwaiterOutcome

#: An unreachable build cluster is retried for as long as it takes, never failed.
_FOREVER = RetryPolicy(
    initial_interval=timedelta(seconds=5),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(minutes=2),
)
#: A build lasts at most its 45-minute attempt; a dataset publish can run longer.
_AWAIT = timedelta(hours=24)
_SHORT = timedelta(minutes=10)
#: Between a build attempt that failed because of us and the next one.
RESTART_BACKOFF = timedelta(minutes=2)


def awaiter_workflow_id(deployment: str, workflow_id: str) -> str:
    """The one awaiter a deployment has per build, since each waits on its own row."""
    return f"await-{deployment}-{workflow_id}"


@workflow.defn(name="PreparationAwaiterWorkflow")
class PreparationAwaiterWorkflow:
    """The one workflow that awaits a shared build and settles every row on it."""

    @workflow.run
    async def run(self, request: AwaiterInput) -> str:
        """Await the build, then settle every waiting row at once; restart an attempt
        that failed because of us after one backoff."""
        heartbeat = timedelta(seconds=request.heartbeat_seconds)
        while True:
            outcome: AwaiterOutcome = await workflow.execute_activity(
                "preparation_await",
                request,
                start_to_close_timeout=_AWAIT,
                heartbeat_timeout=heartbeat,
                retry_policy=_FOREVER,
                result_type=AwaiterOutcome,
            )
            if outcome.verdict != "restart":
                await workflow.execute_activity(
                    "preparation_settle",
                    replace(request, outcome=outcome),
                    start_to_close_timeout=_SHORT,
                    heartbeat_timeout=heartbeat,
                    retry_policy=_FOREVER,
                )
                return outcome.verdict
            # One shared backoff per failed build attempt, not a look per job.
            await workflow.sleep(RESTART_BACKOFF)
            run_id: str | None = await workflow.execute_activity(
                "preparation_restart",
                replace(request, outcome=outcome),
                start_to_close_timeout=_SHORT,
                heartbeat_timeout=heartbeat,
                retry_policy=_FOREVER,
            )
            if run_id is None:
                return "superseded"
            request = replace(request, run_id=run_id)


__all__ = [
    "RESTART_BACKOFF",
    "PreparationAwaiterWorkflow",
    "awaiter_workflow_id",
]

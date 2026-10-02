"""One demand-driven runner build per provider, repository and toolchain."""

from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy

with workflow.unsafe.imports_passed_through():
    from ge_core.runner_images import (
        RUNNER_PREPARATION_DEADLINE,
        RunnerImagePublication,
        RunnerImageRequest,
    )


@workflow.defn
class RunnerImageWorkflow:
    """Shared preparation survives callers and build-worker restarts."""

    @workflow.run
    async def run(self, request: RunnerImageRequest) -> RunnerImagePublication:
        """Reuse a verified publication or build it with bounded retries."""
        return await workflow.execute_activity(
            "runner_image_prepare",
            request,
            start_to_close_timeout=timedelta(minutes=30),
            schedule_to_close_timeout=RUNNER_PREPARATION_DEADLINE,
            heartbeat_timeout=timedelta(minutes=2),
            retry_policy=RetryPolicy(
                initial_interval=timedelta(minutes=5),
                maximum_interval=timedelta(minutes=5),
                maximum_attempts=3,
            ),
            result_type=RunnerImagePublication,
        )


@workflow.defn
class RunnerPublicationWorkflow:
    """Keep signed receipts beyond completed-history retention."""

    def __init__(self) -> None:
        """Store receipt data; consumers verify signatures outside this workflow."""
        self._publication: RunnerImagePublication | None = None

    @workflow.run
    async def run(self, publication: RunnerImagePublication) -> None:
        """A live workflow preserves its receipt until explicitly retired."""
        self.record(publication)
        await workflow.wait_condition(lambda: False)

    @workflow.signal
    def record(self, publication: RunnerImagePublication) -> None:
        """Bind every update to this exact provider, repository and contract."""
        if publication.request.publication_workflow_id != workflow.info().workflow_id:
            raise ValueError("runner receipt belongs to another publication workflow")
        self._publication = publication

    @workflow.query
    def publication(self) -> RunnerImagePublication | None:
        """Read-only verification never starts a build or changes its authority."""
        return self._publication

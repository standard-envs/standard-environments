"""One repository's default-branch eval sets refreshed from a webhook event."""

from __future__ import annotations

from datetime import timedelta

from temporalio import workflow
from temporalio.exceptions import ActivityError, is_cancelled_exception

with workflow.unsafe.imports_passed_through():
    from ge_worker.workflows.retry import THREE_ATTEMPTS


@workflow.defn(name="RepoSnapshotWorkflow")
class RepoSnapshotWorkflow:
    """Refreshes one source's stored snapshot on the import queue."""

    def __init__(self) -> None:
        """No event has asked for another pass yet."""
        self.asked = False

    @workflow.signal
    def ask(self) -> None:
        """Read the source again after this pass: a later event marked it stale."""
        self.asked = True

    @workflow.run
    async def run(self, source_id: str) -> None:
        """Read the source's default branch until no event waits for another pass."""
        while True:
            self.asked = False
            try:
                await workflow.execute_activity(
                    "repo_snapshot_refresh",
                    source_id,
                    start_to_close_timeout=timedelta(minutes=15),
                    retry_policy=THREE_ATTEMPTS,
                )
            except ActivityError as error:
                # A cancelled run ends; a failed one serves the ask already delivered.
                if is_cancelled_exception(error) or not self.asked:
                    raise
            if not self.asked:
                return


__all__ = ["RepoSnapshotWorkflow"]

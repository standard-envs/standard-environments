"""One repository's default-branch eval sets refreshed from a webhook event."""

from __future__ import annotations

from datetime import timedelta

from temporalio import workflow

with workflow.unsafe.imports_passed_through():
    from ge_worker.workflows.retry import THREE_ATTEMPTS


@workflow.defn(name="RepoSnapshotWorkflow")
class RepoSnapshotWorkflow:
    """Refreshes one source's stored snapshot on the import queue."""

    @workflow.run
    async def run(self, source_id: str) -> None:
        """Read the source's default branch and store its sets."""
        await workflow.execute_activity(
            "repo_snapshot_refresh",
            source_id,
            start_to_close_timeout=timedelta(minutes=15),
            retry_policy=THREE_ATTEMPTS,
        )


__all__ = ["RepoSnapshotWorkflow"]

"""A sandbox-safe stand-in for `DatasetImagesWorkflow`: only temporalio imports."""

from __future__ import annotations

from typing import Any

from temporalio import workflow


@workflow.defn(name="DatasetImagesWorkflow")
class RecordingImagesWorkflow:
    @workflow.run
    async def run(self, request: dict[str, Any]) -> str:
        return str(request["dataset"])


@workflow.defn(name="DatasetCliRunFollowupWorkflow")
class RecordingFollowupWorkflow:
    """Stand-in that records the run the publication handed it."""

    @workflow.run
    async def run(self, run_id: str) -> str:
        """Return the run ID supplied by the publication."""
        return run_id

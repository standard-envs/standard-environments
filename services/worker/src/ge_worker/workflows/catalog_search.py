"""One builder per catalog change burst for the catalog search index."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

from temporalio import workflow

with workflow.unsafe.imports_passed_through():
    from ge_worker.workflows.retry import RESTART_SAFE

#: Passes one execution runs before it continues as new, so its history stays short.
PASSES_PER_EXECUTION = 100
#: The wait before each build, so a burst of catalog commits shares one snapshot.
# polling-allowed: event-batch CatalogSearchIndexWorkflow.run one wait after an ask
BUILD_GAP = timedelta(seconds=60)


@dataclass(frozen=True)
class CatalogSearchIndexInput:
    """How often the build reports that it is alive."""

    heartbeat_seconds: float = 120.0


@workflow.defn(name="CatalogSearchIndexWorkflow")
class CatalogSearchIndexWorkflow:
    """One ID per deployment makes this its one builder: an ask during a build runs
    one more pass, and with none the workflow ends until the next catalog change."""

    def __init__(self) -> None:
        """No ask has arrived yet."""
        self.asked = False

    @workflow.signal
    def ask(self) -> None:
        """Build once more after the current pass."""
        self.asked = True

    @workflow.run
    async def run(self, request: CatalogSearchIndexInput) -> None:
        """Wait out the gap and build, until a build saw no ask."""
        for _ in range(PASSES_PER_EXECUTION):
            await workflow.sleep(BUILD_GAP)
            # An ask before this line is served by the snapshot about to be read.
            self.asked = False
            # Retried until it lands: nothing else asks again after a failed build.
            await workflow.execute_activity(
                "catalog_search_build",
                start_to_close_timeout=timedelta(minutes=30),
                heartbeat_timeout=timedelta(seconds=request.heartbeat_seconds),
                retry_policy=RESTART_SAFE,
            )
            if not self.asked:
                return
        workflow.continue_as_new(request)


__all__ = ["CatalogSearchIndexInput", "CatalogSearchIndexWorkflow"]

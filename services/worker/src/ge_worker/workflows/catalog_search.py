"""One builder per catalog change burst for the catalog search index."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from itertools import count

from temporalio import workflow

with workflow.unsafe.imports_passed_through():
    from ge_worker.workflows.retry import RESTART_SAFE

#: Patch id prefix; each pass appends its number so open runs adopt hand-over cleanly.
SUGGESTED_HAND_OVER = "catalog-search-suggested-hand-over"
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
        # Review (headless, replay of 100-pass continue-as-new) stands: ContinueAsNew is
        # terminal and closes its run, so no open workflow history holds one; passes
        # 0..99 emit identical sleep/activity commands, and pass 101 runs live.
        for passes in count():
            if workflow.info().is_continue_as_new_suggested() and workflow.patched(
                f"{SUGGESTED_HAND_OVER}/{passes}"
            ):
                workflow.continue_as_new(request)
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


__all__ = ["CatalogSearchIndexInput", "CatalogSearchIndexWorkflow"]

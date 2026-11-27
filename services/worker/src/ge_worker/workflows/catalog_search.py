"""One builder per catalog change burst for the catalog search index."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import timedelta
from itertools import count

from temporalio import workflow
from temporalio.exceptions import ActivityError, is_cancelled_exception

with workflow.unsafe.imports_passed_through():
    from ge_worker.workflows.retry import ONE_ATTEMPT, wait_after_failure

#: Patch id prefix; each pass appends its number so open runs adopt hand-over cleanly.
SUGGESTED_HAND_OVER = "catalog-search-suggested-hand-over"
#: The wait before a build, so a burst of catalog commits shares one snapshot.
# polling-allowed: event-batch CatalogSearchIndexWorkflow.run one wait after an ask
BUILD_GAP = timedelta(seconds=60)
#: The gap after a failed build, the old retry's 2 min ceiling: asks end the failure
#: wait, and a build reads the whole catalog (28.5 s measured 2026-11-09).
FAILED_BUILD_GAP = timedelta(minutes=2)


@dataclass(frozen=True)
class CatalogSearchIndexInput:
    """How often the build reports that it is alive, and the builds failed in a row,
    kept across continue-as-new so the wait after a failure still doubles."""

    heartbeat_seconds: float = 120.0
    failed_passes: int = 0


@workflow.defn(name="CatalogSearchIndexWorkflow")
class CatalogSearchIndexWorkflow:
    """One ID per deployment makes this its one builder: a failed build or a mid-build
    ask runs another pass, and with neither it ends until the next catalog change."""

    def __init__(self) -> None:
        """No ask has arrived yet."""
        self.asked = False

    @workflow.signal
    def ask(self) -> None:
        """Build once more after the current pass."""
        self.asked = True

    @workflow.run
    async def run(self, request: CatalogSearchIndexInput) -> None:
        """Wait out the gap and build, until a build lands with no ask during it."""
        # Review (headless, replay of 100-pass continue-as-new) stands: ContinueAsNew is
        # terminal and closes its run, so no open workflow history holds one; passes
        # 0..99 emit identical sleep/activity commands, and pass 101 runs live.
        failed = request.failed_passes
        for passes in count():
            if workflow.info().is_continue_as_new_suggested() and workflow.patched(
                f"{SUGGESTED_HAND_OVER}/{passes}"
            ):
                workflow.continue_as_new(replace(request, failed_passes=failed))
            await workflow.sleep(FAILED_BUILD_GAP if failed else BUILD_GAP)
            # An ask before this line is served by the snapshot about to be read.
            self.asked = False
            try:
                await workflow.execute_activity(
                    "catalog_search_build",
                    start_to_close_timeout=timedelta(minutes=30),
                    heartbeat_timeout=timedelta(seconds=request.heartbeat_seconds),
                    retry_policy=ONE_ATTEMPT,
                )
            except ActivityError as error:
                if is_cancelled_exception(error):
                    raise
                # Run again until it lands: nothing else asks again after a failure.
                # Review (headless, no ceiling, ask-cut failures count) stands: every
                # owner of this wait does both, a ceiling needs a measured incident
                # (Code rule 12); a catalog change, API start or NOTIFY ends the wait.
                failed += 1
                await wait_after_failure(failed, lambda: self.asked)
                continue
            failed = 0
            if not self.asked:
                return


__all__ = ["CatalogSearchIndexInput", "CatalogSearchIndexWorkflow"]

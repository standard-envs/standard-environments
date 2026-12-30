"""One Search v2 builder per deployment on the control queue."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from datetime import timedelta
from itertools import count

from temporalio import workflow
from temporalio.exceptions import (
    ActivityError,
    ApplicationError,
    is_cancelled_exception,
)

with workflow.unsafe.imports_passed_through():
    from ge_worker.search_v2 import BUILD_FAILED, CHECK_FAILED, BuildHandle
    from ge_worker.workflows.retry import ONE_ATTEMPT, RESTART_SAFE, wait_after_failure

#: Patch id guarding the 60 s batch gap and backoff for pre-patch replay histories.
BATCHED_BACKOFF_PATCH = "search-v2-batched-backoff-v1"
DISPATCH_PATCH = "search-v2-cloud-run-v1"
PASS_WINDOW = timedelta(minutes=30)
RESERVE = timedelta(minutes=2)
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
                if workflow.patched(DISPATCH_PATCH):
                    still_owed = await self._dispatch()
                    self.asked = self.asked or still_owed
                else:
                    await workflow.execute_activity(
                        "search_v2_build",
                        start_to_close_timeout=timedelta(minutes=30),
                        heartbeat_timeout=timedelta(minutes=2),
                        retry_policy=ONE_ATTEMPT,
                    )
            except (ActivityError, ApplicationError) as error:
                if is_cancelled_exception(error):
                    raise
                failed += 1
                await wait_after_failure(failed, lambda: self.asked)
                continue
            failed = 0
            if not self.asked:
                return

    async def _dispatch(self) -> bool:
        """Retain the launch across waiter retries within one absolute pass window."""
        end = workflow.now() + PASS_WINDOW
        deadline = end - RESERVE
        launch = workflow.start_activity(
            "search_v2_build",
            True,
            schedule_to_close_timeout=PASS_WINDOW - RESERVE,
            heartbeat_timeout=RESERVE,
            retry_policy=ONE_ATTEMPT,
            result_type=BuildHandle,
        )
        try:
            handle: BuildHandle | None = await asyncio.shield(launch)
        except asyncio.CancelledError:
            # A POST already in flight can still return a cleanup handle.
            with suppress(ActivityError):
                handle = await launch
                if handle:
                    await self._cancel(handle)
            raise
        except ActivityError as error:
            if is_cancelled_exception(error) or (
                isinstance(error.cause, ApplicationError)
                and error.cause.type == CHECK_FAILED
            ):
                raise
            # No idempotency key or safe lookup exists for an unconfirmed launch.
            remaining = deadline - workflow.now()
            if remaining > timedelta():
                # polling-allowed: retry SearchV2IndexWorkflow._dispatch lost POST
                await workflow.sleep(remaining)
            raise
        if not handle:
            return False
        remaining = end - workflow.now()
        if remaining <= timedelta():
            await self._cancel(handle)
            raise ApplicationError("Search build pass expired before verification")
        try:
            return await workflow.execute_activity(
                "search_v2_wait",
                args=[handle, deadline.timestamp()],
                schedule_to_close_timeout=remaining,
                heartbeat_timeout=RESERVE,
                retry_policy=RESTART_SAFE,
                result_type=bool,
            )
        except (ActivityError, asyncio.CancelledError) as error:
            # Known terminal outcomes, including missing publications, need no cancel.
            if not (
                isinstance(error, ActivityError)
                and isinstance(error.cause, ApplicationError)
                and error.cause.type == BUILD_FAILED
            ):
                await self._cancel(handle)
            raise

    async def _cancel(self, handle: BuildHandle) -> None:
        """Request cleanup by exact name without replacing the original failure."""
        try:
            await workflow.execute_activity(
                "search_v2_cancel",
                handle.execution,
                schedule_to_close_timeout=RESERVE,
                heartbeat_timeout=RESERVE,
                retry_policy=RESTART_SAFE,
            )
        except ActivityError:
            workflow.logger.exception("Search cleanup failed for %s", handle.execution)

"""One in-app plugin run: stage its inputs, start its Cloud Run execution, look at it
when `wake` says it ended, then retry filing and hand-back before secret deletion."""

from __future__ import annotations

import asyncio
from datetime import timedelta

from temporalio import workflow
from temporalio.exceptions import ActivityError, ApplicationError, CancelledError

with workflow.unsafe.imports_passed_through():
    from ge_core.adapters.cloud_run_jobs import ExecutionState
    from ge_worker.plugin_runs import (
        STAGE_WAIT,
        STARTED_CANCELLED,
        STARTED_FAILURE,
        Launched,
        Seen,
    )
    from ge_worker.workflows.retry import ONE_ATTEMPT, RESTART_SAFE, STEP_RETRY

#: Staging authorizes and lists every trial; a run of a whole round takes minutes.
# Review (unbounded staging retries, PR 1409): by decision, no cap or attempt budget.
# The largest production trees (42k files) stage in under 5 s against this hour, and a
# stage that keeps failing retries until its owner cancels the run, which stops it.
_STAGE_TIMEOUT = timedelta(hours=1)
_STEP_TIMEOUT = timedelta(minutes=5)
#: Waits hold no timer: the row's `look_at` and a `wake` signal replace the 30 s looks.
#: Runs that carry this marker replay; none older is open (see `deprecate_patch`).
TIMERLESS_WAITS = "plugin-run-timerless-v1"
#: A run that finished before this step existed replays without it.
RELEASE_GATEWAY = "plugin-run-release-gateway-after-finish-v1"
#: A look at a long run outlasts a short Cloud Run API outage; half an hour of failed
#: looks ends it, and finish then stops the execution.
_POLL_OUTAGE = timedelta(minutes=30)
_SOURCE_WAIT_LIMIT = timedelta(hours=24)


@workflow.defn(name="PluginRunWorkflow")
class PluginRunWorkflow:
    """Runs the plugin a queued analysis names; the dispatcher starts one per run."""

    def __init__(self) -> None:
        """No wake has arrived yet."""
        self._woken = False

    @workflow.signal
    def wake(self) -> None:
        """The run's execution ended, or a source it waits on finished."""
        self._woken = True

    @workflow.run
    async def run(self, analysis_id: str) -> None:
        """Stage, launch, follow and file one run."""
        launched: Launched | None = None
        launch_handle: workflow.ActivityHandle[Launched] | None = None
        seen = Seen(state=ExecutionState.FAILED, message="the plugin run did not start")
        workflow.deprecate_patch(TIMERLESS_WAITS)
        try:
            skill = STAGE_WAIT
            deadline = workflow.now() + _SOURCE_WAIT_LIMIT
            while skill == STAGE_WAIT:
                # The read in the stage sees every change a wake before it announced.
                self._woken = False
                skill = await workflow.execute_activity(
                    "plugin_run_stage",
                    args=[analysis_id, deadline.isoformat()],
                    start_to_close_timeout=_STAGE_TIMEOUT,
                    heartbeat_timeout=timedelta(minutes=1),
                    # Review (a stage pending at rollout keeps its old cap, PR 1409):
                    # stands. Its next attempt runs the once-read listing (under 5 s
                    # on 42k-file trees, was 30+ min), so only a deploy inside those
                    # seconds exhausts it; a failed one is launched again from the app.
                    retry_policy=RESTART_SAFE,
                    result_type=str,
                )
                if skill == STAGE_WAIT:
                    if workflow.now() >= deadline:
                        seen = Seen(
                            state=ExecutionState.FAILED,
                            message=(
                                "a source analysis is still queued after 24 hours; "
                                "retry once it finishes"
                            ),
                        )
                        return
                    await self._wait()
            if not skill:
                seen = Seen(state=ExecutionState.CANCELLED)
                return
            recover_launch = workflow.patched("plugin-run-started-recovery")
            launch_handle = workflow.start_activity(
                "plugin_run_launch",
                args=[analysis_id, skill],
                start_to_close_timeout=_STEP_TIMEOUT,
                retry_policy=ONE_ATTEMPT,
                cancellation_type=(
                    workflow.ActivityCancellationType.WAIT_CANCELLATION_COMPLETED
                    if recover_launch
                    else workflow.ActivityCancellationType.TRY_CANCEL
                ),
                result_type=Launched,
            )
            launched = (
                await asyncio.shield(launch_handle)
                if recover_launch
                else await launch_handle
            )
            if not launched.execution:
                seen = Seen(state=ExecutionState.CANCELLED)
                return
            while True:
                self._woken = False
                seen = await workflow.execute_activity(
                    "plugin_run_poll",
                    args=[analysis_id, launched.execution],
                    start_to_close_timeout=_STEP_TIMEOUT,
                    schedule_to_close_timeout=_POLL_OUTAGE,
                    retry_policy=RESTART_SAFE,
                    result_type=Seen,
                )
                if seen.state is not ExecutionState.RUNNING:
                    return
                await self._wait()
        except ActivityError as exc:
            launched = _started_result(exc) or launched
            if (
                isinstance(exc.cause, ApplicationError)
                and exc.cause.type == STARTED_CANCELLED
            ):
                seen = Seen(state=ExecutionState.CANCELLED)
                raise CancelledError("cancelled during launch") from exc
            if isinstance(exc.cause, CancelledError):
                # An operator cancelled the workflow mid-activity: as below.
                seen = Seen(state=ExecutionState.CANCELLED)
                raise
            seen = Seen(state=ExecutionState.FAILED, message=_reason(exc))
        except asyncio.CancelledError:
            seen = Seen(state=ExecutionState.CANCELLED)
            if launch_handle is not None and recover_launch and launched is None:
                launch_handle.cancel()
                try:
                    launched = await launch_handle
                except ActivityError as exc:
                    launched = _started_result(exc)
            raise
        finally:
            # Review (PR 827), edge case: a terminated workflow skips this; operators
            # cancel, which runs it. The secret is labelled `ge-plugin-run` for a manual
            # sweep, and a sweep worker would add infrastructure for that one action.
            await workflow.execute_activity(
                "plugin_run_finish",
                args=[analysis_id, seen, launched],
                start_to_close_timeout=_STEP_TIMEOUT,
            )
            # Its own step, so a refused revoke retries alone, not the filing.
            # Review: no retry limit; a live key is retried until it is revoked, as the
            # sweep did, and a limit with no incident behind it is a cap (Code rule 12).
            if workflow.patched(RELEASE_GATEWAY):
                await workflow.execute_activity(
                    "plugin_run_release_gateway",
                    analysis_id,
                    start_to_close_timeout=_STEP_TIMEOUT,
                    retry_policy=STEP_RETRY,
                )

    async def _wait(self) -> None:
        """Wait for a `wake` with no timer."""
        await workflow.wait_condition(lambda: self._woken)


def _started_result(exc: ActivityError) -> Launched | None:
    """Recover execution metadata serialized by a launch that already started."""
    cause = exc.cause
    if isinstance(cause, ApplicationError) and cause.type in (
        STARTED_FAILURE,
        STARTED_CANCELLED,
    ):
        return Launched.model_validate(cause.details[0])
    return None


def _reason(exc: ActivityError) -> str:
    """The failing step's own message, as the analysis shows it."""
    cause = exc.cause
    return str(getattr(cause, "message", None) or cause or exc)


__all__ = ["PluginRunWorkflow"]

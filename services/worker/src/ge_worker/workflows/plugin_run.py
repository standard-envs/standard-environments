"""One in-app plugin run: stage its inputs, start its Cloud Run execution, look at it
every 30 s until it ends, then retry filing and hand-back before secret deletion."""

from __future__ import annotations

import asyncio
from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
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

#: Staging reads every trial's files; a run of a whole round takes minutes.
_STAGE_TIMEOUT = timedelta(hours=1)
_STEP_TIMEOUT = timedelta(minutes=5)
_LOOK_EVERY = timedelta(seconds=30)
#: A step that keeps failing ends the run failed rather than retrying for ever.
_RETRY = RetryPolicy(maximum_attempts=3)
#: A look at a long run outlasts a short Cloud Run API outage; half an hour of failed
#: looks ends it, and finish then stops the execution.
_POLL_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=5), maximum_interval=timedelta(minutes=2)
)
_POLL_OUTAGE = timedelta(minutes=30)
_SOURCE_WAIT_LIMIT = timedelta(hours=24)


@workflow.defn(name="PluginRunWorkflow")
class PluginRunWorkflow:
    """Runs the plugin a queued analysis names; the dispatcher starts one per run."""

    @workflow.run
    async def run(self, analysis_id: str) -> None:
        """Stage, launch, follow and file one run."""
        launched: Launched | None = None
        seen = Seen(state=ExecutionState.FAILED, message="the plugin run did not start")
        try:
            skill = STAGE_WAIT
            deadline = workflow.now() + _SOURCE_WAIT_LIMIT
            while skill == STAGE_WAIT:
                skill = await workflow.execute_activity(
                    "plugin_run_stage",
                    analysis_id,
                    start_to_close_timeout=_STAGE_TIMEOUT,
                    retry_policy=_RETRY,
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
                    await workflow.sleep(_LOOK_EVERY)
            if not skill:
                seen = Seen(state=ExecutionState.CANCELLED)
                return
            launched = await workflow.execute_activity(
                "plugin_run_launch",
                args=[analysis_id, skill],
                start_to_close_timeout=_STEP_TIMEOUT,
                retry_policy=RetryPolicy(maximum_attempts=1),
                cancellation_type=workflow.ActivityCancellationType.WAIT_CANCELLATION_COMPLETED,
                result_type=Launched,
            )
            if not launched.execution:
                seen = Seen(state=ExecutionState.CANCELLED)
                return
            while True:
                seen = await workflow.execute_activity(
                    "plugin_run_poll",
                    args=[analysis_id, launched.execution],
                    start_to_close_timeout=_STEP_TIMEOUT,
                    schedule_to_close_timeout=_POLL_OUTAGE,
                    retry_policy=_POLL_RETRY,
                    result_type=Seen,
                )
                if seen.state is not ExecutionState.RUNNING:
                    return
                await workflow.sleep(_LOOK_EVERY)
        except ActivityError as exc:
            if isinstance(exc.cause, ApplicationError) and exc.cause.type in (
                STARTED_FAILURE,
                STARTED_CANCELLED,
            ):
                launched = Launched.model_validate(exc.cause.details[0])
                if exc.cause.type == STARTED_CANCELLED:
                    seen = Seen(state=ExecutionState.CANCELLED)
                    raise CancelledError("cancelled during launch") from exc
            if isinstance(exc.cause, CancelledError):
                # An operator cancelled the workflow mid-activity: as below.
                seen = Seen(state=ExecutionState.CANCELLED)
                raise
            seen = Seen(state=ExecutionState.FAILED, message=_reason(exc))
        except asyncio.CancelledError:
            # An operator cancelled the workflow; finish still runs and stops the run.
            seen = Seen(state=ExecutionState.CANCELLED)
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


def _reason(exc: ActivityError) -> str:
    """The failing step's own message, as the analysis shows it."""
    cause = exc.cause
    return str(getattr(cause, "message", None) or cause or exc)


__all__ = ["PluginRunWorkflow"]

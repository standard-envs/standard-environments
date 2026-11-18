"""Follow a warm conversation container independently of its browser connection."""

import asyncio
from datetime import timedelta

from temporalio import workflow

with workflow.unsafe.imports_passed_through():
    from ge_core.adapters.cloud_run_jobs import ExecutionState
    from ge_worker.plugin_runs import Seen
    from ge_worker.workflows.retry import ONE_ATTEMPT, STEP_RETRY


#: Waits hold no timer: the row's `look_at` and a `wake` signal replace the 30 s looks.
#: Runs that carry this marker replay; none older is open (see `deprecate_patch`).
TIMERLESS_WAITS = "task-qa-timerless-v1"
#: A generation that finished before this step existed replays without it.
RELEASE_GATEWAY = "task-qa-release-gateway-after-finish-v1"


@workflow.defn(name="TaskQaWorkflow")
class TaskQaWorkflow:
    """Every generation has a unique workflow and capability."""

    def __init__(self) -> None:
        """No wake has arrived yet."""
        self._woken = False

    @workflow.signal
    def wake(self) -> None:
        """The session's execution ended."""
        self._woken = True

    @workflow.run
    async def run(self, session_id: str, generation: int) -> None:
        """Launch once, poll durably, and always retire the generation's secret."""
        execution, error = "", ""
        workflow.deprecate_patch(TIMERLESS_WAITS)
        try:
            execution = await workflow.execute_activity(
                "task_qa_launch",
                args=[session_id, generation],
                start_to_close_timeout=timedelta(minutes=5),
                retry_policy=ONE_ATTEMPT,
                result_type=str,
            )
            if not execution:
                return
            while True:
                self._woken = False
                seen = await workflow.execute_activity(
                    "task_qa_poll",
                    args=[session_id, generation, execution],
                    start_to_close_timeout=timedelta(minutes=2),
                    schedule_to_close_timeout=timedelta(minutes=10),
                    result_type=Seen,
                )
                if seen.state is not ExecutionState.RUNNING:
                    if seen.state is not ExecutionState.SUCCEEDED:
                        error = seen.message or "Conversation runtime failed"
                    return
                await workflow.wait_condition(lambda: self._woken)
        except asyncio.CancelledError:
            error = "Conversation workflow cancelled"
            raise
        except Exception as exc:
            error = str(getattr(exc, "cause", None) or exc)
        finally:
            await workflow.execute_activity(
                "task_qa_finish",
                args=[session_id, generation, execution, error],
                start_to_close_timeout=timedelta(minutes=5),
            )
            # Its own step, so a refused revoke retries alone, not the retirement.
            # Review: no retry limit, as in the plugin run workflow (Code rule 12).
            if workflow.patched(RELEASE_GATEWAY):
                await workflow.execute_activity(
                    "task_qa_release_gateway",
                    args=[session_id, generation],
                    start_to_close_timeout=timedelta(minutes=5),
                    retry_policy=STEP_RETRY,
                )

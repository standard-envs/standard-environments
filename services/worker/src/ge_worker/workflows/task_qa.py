"""Follow a warm conversation container independently of its browser connection."""

import asyncio
from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy

with workflow.unsafe.imports_passed_through():
    from ge_core.adapters.cloud_run_jobs import ExecutionState
    from ge_worker.plugin_runs import Seen


#: Waits hold no timer: the row's `look_at` and a `wake` signal replace the 30 s looks.
TIMERLESS_WAITS = "task-qa-timerless-v1"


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

    async def _legacy_pause(self) -> None:
        """Replay only: the timed wait of histories from before `TIMERLESS_WAITS`."""
        await workflow.sleep(30)

    @workflow.run
    async def run(self, session_id: str, generation: int) -> None:
        """Launch once, poll durably, and always retire the generation's secret."""
        execution, error = "", ""
        timerless = workflow.patched(TIMERLESS_WAITS)
        try:
            execution = await workflow.execute_activity(
                "task_qa_launch",
                args=[session_id, generation],
                start_to_close_timeout=timedelta(minutes=5),
                retry_policy=RetryPolicy(maximum_attempts=1),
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
                if timerless:
                    await workflow.wait_condition(lambda: self._woken)
                else:
                    await self._legacy_pause()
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

"""Follow a warm conversation container independently of its browser connection."""

import asyncio
from datetime import UTC, datetime, timedelta

from temporalio import workflow
from temporalio.exceptions import ActivityError

with workflow.unsafe.imports_passed_through():
    from ge_core.adapters.cloud_run_jobs import ExecutionState
    from ge_worker.plugin_runs import Seen
    from ge_worker.workflows.retry import ONE_ATTEMPT, STEP_RETRY
    from ge_worker.workflows.trace_conversion import _started_execution


#: Waits hold no timer: the row's `look_at` and a `wake` signal replace the 30 s looks.
#: Runs that carry this marker replay; none older is open (see `deprecate_patch`).
TIMERLESS_WAITS = "task-qa-timerless-v1"
#: Arms one deadline for `Seen.expires_at` and passes `workflow.now()` to poll.
CREDENTIAL_EXPIRY = "task-qa-credential-expiry-v1"
#: A generation that finished before this step existed replays without it.
RELEASE_GATEWAY = "task-qa-release-gateway-after-finish-v1"


def _utc(value: datetime) -> datetime:
    """Attach UTC when a deserialized timestamp carries no zone."""
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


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
            waits = 0
            checked_expiry: datetime | None = None
            while True:
                self._woken = False
                use_expiry = workflow.patched(f"{CREDENTIAL_EXPIRY}/{waits}")
                waits += 1
                poll_args: list[object] = [session_id, generation, execution]
                if use_expiry:
                    poll_args.append(workflow.now().isoformat())
                seen = await workflow.execute_activity(
                    "task_qa_poll",
                    args=poll_args,
                    start_to_close_timeout=timedelta(minutes=2),
                    schedule_to_close_timeout=timedelta(minutes=10),
                    result_type=Seen,
                )
                if seen.state is not ExecutionState.RUNNING:
                    if seen.state is not ExecutionState.SUCCEEDED:
                        error = seen.message or "Conversation runtime failed"
                    return
                expiry = (
                    _utc(seen.expires_at)
                    if use_expiry and seen.expires_at is not None
                    else None
                )
                timeout: timedelta | None = None
                if expiry is not None and expiry != checked_expiry:
                    now = workflow.now()
                    if expiry <= now:
                        checked_expiry = expiry
                        continue
                    timeout = expiry - now
                try:
                    # polling-allowed: lease-expiry TaskQaWorkflow.run credential expiry
                    await workflow.wait_condition(lambda: self._woken, timeout=timeout)
                except TimeoutError:
                    checked_expiry = expiry
        except asyncio.CancelledError:
            error = "Conversation workflow cancelled"
            raise
        except Exception as exc:
            error = str(getattr(exc, "cause", None) or exc)
            if isinstance(exc, ActivityError) and (started := _started_execution(exc)):
                # A launch that failed after `:run` carries its handle; its message is
                # filed bare, as the error's string leads with its type (STA-457).
                execution, error = started, getattr(exc.cause, "message", error)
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

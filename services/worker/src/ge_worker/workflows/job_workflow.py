"""One evaluation job, driven step by step from its `job_submissions` row."""

from __future__ import annotations

import contextlib
from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError

with workflow.unsafe.imports_passed_through():
    from ge_worker.workflows.payloads import JobInput, JobLook, JobState, JobStep, Phase

#: Idempotent steps retry through worker faults; the row decides what they do.
_STEP_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=2),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(minutes=1),
)
#: A launch is never retried blind: a failed attempt goes through recovery.
_LAUNCH_RETRY = RetryPolicy(maximum_attempts=1)
_SHORT = timedelta(minutes=10)
#: Polls, image waits, in-process builds and a run's copies outlive any one step; every
#: step's heartbeat, not its timeout, is what notices a dead worker.
#: Batch's 14-day run ceiling plus its 2-day queue wait (cloud.google.com/batch/quotas).
_LONG = timedelta(days=16)
#: A lost `wake` costs at most this long (histories from before timerless waits).
_WAKE_FALLBACK = timedelta(seconds=60)
#: Waits hold no timer: a due time is the row's `due_at`, and the dispatcher wakes it.
TIMERLESS_WAITS = "timerless-waits-v1"


@workflow.defn(name="JobWorkflow")
class JobWorkflow:
    def __init__(self) -> None:
        self._woken = False
        self._heartbeat = timedelta(minutes=2)

    @workflow.signal
    def wake(self) -> None:
        """The row changed: admitted, cancelled, or otherwise worth a new look."""
        self._woken = True

    async def _step(
        self,
        name: str,
        step: JobStep,
        *,
        long: bool = False,
        retry: RetryPolicy = _STEP_RETRY,
        task_queue: str | None = None,
    ) -> None:
        """Run one activity, on `task_queue` when set, else on this workflow's queue."""
        await workflow.execute_activity(
            name,
            step,
            task_queue=task_queue,
            start_to_close_timeout=_LONG if long else _SHORT,
            heartbeat_timeout=self._heartbeat,
            retry_policy=retry,
        )

    async def _legacy_pause(self, delay: timedelta) -> None:
        """Replay only: the timed wait of histories from before `TIMERLESS_WAITS`."""
        if delay <= timedelta(0):
            return
        with contextlib.suppress(TimeoutError):
            await workflow.wait_condition(lambda: self._woken, timeout=delay)

    async def _wait(self, look: JobLook | None) -> None:
        """Arm the row's next due time, then wait for a `wake` with no timer; a wake
        since the last `job_state` read ends it at once."""
        if look is not None:
            await workflow.execute_activity(
                "job_look_later",
                look,
                start_to_close_timeout=_SHORT,
                heartbeat_timeout=self._heartbeat,
                retry_policy=_STEP_RETRY,
            )
        await workflow.wait_condition(lambda: self._woken)

    @workflow.run
    async def run(self, request: JobInput) -> str:
        """Walk one job through its phases until its row is finished."""
        step = JobStep(
            job_id=request.job_id, run_id=workflow.info().first_execution_run_id
        )
        self._heartbeat = timedelta(seconds=request.heartbeat_seconds)
        retry_pause = timedelta(seconds=request.retry_seconds)
        last = request.last_phase
        bound: bool = await workflow.execute_activity(
            "job_bind",
            step,
            start_to_close_timeout=_SHORT,
            heartbeat_timeout=self._heartbeat,
            retry_policy=_STEP_RETRY,
            result_type=bool,
        )
        if not bound:
            # Another chain owns the row; this one must not act on it.
            return "stale"
        timerless = workflow.patched(TIMERLESS_WAITS)
        while True:
            if workflow.info().is_continue_as_new_suggested():
                workflow.continue_as_new(
                    JobInput(
                        job_id=request.job_id,
                        retry_seconds=request.retry_seconds,
                        last_phase=last,
                        heartbeat_seconds=request.heartbeat_seconds,
                    )
                )
            # The read below sees every change a wake before it announced.
            self._woken = False
            state: JobState = await workflow.execute_activity(
                "job_state",
                step,
                start_to_close_timeout=_SHORT,
                heartbeat_timeout=self._heartbeat,
                retry_policy=_STEP_RETRY,
                result_type=JobState,
            )
            phase = state.phase
            if phase is Phase.DONE:
                await self._step("job_finish", step, long=True)
                return phase.value
            if phase is Phase.WAIT and state.not_before is not None:
                if timerless:
                    await self._wait(self._look(step, until_available=True))
                else:
                    await self._legacy_pause(state.not_before - workflow.now())
            elif phase is Phase.PREPARE and timerless:
                waiting: bool = await workflow.execute_activity(
                    "job_prepare_wait",
                    step,
                    start_to_close_timeout=_SHORT,
                    heartbeat_timeout=self._heartbeat,
                    retry_policy=_STEP_RETRY,
                    result_type=bool,
                )
                if waiting:
                    # Its due time, or its build's awaiter, wakes it.
                    await self._wait(None)
            elif phase is Phase.PREPARE:
                if workflow.patched("runner-preparation-single-look-v1"):
                    delay: float | None = await workflow.execute_activity(
                        "job_prepare_once",
                        step,
                        start_to_close_timeout=_SHORT,
                        heartbeat_timeout=self._heartbeat,
                        retry_policy=_STEP_RETRY,
                    )
                    if delay is not None:
                        await self._legacy_pause(timedelta(seconds=delay))
                else:
                    await self._step("job_prepare", step, long=True)
            elif phase is Phase.ADMIT:
                # `job_mark_waiting` clears the row's due time: only a claim moves it.
                await self._step("job_mark_waiting", step)
                if timerless:
                    await self._wait(None)
                else:
                    await self._legacy_pause(_WAKE_FALLBACK)
            elif phase is Phase.LAUNCH and last is Phase.ADMIT:
                # Only a reservation this run just saw admitted is launched;
                # anything else is recovered, never relaunched blind.
                try:
                    await self._step("job_launch", step, long=True, retry=_LAUNCH_RETRY)
                except ActivityError:
                    workflow.logger.warning("launch failed; recovering %s", step.job_id)
            elif phase is Phase.LAUNCH:
                await self._step("job_recover_launch", step)
            elif phase is Phase.POLL and timerless:
                running: bool = await workflow.execute_activity(
                    "job_poll_once",
                    step,
                    start_to_close_timeout=_SHORT,
                    heartbeat_timeout=self._heartbeat,
                    retry_policy=_STEP_RETRY,
                    result_type=bool,
                )
                if running:
                    # `job_poll_once` armed its own next due time, if it has one.
                    await self._wait(None)
            elif phase is Phase.POLL:
                await self._step("job_poll", step, long=True)
            elif phase is Phase.TERMINALIZE:
                await self._step("job_terminalize", step, task_queue=state.finish_queue)
            elif phase is Phase.CANCEL:
                await self._step("job_cancel", step)
            if phase in (Phase.LAUNCH, Phase.TERMINALIZE, Phase.CANCEL):
                after: JobState = await workflow.execute_activity(
                    "job_state",
                    step,
                    start_to_close_timeout=_SHORT,
                    heartbeat_timeout=self._heartbeat,
                    retry_policy=_STEP_RETRY,
                    result_type=JobState,
                )
                if after.phase is phase and timerless:
                    # The step left the row where it was (runtime unproven,
                    # cleanup incomplete): try again when the retry falls due.
                    await self._wait(
                        self._look(step, after=retry_pause.total_seconds())
                    )
                elif after.phase is phase:
                    await self._legacy_pause(retry_pause)
            last = phase

    @staticmethod
    def _look(
        step: JobStep, *, after: float | None = None, until_available: bool = False
    ) -> JobLook:
        """The due time a timerless wait arms on the row."""
        return JobLook(
            job_id=step.job_id,
            run_id=step.run_id,
            after_seconds=after,
            until_available=until_available,
        )


__all__ = ["TIMERLESS_WAITS", "JobWorkflow"]

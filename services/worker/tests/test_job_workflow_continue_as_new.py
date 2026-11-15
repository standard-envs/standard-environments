"""`JobWorkflow` continues as new after each wait: run length, wakes, and upgrades."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from uuid import uuid4

from temporalio import activity, workflow
from temporalio.client import WorkflowHistory
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, Worker
from test_job_workflow import FakeRow, _chain

from ge_worker.workflows.job_workflow import JobWorkflow
from ge_worker.workflows.payloads import JobInput, JobState, JobStep, Phase


def _held(row: FakeRow) -> asyncio.Event:
    """Hold *row* in ADMIT: `job_mark_waiting` records and sets the returned event."""
    marked = asyncio.Event()
    row.auto_wake = False

    @activity.defn(name="job_mark_waiting")
    async def hold(step: JobStep) -> None:
        """Record the look and leave the row queued."""
        row.calls.append("mark_waiting")
        marked.set()

    row.mark_waiting = hold
    return marked


async def _longest_run_after(wakes: int) -> int:
    """Events in the longest run of a row woken *wakes* times while queued."""
    row = FakeRow(Phase.ADMIT)
    marked = _held(row)
    async with await WorkflowEnvironment.start_time_skipping() as env:
        queue = f"jobs-held-{uuid4()}"
        async with Worker(
            env.client, task_queue=queue, workflows=[JobWorkflow], activities=row.all()
        ):
            handle = await env.client.start_workflow(
                JobWorkflow.run,
                JobInput(job_id=str(uuid4())),
                id=f"job-{uuid4()}",
                task_queue=queue,
            )
            for _ in range(wakes):
                await marked.wait()
                marked.clear()
                await handle.signal("wake")
            await marked.wait()
            row.phase = Phase.CANCEL
            await handle.signal("wake")
            assert await handle.result() == "done"
        histories = await _chain(env.client, handle.id)
    assert row.calls.count("mark_waiting") == wakes + 1
    return max(len(json.loads(text)["events"]) for text in histories)


async def test_forty_wakes_in_admit_leave_no_run_longer_than_one_wake_does() -> None:
    """2026-11-14: a queued job carried 1,053 events after 36 wakes, and every worker
    start replayed them all; a run now holds one wait, so a replay covers one wait."""
    one = await _longest_run_after(1)
    forty = await _longest_run_after(40)
    assert forty == one


async def test_a_wake_sent_as_the_run_continues_is_read_by_the_next_run() -> None:
    """A second wake that reaches the run about to continue as new is not lost: the
    successor reads the row first, so the change that wake announced is acted on."""
    row = FakeRow(Phase.ADMIT)
    marked = _held(row)
    reads: list[tuple[str | None, Phase]] = []

    @activity.defn(name="job_state")
    async def state(step: JobStep) -> JobState:
        """Record which run read which phase."""
        reads.append((activity.info().workflow_run_id, row.phase))
        return JobState(row.phase, row.not_before, row.finish_queue)

    row.state = state
    async with await WorkflowEnvironment.start_time_skipping() as env:
        queue = f"jobs-continue-{uuid4()}"
        async with Worker(
            env.client, task_queue=queue, workflows=[JobWorkflow], activities=row.all()
        ):
            handle = await env.client.start_workflow(
                JobWorkflow.run,
                JobInput(job_id=str(uuid4())),
                id=f"job-{uuid4()}",
                task_queue=queue,
            )
            await marked.wait()
        await handle.signal("wake")
        row.phase = Phase.CANCEL
        await handle.signal("wake")
        async with Worker(
            env.client, task_queue=queue, workflows=[JobWorkflow], activities=row.all()
        ):
            assert await handle.result() == "done"
        histories = await _chain(env.client, handle.id)
    first = handle.first_execution_run_id
    assert histories[0].count("EVENT_TYPE_WORKFLOW_EXECUTION_SIGNALED") == 2
    cancelled = [run for run, phase in reads if phase is Phase.CANCEL]
    assert cancelled and first not in cancelled
    assert row.calls.count("cancel") == 1


@workflow.defn(name="JobWorkflow", sandboxed=False)
class _JobWorkflowBeforeContinue(JobWorkflow):
    """`JobWorkflow` as deployed before `continue-after-wait-v1`: one run loops."""

    def _continue_after_wait(self) -> bool:
        """Never continue as new after a wait."""
        return False

    @workflow.run
    async def run(self, request: JobInput) -> str:
        """The same loop."""
        return await super().run(request)


async def _upgraded_run(queue: str, env: WorkflowEnvironment, row: FakeRow) -> Any:
    """Wake a queued row three times under the old shape, then once under this one."""
    marked = _held(row)
    async with Worker(
        env.client,
        task_queue=queue,
        workflows=[_JobWorkflowBeforeContinue],
        activities=row.all(),
    ):
        handle = await env.client.start_workflow(
            JobWorkflow.run,
            JobInput(job_id=str(uuid4())),
            id=f"job-{uuid4()}",
            task_queue=queue,
        )
        for _ in range(3):
            await marked.wait()
            marked.clear()
            await handle.signal("wake")
        await marked.wait()
        marked.clear()
    async with Worker(
        env.client, task_queue=queue, workflows=[JobWorkflow], activities=row.all()
    ):
        await handle.signal("wake")
        await marked.wait()
        row.phase = Phase.CANCEL
        await handle.signal("wake")
        assert await handle.result() == "done"
    return handle


async def test_a_run_open_before_the_change_continues_as_new_at_its_next_wake() -> None:
    """The 110 runs open at deploy replay their old waits unchanged, then continue as
    new at the first wake the new worker takes, not only once the job ends."""
    row = FakeRow(Phase.ADMIT)
    async with await WorkflowEnvironment.start_time_skipping() as env:
        handle = await _upgraded_run(f"jobs-upgrade-{uuid4()}", env, row)
        histories = await _chain(env.client, handle.id)
    assert len(histories) == 3
    assert row.calls.count("mark_waiting") == 5
    for text in histories:
        await Replayer(workflows=[JobWorkflow]).replay_workflow(
            WorkflowHistory.from_json("upgraded", text)
        )


async def test_a_run_recorded_across_the_upgrade_still_replays() -> None:
    """Three old-shape waits, then the wake that continued it as new (recorded from
    this branch on a time-skipping server): later changes must keep replaying it."""
    recorded = (
        Path(__file__).parent / "data" / "job_workflow_continue_after_wait_history.json"
    )
    history = WorkflowHistory.from_json("job-upgraded", recorded.read_text())

    await Replayer(workflows=[JobWorkflow]).replay_workflow(history)

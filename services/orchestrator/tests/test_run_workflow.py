from __future__ import annotations

from datetime import timedelta
from uuid import uuid4

from temporalio import activity
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from ge_orchestrator.run_workflow import (
    RoundHandle,
    RoundInput,
    RoundOutcome,
    RunPlan,
    RunWorkflow,
    RunWorkflowInput,
)


class RunActivities:
    def __init__(self) -> None:
        self.calls: list[str] = []

    @activity.defn(name="run_prepare_inputs")
    async def prepare(self, request: RunWorkflowInput) -> RunPlan:
        self.calls.append("prepare")
        return RunPlan(round_total=2)

    @activity.defn(name="run_preflight_sandbox")
    async def preflight(self, request: RunWorkflowInput) -> None:
        self.calls.append("preflight")

    @activity.defn(name="run_check_ceiling")
    async def ceiling(self, request: RoundInput) -> None:
        self.calls.append(f"ceiling:{request.ordinal}")

    @activity.defn(name="run_launch_round")
    async def launch(self, request: RoundInput) -> RoundHandle:
        self.calls.append(f"launch:{request.ordinal}")
        return RoundHandle(
            ordinal=request.ordinal, external_id=f"round-{request.ordinal}"
        )

    @activity.defn(name="run_await_round")
    async def await_round(self, request: RoundHandle) -> RoundOutcome:
        self.calls.append(f"await:{request.ordinal}")
        return RoundOutcome(ordinal=request.ordinal, status="completed")

    @activity.defn(name="run_ingest_round")
    async def ingest(self, request: RoundOutcome) -> None:
        self.calls.append(f"ingest:{request.ordinal}")

    @activity.defn(name="run_discard_secrets")
    async def discard(self, request: RunWorkflowInput) -> None:
        self.calls.append("discard")

    def all(self) -> list[object]:
        return [
            self.prepare,
            self.preflight,
            self.ceiling,
            self.launch,
            self.await_round,
            self.ingest,
            self.discard,
        ]


async def _run_workflow(activities: RunActivities):
    async with await WorkflowEnvironment.start_time_skipping() as env:
        queue = f"run-test-{uuid4()}"
        async with Worker(
            env.client,
            task_queue=queue,
            workflows=[RunWorkflow],
            activities=activities.all(),
        ):
            return await env.client.execute_workflow(
                RunWorkflow.run,
                RunWorkflowInput(run_id=str(uuid4()), submission_id=str(uuid4())),
                id=f"run-{uuid4()}",
                task_queue=queue,
                execution_timeout=timedelta(minutes=5),
            )


async def test_run_workflow_owns_round_lifecycle_and_always_discards_secrets() -> None:
    activities = RunActivities()
    result = await _run_workflow(activities)

    assert result.status == "succeeded"
    assert result.completed_rounds == 2
    assert activities.calls == [
        "prepare",
        "preflight",
        "ceiling:0",
        "launch:0",
        "await:0",
        "ingest:0",
        "ceiling:1",
        "launch:1",
        "await:1",
        "ingest:1",
        "discard",
    ]


async def test_run_workflow_reports_a_failed_round_as_failed() -> None:
    class FailedRoundActivities(RunActivities):
        @activity.defn(name="run_await_round")
        async def await_round(self, request: RoundHandle) -> RoundOutcome:
            self.calls.append(f"await:{request.ordinal}")
            return RoundOutcome(ordinal=request.ordinal, status="failed")

    activities = FailedRoundActivities()

    result = await _run_workflow(activities)

    assert result.status == "failed"
    assert result.completed_rounds == 1
    assert activities.calls == [
        "prepare",
        "preflight",
        "ceiling:0",
        "launch:0",
        "await:0",
        "ingest:0",
        "discard",
    ]

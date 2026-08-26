from __future__ import annotations

import asyncio
from datetime import timedelta
from uuid import uuid4

import pytest
from temporalio import activity
from temporalio.client import WorkflowFailureError
from temporalio.exceptions import ApplicationError, CancelledError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from ge_api.services.temporal_control import TemporalDatasetWorkflowClient
from ge_core.config import TemporalSettings
from ge_orchestrator.dataset_workflow import (
    CurationResult,
    DatasetCancellationInput,
    DatasetFailureInput,
    DatasetPublishWorkflow,
    DatasetWorkflowInput,
    DatasetWorkflowResult,
    PublishResult,
)


class SuccessfulActivities:
    def __init__(self) -> None:
        self.calls: list[str] = []

    @activity.defn(name="dataset_prepare")
    async def prepare(self, request: DatasetWorkflowInput) -> int:
        self.calls.append("prepare")
        return 4

    @activity.defn(name="dataset_convert")
    async def convert(self, request: DatasetWorkflowInput) -> int:
        self.calls.append("convert")
        return 4

    @activity.defn(name="dataset_curate")
    async def curate(self, request: DatasetWorkflowInput) -> CurationResult:
        self.calls.append("curate")
        return CurationResult(
            manifest_digest="sha256:" + "a" * 64,
            task_total=4,
            failure_total=0,
        )

    @activity.defn(name="dataset_publish")
    async def publish(self, request: DatasetWorkflowInput) -> PublishResult:
        self.calls.append("publish")
        return PublishResult(status="accepted", dataset_id=str(uuid4()))

    @activity.defn(name="dataset_verify")
    async def verify(self, request: DatasetWorkflowInput) -> None:
        self.calls.append("verify")

    @activity.defn(name="dataset_replay")
    async def replay(self, request: DatasetWorkflowInput) -> None:
        self.calls.append("replay")

    @activity.defn(name="dataset_cleanup")
    async def cleanup(self, request: DatasetWorkflowInput) -> None:
        self.calls.append("cleanup")

    @activity.defn(name="dataset_mark_failed")
    async def mark_failed(self, request: DatasetFailureInput) -> None:
        self.calls.append(f"mark_failed:{request.error_code}")

    @activity.defn(name="dataset_mark_cancelled")
    async def mark_cancelled(self, request: DatasetCancellationInput) -> None:
        self.calls.append("mark_cancelled")

    def all(self) -> list[object]:
        return [
            self.prepare,
            self.convert,
            self.curate,
            self.publish,
            self.verify,
            self.replay,
            self.cleanup,
            self.mark_failed,
            self.mark_cancelled,
        ]


async def _run_workflow(activities: SuccessfulActivities) -> DatasetWorkflowResult:
    async with await WorkflowEnvironment.start_time_skipping() as env:
        task_queue = f"dataset-test-{uuid4()}"
        async with Worker(
            env.client,
            task_queue=task_queue,
            workflows=[DatasetPublishWorkflow],
            activities=activities.all(),
        ):
            return await env.client.execute_workflow(
                DatasetPublishWorkflow.run,
                DatasetWorkflowInput(
                    run_id=str(uuid4()),
                    definition_id=str(uuid4()),
                ),
                id=f"dataset-publish-{uuid4()}",
                task_queue=task_queue,
                execution_timeout=timedelta(minutes=5),
            )


async def test_workflow_publishes_only_after_zero_failure_curation() -> None:
    activities = SuccessfulActivities()

    result = await _run_workflow(activities)

    assert activities.calls == [
        "prepare",
        "convert",
        "curate",
        "publish",
        "verify",
        "replay",
        "cleanup",
    ]
    assert result.status == "succeeded"
    assert result.manifest_digest == "sha256:" + "a" * 64
    assert result.task_total == 4


async def test_workflow_refuses_partial_dataset_before_publish() -> None:
    class PartialActivities(SuccessfulActivities):
        @activity.defn(name="dataset_curate")
        async def curate(self, request: DatasetWorkflowInput) -> CurationResult:
            self.calls.append("curate")
            return CurationResult(
                manifest_digest="sha256:" + "b" * 64,
                task_total=3,
                failure_total=1,
            )

    activities = PartialActivities()

    with pytest.raises(WorkflowFailureError) as caught:
        await _run_workflow(activities)

    assert isinstance(caught.value.cause, ApplicationError)
    assert caught.value.cause.type == "curation_incomplete"
    assert activities.calls == [
        "prepare",
        "convert",
        "curate",
        "mark_failed:curation_incomplete",
    ]


async def test_workflow_persists_activity_failure_before_failing() -> None:
    class FailedPublishActivities(SuccessfulActivities):
        @activity.defn(name="dataset_publish")
        async def publish(self, request: DatasetWorkflowInput) -> PublishResult:
            self.calls.append("publish")
            raise ApplicationError(
                "publication_refused",
                type="publication_refused",
                non_retryable=True,
            )

    activities = FailedPublishActivities()

    with pytest.raises(WorkflowFailureError):
        await _run_workflow(activities)

    assert activities.calls == [
        "prepare",
        "convert",
        "curate",
        "publish",
        "mark_failed:publication_refused",
    ]


async def test_api_control_dispatches_json_safe_ids_into_typed_workflow() -> None:
    activities = SuccessfulActivities()
    async with await WorkflowEnvironment.start_time_skipping() as env:
        queue = f"dataset-control-test-{uuid4()}"
        control = TemporalDatasetWorkflowClient(
            TemporalSettings(dataset_task_queue=queue), client=env.client
        )
        async with Worker(
            env.client,
            task_queue=queue,
            workflows=[DatasetPublishWorkflow],
            activities=activities.all(),
        ):
            run_id = uuid4()
            workflow_id = await control.start(run_id=run_id, definition_id=uuid4())
            result = await env.client.get_workflow_handle(workflow_id).result()

    assert result["status"] == "succeeded"
    assert workflow_id == f"dataset-publish-{run_id}"


class BlockingActivities(SuccessfulActivities):
    def __init__(self) -> None:
        super().__init__()
        self.started = asyncio.Event()

    @activity.defn(name="dataset_prepare")
    async def prepare(self, request: DatasetWorkflowInput) -> int:
        self.calls.append("prepare")
        self.started.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")


async def test_workflow_finalizes_projection_and_preserves_cancelled_outcome() -> None:
    activities = BlockingActivities()
    async with await WorkflowEnvironment.start_time_skipping() as env:
        queue = f"dataset-cancel-test-{uuid4()}"
        async with Worker(
            env.client,
            task_queue=queue,
            workflows=[DatasetPublishWorkflow],
            activities=activities.all(),
        ):
            handle = await env.client.start_workflow(
                DatasetPublishWorkflow.run,
                DatasetWorkflowInput(
                    run_id=str(uuid4()),
                    definition_id=str(uuid4()),
                ),
                id=f"dataset-publish-{uuid4()}",
                task_queue=queue,
            )
            await asyncio.wait_for(activities.started.wait(), timeout=5)
            await handle.cancel()
            with pytest.raises(WorkflowFailureError) as caught:
                await handle.result()

    assert isinstance(caught.value.cause, CancelledError)
    assert activities.calls == ["prepare", "mark_cancelled"]

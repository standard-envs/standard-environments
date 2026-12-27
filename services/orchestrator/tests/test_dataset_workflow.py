from __future__ import annotations

import asyncio
import shutil
from datetime import timedelta
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from images_stub import RecordingFollowupWorkflow, RecordingImagesWorkflow
from temporalio import activity, workflow
from temporalio.api.enums.v1 import EventType, TimeoutType
from temporalio.client import WorkflowFailureError, WorkflowHistory
from temporalio.exceptions import (
    ActivityError,
    ApplicationError,
    CancelledError,
    WorkflowAlreadyStartedError,
)
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from ge_api.services.dataset_pipelines import (
    PipelineWorkflowClosed,
    PipelineWorkflowMissing,
)
from ge_api.services.harbor_dataset_import import ImportDiagnostic, ImportReport
from ge_api.services.temporal_control import TemporalDatasetWorkflowClient
from ge_api.settings import ApiSettings
from ge_core.config import TemporalSettings
from ge_core.dataset_pipeline import DatasetPipelineDefinition
from ge_orchestrator import dataset_workflow
from ge_orchestrator.dataset_activities import (
    DatasetActivities,
    _pinned_definition,
    _publication_failure,
)
from ge_orchestrator.dataset_workflow import (
    PULSED_ACTIVITIES,
    ClassificationResult,
    CurationResult,
    DatasetCancellationInput,
    DatasetCliRunFollowupWorkflow,
    DatasetFailureInput,
    DatasetPublishWorkflow,
    DatasetWorkflowInput,
    DatasetWorkflowResult,
    PublishResult,
)


def _definition() -> DatasetPipelineDefinition:
    return DatasetPipelineDefinition(
        catalog_dataset_id="example/ready",
        dataset_root=PurePosixPath("ready"),
        tasks_path=PurePosixPath("ready/tasks"),
        manifest_path=PurePosixPath("ready/tasks/dataset.toml"),
        task_index_path=PurePosixPath("ready/task-index.json"),
        source_id="example/source",
        source_revision="a" * 40,
        family="test-family",
        readiness="runnable",
        task_count=4,
        adapter_name="catalog-adoption",
        adapter_version="1",
        mapping_digest="sha256:" + "c" * 64,
        admission_path=PurePosixPath("ready/admission.json"),
        admission_digest="sha256:" + "d" * 64,
        admission_decision="pass",
    )


def _workflow_input(*, auto_publish_images: bool = False) -> DatasetWorkflowInput:
    return DatasetWorkflowInput(
        run_id=str(uuid4()),
        definition_id=str(uuid4()),
        definition=_definition().model_dump(mode="json"),
        taxonomy_task_budget=2,
        auto_publish_images=auto_publish_images,
    )


class SuccessfulActivities:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.details: list[str | None] = []

    @activity.defn(name="dataset_stop_before_prepare")
    async def stop_before_prepare(self, request: DatasetWorkflowInput) -> bool:
        """No cancel is on the row, so the stages run; kept out of `calls`."""
        return False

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

    @activity.defn(name="dataset_classify")
    async def classify(self, request: DatasetWorkflowInput) -> ClassificationResult:
        self.calls.append("classify")
        return ClassificationResult(
            report_digest="sha256:" + "c" * 64,
            task_total=4,
            unresolved_total=0,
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
        self.details.append(request.error_detail)

    @activity.defn(name="dataset_mark_cancelled")
    async def mark_cancelled(self, request: DatasetCancellationInput) -> None:
        self.calls.append("mark_cancelled")

    def all(self) -> list[object]:
        return [
            self.stop_before_prepare,
            self.prepare,
            self.convert,
            self.curate,
            self.classify,
            self.publish,
            self.verify,
            self.replay,
            self.cleanup,
            self.mark_failed,
            self.mark_cancelled,
        ]


async def _run_workflow(
    activities: SuccessfulActivities,
    *,
    auto_publish_images: bool = False,
    check_no_image_child: bool = False,
) -> DatasetWorkflowResult:
    """Run the parent and check image child starts when requested."""
    async with await WorkflowEnvironment.start_time_skipping() as env:
        task_queue = f"dataset-test-{uuid4()}"
        async with Worker(
            env.client,
            task_queue=task_queue,
            workflows=[
                DatasetPublishWorkflow,
                RecordingImagesWorkflow,
                RecordingFollowupWorkflow,
            ],
            activities=activities.all(),
        ):
            handle = await env.client.start_workflow(
                DatasetPublishWorkflow.run,
                _workflow_input(auto_publish_images=auto_publish_images),
                id=f"dataset-publish-{uuid4()}",
                task_queue=task_queue,
                execution_timeout=timedelta(minutes=5),
            )
            result = await handle.result()
            if auto_publish_images:
                child = env.client.get_workflow_handle(
                    f"dataset-images/auto/{result.dataset_id}"
                )
                assert await child.result() == _definition().catalog_dataset_id
            elif check_no_image_child:
                assert not _child_starts(
                    await handle.fetch_history(), "DatasetImagesWorkflow"
                )
            return result


async def test_workflow_publishes_only_after_zero_failure_curation() -> None:
    activities = SuccessfulActivities()

    result = await _run_workflow(activities)

    assert activities.calls == [
        "prepare",
        "convert",
        "curate",
        "classify",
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


async def test_workflow_keeps_a_failed_activity_message_as_the_run_detail() -> None:
    """A refusal's own message reaches mark_failed, but a bare code adds none."""

    class RefusedActivities(SuccessfulActivities):
        """Activities whose prepare refuses with a message naming the task."""

        @activity.defn(name="dataset_prepare")
        async def prepare(self, request: DatasetWorkflowInput) -> int:
            """Refuse with a message that names the oversized task."""
            raise ApplicationError(
                "task ale/big exceeds max_task_bytes (9 bytes > 8)",
                type="output_inventory:limit_exceeded",
                non_retryable=True,
            )

    class BareCodeActivities(SuccessfulActivities):
        """Activities whose prepare refuses with a message that is only the code."""

        @activity.defn(name="dataset_prepare")
        async def prepare(self, request: DatasetWorkflowInput) -> int:
            """Refuse with a message that only repeats the code."""
            raise ApplicationError(
                "admission_receipt:missing",
                type="admission_receipt:missing",
                non_retryable=True,
            )

    refused = RefusedActivities()
    bare = BareCodeActivities()
    with pytest.raises(WorkflowFailureError):
        await _run_workflow(refused)
    with pytest.raises(WorkflowFailureError):
        await _run_workflow(bare)

    assert refused.details == ["task ale/big exceeds max_task_bytes (9 bytes > 8)"]
    assert bare.details == [None]


async def test_workflow_publishes_flagged_low_confidence_taxonomy() -> None:
    class BestGuessActivities(SuccessfulActivities):
        @activity.defn(name="dataset_classify")
        async def classify(self, request: DatasetWorkflowInput) -> ClassificationResult:
            self.calls.append("classify")
            return ClassificationResult(
                report_digest="sha256:" + "c" * 64,
                task_total=4,
                unresolved_total=1,
            )

    activities = BestGuessActivities()

    result = await _run_workflow(activities)

    assert result.status == "succeeded"
    assert "publish" in activities.calls
    assert not any(call.startswith("mark_failed") for call in activities.calls)


async def test_workflow_refuses_partial_taxonomy_before_publish() -> None:
    class PartialTaxonomyActivities(SuccessfulActivities):
        @activity.defn(name="dataset_classify")
        async def classify(self, request: DatasetWorkflowInput) -> ClassificationResult:
            self.calls.append("classify")
            return ClassificationResult(
                report_digest="sha256:" + "c" * 64,
                task_total=3,
                unresolved_total=0,
            )

    activities = PartialTaxonomyActivities()

    with pytest.raises(WorkflowFailureError) as caught:
        await _run_workflow(activities)

    assert isinstance(caught.value.cause, ApplicationError)
    assert caught.value.cause.type == "taxonomy_classification_incomplete"
    assert activities.calls == [
        "prepare",
        "convert",
        "curate",
        "classify",
        "mark_failed:taxonomy_classification_incomplete",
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
        "classify",
        "publish",
        "mark_failed:publication_refused",
    ]


async def test_refused_publication_keeps_its_reason_as_the_run_error_detail() -> None:
    report = ImportReport(
        "refused",
        "sha256:" + "a" * 64,
        "ge.harbor-dataset-manifest/v1",
        ("fixture/dataset", "1.0.0", "sha256", "b" * 64),
        1,
        0,
        (
            ImportDiagnostic(
                "publication_conflict",
                "storage",
                "storage",
                "dataset publication refused: publication_conflict",
            ),
        ),
    )

    class RefusedPublishActivities(SuccessfulActivities):
        """Publish refuses with the error the real activity raises."""

        @activity.defn(name="dataset_publish")
        async def publish(self, request: DatasetWorkflowInput) -> PublishResult:
            """Refuse the publication as `_publish_once` does."""
            self.calls.append("publish")
            raise _publication_failure(report)

    activities = RefusedPublishActivities()

    with pytest.raises(WorkflowFailureError):
        await _run_workflow(activities)

    assert activities.calls[-1] == "mark_failed:publication_refused"
    assert activities.details == [
        "publication_conflict: dataset publication refused: publication_conflict"
    ]


async def test_legacy_workflow_input_fails_closed_and_marks_run_failed() -> None:
    class LegacyInputActivities(SuccessfulActivities):
        @activity.defn(name="dataset_prepare")
        async def prepare(self, request: DatasetWorkflowInput) -> int:
            self.calls.append("prepare")
            current = SimpleNamespace(
                **_definition().model_dump(mode="json"),
                active=True,
            )
            return _pinned_definition(request, current).task_count

    activities = LegacyInputActivities()
    async with await WorkflowEnvironment.start_time_skipping() as env:
        queue = f"dataset-legacy-input-test-{uuid4()}"
        async with Worker(
            env.client,
            task_queue=queue,
            workflows=[DatasetPublishWorkflow],
            activities=activities.all(),
        ):
            with pytest.raises(WorkflowFailureError) as caught:
                await asyncio.wait_for(
                    env.client.execute_workflow(
                        DatasetPublishWorkflow.run,
                        {
                            "run_id": str(uuid4()),
                            "definition_id": str(uuid4()),
                        },
                        id=f"dataset-publish-{uuid4()}",
                        task_queue=queue,
                        execution_timeout=timedelta(minutes=5),
                    ),
                    timeout=5,
                )

    assert isinstance(caught.value.cause, ActivityError)
    assert isinstance(caught.value.cause.cause, ApplicationError)
    assert caught.value.cause.cause.type == "catalog_definition_snapshot_invalid"
    assert activities.calls == [
        "prepare",
        "mark_failed:catalog_definition_snapshot_invalid",
    ]


async def test_api_control_dispatches_pinned_definition_into_typed_workflow() -> None:
    class InspectingActivities(SuccessfulActivities):
        def __init__(self) -> None:
            super().__init__()
            self.requests: list[DatasetWorkflowInput] = []

        @activity.defn(name="dataset_prepare")
        async def prepare(self, request: DatasetWorkflowInput) -> int:
            self.requests.append(request)
            return await super().prepare(request)

    activities = InspectingActivities()
    definition = _definition()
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
            workflow_id = await control.start(
                run_id=run_id,
                definition_id=uuid4(),
                definition=definition,
            )
            result = await env.client.get_workflow_handle(workflow_id).result()

    assert result["status"] == "succeeded"
    assert workflow_id == f"dataset-publish-{run_id}"
    assert activities.requests[0].definition == definition.model_dump(mode="json")
    assert activities.requests[0].definition["readiness"] == "runnable"
    assert activities.requests[0].definition["admission_digest"] == (
        "sha256:" + "d" * 64
    )
    assert activities.requests[0].definition["source_revision"] == "a" * 40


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
                _workflow_input(),
                id=f"dataset-publish-{uuid4()}",
                task_queue=queue,
            )
            await asyncio.wait_for(activities.started.wait(), timeout=5)
            await handle.cancel()
            with pytest.raises(WorkflowFailureError) as caught:
                await handle.result()

    assert isinstance(caught.value.cause, CancelledError)
    assert activities.calls == ["prepare", "mark_cancelled"]


class CancelledOnTheRow(SuccessfulActivities):
    """The row holds the cancel request_cancel wrote before it started this run."""

    @activity.defn(name="dataset_stop_before_prepare")
    async def stop_before_prepare(self, request: DatasetWorkflowInput) -> bool:
        """Report the recorded cancel."""
        return True


async def test_a_run_cancelled_before_its_execution_began_runs_no_stage() -> None:
    """An execution a cancel started finishes cancelled from the row, with no Temporal
    cancel needed: no admission validation, classification or publish runs."""
    activities = CancelledOnTheRow()
    async with await WorkflowEnvironment.start_time_skipping() as env:
        queue = f"dataset-cancel-row-test-{uuid4()}"
        control = TemporalDatasetWorkflowClient(
            TemporalSettings(dataset_task_queue=queue), client=env.client
        )
        async with Worker(
            env.client,
            task_queue=queue,
            workflows=[DatasetPublishWorkflow],
            activities=activities.all(),
        ):
            workflow_id = await control.start(
                run_id=uuid4(), definition_id=uuid4(), definition=_definition()
            )
            handle = env.client.get_workflow_handle(workflow_id)
            with pytest.raises(WorkflowFailureError) as caught:
                await handle.result()
            history = await handle.fetch_history()

    assert isinstance(caught.value.cause, CancelledError)
    assert activities.calls == ["mark_cancelled"]
    check = next(
        event.activity_task_scheduled_event_attributes
        for event in history.events
        if event.event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED
    )
    assert check.activity_type.name == "dataset_stop_before_prepare"
    assert check.start_to_close_timeout.ToTimedelta() == timedelta(seconds=30)


class HeldFirstStep(SuccessfulActivities):
    """Holds the execution's first activity open until the test has sent its cancel."""

    def __init__(self) -> None:
        """Start with both events clear: the step has not begun and is not released."""
        super().__init__()
        self.first_step = asyncio.Event()
        self.release = asyncio.Event()

    @activity.defn(name="dataset_stop_before_prepare")
    async def stop_before_prepare(self, request: DatasetWorkflowInput) -> bool:
        """Hold the check open, then report the recorded cancel."""
        self.first_step.set()
        await self.release.wait()
        return True

    @activity.defn(name="dataset_prepare")
    async def prepare(self, request: DatasetWorkflowInput) -> int:
        """Record the stage and hold it open, as admission validation would."""
        self.calls.append("prepare")
        self.first_step.set()
        await self.release.wait()
        return 4


async def test_a_cancel_sent_straight_after_the_start_runs_no_stage() -> None:
    """A Temporal cancel that lands while the execution takes its first step reaches
    mark_cancelled before prepare, classification or publish can run."""
    activities = HeldFirstStep()
    async with await WorkflowEnvironment.start_time_skipping() as env:
        queue = f"dataset-cancel-race-test-{uuid4()}"
        control = TemporalDatasetWorkflowClient(
            TemporalSettings(dataset_task_queue=queue), client=env.client
        )
        async with Worker(
            env.client,
            task_queue=queue,
            workflows=[DatasetPublishWorkflow],
            activities=activities.all(),
        ):
            workflow_id = await control.start(
                run_id=uuid4(), definition_id=uuid4(), definition=_definition()
            )
            await asyncio.wait_for(activities.first_step.wait(), timeout=5)
            await control.cancel(workflow_id=workflow_id)
            with pytest.raises(WorkflowFailureError) as caught:
                await env.client.get_workflow_handle(workflow_id).result()
            activities.release.set()

    assert isinstance(caught.value.cause, CancelledError)
    assert activities.calls == ["mark_cancelled"]


async def test_one_run_id_gets_one_execution_however_often_it_is_started() -> None:
    """A second start attaches to the running execution; once it closed, a start reruns
    nothing and says so, and a cancel is accepted and runs nothing."""
    activities = BlockingActivities()
    async with await WorkflowEnvironment.start_time_skipping() as env:
        queue = f"dataset-one-execution-test-{uuid4()}"
        control = TemporalDatasetWorkflowClient(
            TemporalSettings(dataset_task_queue=queue), client=env.client
        )
        run_id = uuid4()
        async with Worker(
            env.client,
            task_queue=queue,
            workflows=[DatasetPublishWorkflow],
            activities=activities.all(),
        ):
            workflow_id = await control.start(
                run_id=run_id, definition_id=uuid4(), definition=_definition()
            )
            handle = env.client.get_workflow_handle(workflow_id)
            first = (await handle.describe()).run_id
            await asyncio.wait_for(activities.started.wait(), timeout=5)
            again = await control.start(
                run_id=run_id, definition_id=uuid4(), definition=_definition()
            )
            await control.cancel(workflow_id=workflow_id)
            with pytest.raises(WorkflowFailureError):
                await handle.result()
            with pytest.raises(PipelineWorkflowClosed):
                await control.start(
                    run_id=run_id, definition_id=uuid4(), definition=_definition()
                )
            # A cancel of the closed execution is accepted and runs nothing.
            await control.cancel(workflow_id=workflow_id)
            last = (await env.client.get_workflow_handle(workflow_id).describe()).run_id

    assert again == workflow_id
    assert last == first
    assert activities.calls == ["prepare", "mark_cancelled"]


async def test_closed_status_is_none_while_running_then_names_the_close() -> None:
    """One describe: None while the execution runs, its close status once closed."""
    activities = BlockingActivities()
    async with await WorkflowEnvironment.start_time_skipping() as env:
        queue = f"dataset-closed-status-test-{uuid4()}"
        control = TemporalDatasetWorkflowClient(
            TemporalSettings(dataset_task_queue=queue), client=env.client
        )
        async with Worker(
            env.client,
            task_queue=queue,
            workflows=[DatasetPublishWorkflow],
            activities=activities.all(),
        ):
            workflow_id = await control.start(
                run_id=uuid4(), definition_id=uuid4(), definition=_definition()
            )
            await asyncio.wait_for(activities.started.wait(), timeout=5)
            running = await control.closed_status(workflow_id=workflow_id)
            await env.client.get_workflow_handle(workflow_id).terminate("operator")
            closed = await control.closed_status(workflow_id=workflow_id)

    assert running is None
    assert closed == "terminated"


async def test_cancelling_an_id_with_no_execution_is_a_missing_workflow() -> None:
    """A cancel of an id Temporal never started says so, so the API can start it."""
    async with await WorkflowEnvironment.start_time_skipping() as env:
        control = TemporalDatasetWorkflowClient(TemporalSettings(), client=env.client)

        with pytest.raises(PipelineWorkflowMissing):
            await control.cancel(workflow_id=f"dataset-publish-{uuid4()}")


async def test_each_publication_revision_can_start_its_image_publish(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two accepted revisions of the same catalog can publish images concurrently."""
    first_id, second_id = str(uuid4()), str(uuid4())
    publications = iter(
        [
            PublishResult("accepted", first_id),
            PublishResult("accepted", second_id),
            PublishResult("duplicate", second_id),
        ]
    )
    activity_results = {
        "dataset_stop_before_prepare": False,
        "dataset_prepare": 4,
        "dataset_convert": 4,
        "dataset_curate": CurationResult("sha256:" + "a" * 64, 4, 0),
        "dataset_classify": ClassificationResult("sha256:" + "c" * 64, 4, 0),
        "dataset_verify": None,
        "dataset_replay": None,
        "dataset_cleanup": None,
    }
    started: list[str] = []

    def execute(name: str, _request: object, **_options: object) -> Any:
        """Return the publication receipts and successful stage results."""
        if name == "dataset_publish":
            return next(publications)
        return activity_results[name]

    def start(
        workflow_type: str, _request: object, *, id: str, **_options: object
    ) -> None:
        """Keep every accepted child open for the duration of the test."""
        if id in started:
            raise WorkflowAlreadyStartedError(id, workflow_type)
        started.append(id)

    monkeypatch.setattr(workflow, "patched", lambda _patch_id: True)
    monkeypatch.setattr(
        workflow,
        "get_external_workflow_handle",
        lambda _workflow_id: SimpleNamespace(signal=AsyncMock()),
    )
    monkeypatch.setattr(workflow, "info", lambda: SimpleNamespace(task_queue="dataset"))
    monkeypatch.setattr(workflow, "execute_activity", AsyncMock(side_effect=execute))
    monkeypatch.setattr(workflow, "start_child_workflow", AsyncMock(side_effect=start))

    for _ in range(3):
        await DatasetPublishWorkflow().run(_workflow_input(auto_publish_images=True))

    assert [
        child_id for child_id in started if child_id.startswith("dataset-images/")
    ] == [
        f"dataset-images/auto/{first_id}",
        f"dataset-images/auto/{second_id}",
    ]


async def test_a_published_dataset_starts_its_image_publish_detached() -> None:
    """When auto image publish is opted in, the pipeline hands the images
    workflow its dataset the moment it lands (166)."""
    activities = SuccessfulActivities()
    result = await _run_workflow(
        activities,
        auto_publish_images=True,
    )
    assert result.status == "succeeded"
    assert activities.calls[-3:] == ["verify", "replay", "cleanup"]


async def test_auto_image_publish_is_off_by_default() -> None:
    """The auto build runs a dataset's build.sh on the build host, so it stays
    dormant unless opted in; a default publish starts no images child (175)."""
    activities = SuccessfulActivities()
    result = await _run_workflow(activities, check_no_image_child=True)
    assert result.status == "succeeded"
    assert activities.calls[-3:] == ["verify", "replay", "cleanup"]


def _activity_events(
    history: WorkflowHistory, event_type: EventType.ValueType
) -> list[Any]:
    """The history's events of one type."""
    return [event for event in history.events if event.event_type == event_type]


def _started_attempts(history: WorkflowHistory) -> dict[str, Any]:
    """The last started event of each activity: its attempt and last failure."""
    scheduled = EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED
    names = {
        event.event_id: event.activity_task_scheduled_event_attributes.activity_type
        for event in _activity_events(history, scheduled)
    }
    started = EventType.EVENT_TYPE_ACTIVITY_TASK_STARTED
    return {
        names[attributes.scheduled_event_id].name: attributes
        for attributes in (
            event.activity_task_started_event_attributes
            for event in _activity_events(history, started)
        )
    }


async def test_long_stages_carry_a_heartbeat_timeout_and_short_ones_do_not() -> None:
    """A dead worker's long stage retries after ten minutes; start-to-close is 24 h, and
    30 s for the row check before prepare."""
    activities = SuccessfulActivities()
    async with await WorkflowEnvironment.start_time_skipping() as env:
        queue = f"dataset-options-test-{uuid4()}"
        async with Worker(
            env.client,
            task_queue=queue,
            workflows=[DatasetPublishWorkflow, DatasetCliRunFollowupWorkflow],
            activities=activities.all(),
        ):
            handle = await env.client.start_workflow(
                DatasetPublishWorkflow.run,
                _workflow_input(),
                id=f"dataset-publish-{uuid4()}",
                task_queue=queue,
            )
            await handle.result()
            history = await handle.fetch_history()

    scheduled = {
        event.activity_task_scheduled_event_attributes.activity_type.name: (
            event.activity_task_scheduled_event_attributes
        )
        for event in _activity_events(
            history, EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED
        )
    }
    # The follow-up runs in its own child, so the parent's history has the rest.
    assert set(scheduled) >= PULSED_ACTIVITIES - {"dataset_cli_run_followup"}
    for name, attributes in scheduled.items():
        heartbeat = attributes.heartbeat_timeout.ToTimedelta()
        assert heartbeat == (
            timedelta(minutes=10) if name in PULSED_ACTIVITIES else timedelta(0)
        ), name
        assert attributes.start_to_close_timeout.ToTimedelta() == (
            timedelta(seconds=30)
            if name == "dataset_stop_before_prepare"
            else timedelta(hours=24)
        ), name


class DeadCurateWorker(SuccessfulActivities):
    """Curate's first attempt never pulses nor completes, as on a host that died."""

    @activity.defn(name="dataset_curate")
    async def curate(self, request: DatasetWorkflowInput) -> CurationResult:
        """Hang without a pulse on attempt 1; curate on later attempts."""
        if activity.info().attempt == 1:
            self.calls.append("curate:dead")
            await asyncio.Event().wait()
        self.calls.append(f"curate:attempt-{activity.info().attempt}")
        return await super().curate(request)


async def test_a_stage_whose_worker_died_retries_on_its_heartbeat_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The dev server times out the dead attempt by its heartbeat (shrunk to 1 s); the
    time-skipping server keeps time still while an activity runs."""
    temporal_bin = shutil.which("temporal")
    if temporal_bin is None:
        pytest.skip("the temporal CLI (mise.toml) is not installed")
    monkeypatch.setattr(
        "ge_orchestrator.dataset_workflow._HEARTBEAT_TIMEOUT", timedelta(seconds=1)
    )
    activities = DeadCurateWorker()
    async with await WorkflowEnvironment.start_local(
        dev_server_existing_path=temporal_bin, ui=False
    ) as env:
        queue = f"dataset-dead-worker-test-{uuid4()}"
        async with Worker(
            env.client,
            task_queue=queue,
            workflows=[DatasetPublishWorkflow],
            activities=activities.all(),
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await env.client.start_workflow(
                DatasetPublishWorkflow.run,
                _workflow_input(),
                id=f"dataset-publish-{uuid4()}",
                task_queue=queue,
            )
            result = await handle.result()
            history = await handle.fetch_history()

    assert result.status == "succeeded"
    assert activities.calls[:5] == [
        "prepare",
        "convert",
        "curate:dead",
        "curate:attempt-2",
        "curate",
    ]
    retry = _started_attempts(history)["dataset_curate"]
    assert retry.attempt == 2
    timed_out = retry.last_failure.timeout_failure_info
    assert timed_out.timeout_type == TimeoutType.TIMEOUT_TYPE_HEARTBEAT


async def test_a_worker_shutdown_retries_the_stage_and_never_cancels_the_run() -> None:
    """A stage cut off by shutdown fails as retryable WorkerShutdown, so the next
    worker retries it and the run is never marked cancelled."""
    temporal_bin = shutil.which("temporal")
    if temporal_bin is None:
        pytest.skip("the temporal CLI (mise.toml) is not installed")
    stopping = BlockingActivities()
    successor = SuccessfulActivities()
    async with await WorkflowEnvironment.start_local(
        dev_server_existing_path=temporal_bin, ui=False
    ) as env:
        queue = f"dataset-shutdown-test-{uuid4()}"
        async with Worker(
            env.client, task_queue=queue, workflows=[DatasetPublishWorkflow]
        ):
            first = Worker(
                env.client,
                task_queue=queue,
                activities=stopping.all(),
                graceful_shutdown_timeout=timedelta(0),
            )
            first_run = asyncio.create_task(first.run())
            handle = await env.client.start_workflow(
                DatasetPublishWorkflow.run,
                _workflow_input(),
                id=f"dataset-publish-{uuid4()}",
                task_queue=queue,
            )
            await asyncio.wait_for(stopping.started.wait(), timeout=5)
            await first.shutdown()
            await first_run
            async with Worker(env.client, task_queue=queue, activities=successor.all()):
                result = await handle.result()
                history = await handle.fetch_history()

    assert result.status == "succeeded"
    assert stopping.calls == ["prepare"]
    assert "mark_cancelled" not in successor.calls
    assert successor.calls[0] == "prepare"
    retry = _started_attempts(history)["dataset_prepare"]
    assert retry.attempt == 2
    shutdown = retry.last_failure.application_failure_info
    assert shutdown.type == "WorkerShutdown"
    assert not shutdown.non_retryable


async def test_an_import_failure_runs_once_and_a_shutdown_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Real nonzero exit fails once; WorkerShutdown retries; activity beats local."""
    calls = tmp_path / "calls"
    ok_calls = tmp_path / "ok_calls"
    script = tmp_path / "scripts" / "cli-run-followup.sh"
    script.parent.mkdir()
    script.write_text(
        f"#!/bin/sh\necho 1 >> {calls}\n"
        f'if [ "$(wc -l < {calls})" -eq 1 ]; then\n'
        "  echo /reports/run.json >&2\n"
        "  exit 1\n"
        "fi\n"
        "exit 0\n"
    )
    script.chmod(0o755)
    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.repo_root", lambda _start: tmp_path
    )
    real_activities = DatasetActivities(ApiSettings())
    attempts: list[int] = []

    @activity.defn(name="dataset_cli_run_followup")
    async def followup(run_id: str) -> None:
        """Run real cli_run_followup; inject one WorkerShutdown on run-2."""
        if run_id == "run-2":
            attempts.append(activity.info().attempt)
            if len(attempts) == 1:
                raise ApplicationError("worker shutdown", type="WorkerShutdown")
        await real_activities.cli_run_followup(run_id)

    async with (
        asyncio.timeout(10),
        await WorkflowEnvironment.start_time_skipping() as env,
    ):
        queue = f"followup-retry-{uuid4()}"
        async with Worker(
            env.client,
            task_queue=queue,
            workflows=[DatasetCliRunFollowupWorkflow],
            activities=[followup],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            with pytest.raises(WorkflowFailureError):
                await env.client.execute_workflow(
                    DatasetCliRunFollowupWorkflow.run,
                    "run-1",
                    id=f"followup-refused-{uuid4()}",
                    task_queue=queue,
                )
            script.write_text(f"#!/bin/sh\necho ok >> {ok_calls}\nexit 0\n")
            handle = await env.client.start_workflow(
                DatasetCliRunFollowupWorkflow.run,
                "run-2",
                id=f"followup-retried-{uuid4()}",
                task_queue=queue,
            )
            await handle.result()
            history = await handle.fetch_history()

    assert calls.read_text().splitlines() == ["1"]
    assert attempts == [1, 2]
    assert ok_calls.read_text().splitlines() == ["ok"]
    scheduled = _activity_events(history, EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED)[
        0
    ].activity_task_scheduled_event_attributes
    assert (
        scheduled.start_to_close_timeout.ToTimedelta()
        > dataset_workflow.CLI_RUN_FOLLOWUP_SUBPROCESS_TIMEOUT
    )


async def test_a_history_recorded_before_the_heartbeat_timeout_replays() -> None:
    """Run 711463c3's history, recorded mid-run without a heartbeat timeout, replays,
    so runs open at deploy time carry on."""
    from pathlib import Path

    from temporalio.worker import Replayer

    recorded = Path(__file__).parent / "data"
    recorded /= "dataset_publish_before_heartbeat_history.json"
    history = WorkflowHistory.from_json(
        "dataset-publish-711463c3", recorded.read_text()
    )

    await Replayer(workflows=[DatasetPublishWorkflow]).replay_workflow(history)


async def test_deferred_publish_releases_parent_and_fires_one_timer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A worker starts exactly one delayed resume after local retries."""
    from ge_orchestrator.dataset_workflow import DatasetRetryWorkflow

    class Interrupted(SuccessfulActivities):
        """Report deferral once after the transfer passes finish."""

        @activity.defn(name="dataset_publish")
        async def publish(self, request: DatasetWorkflowInput) -> PublishResult:
            """Keep a transport failure distinct from a rejected publication."""
            self.calls.append("publish")
            raise ApplicationError("pending", type="dataset_upload_deferred")

        @activity.defn(name="dataset_resume_upload")
        async def resume(self, run_id: str) -> None:
            """Only the application run id crosses the timer boundary."""
            self.calls.append("resume:" + run_id)

    temporal_bin = shutil.which("temporal")
    if temporal_bin is None:
        pytest.skip("the temporal CLI (mise.toml) is not installed")
    # The time-skipping server can leave an abandoned child's clock locked.
    monkeypatch.setattr("ge_orchestrator.dataset_workflow._retry_delay", lambda _: 0.5)
    a = Interrupted()
    request = _workflow_input()
    async with (
        asyncio.timeout(30),
        await WorkflowEnvironment.start_local(
            dev_server_existing_path=temporal_bin, ui=False
        ) as env,
    ):
        queue = f"defer-{uuid4()}"
        async with Worker(
            env.client,
            task_queue=queue,
            workflows=[DatasetPublishWorkflow, DatasetRetryWorkflow],
            activities=[*a.all(), a.resume],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            with pytest.raises(WorkflowFailureError):
                await env.client.execute_workflow(
                    DatasetPublishWorkflow.run,
                    request,
                    id=str(uuid4()),
                    task_queue=queue,
                )
            handle = env.client.get_workflow_handle("dataset-retry-" + request.run_id)
            await handle.result()
            history = await handle.fetch_history()
            assert (
                sum(
                    e.event_type == EventType.EVENT_TYPE_TIMER_STARTED
                    for e in history.events
                )
                == 1
            )
    assert a.calls == [
        "prepare",
        "convert",
        "curate",
        "classify",
        "publish",
        "mark_failed:dataset_upload_deferred",
        "resume:" + request.run_id,
    ]


async def test_retained_upload_skips_finished_stages_and_calls_replay() -> None:
    """A retained run resumes at publish without paying to classify again."""
    from dataclasses import replace

    a = SuccessfulActivities()
    request = replace(
        _workflow_input(),
        resume={"manifest_digest": "sha256:" + "a" * 64, "task_total": 4, "attempt": 1},
    )
    async with (
        asyncio.timeout(30),
        await WorkflowEnvironment.start_time_skipping() as env,
    ):
        queue = f"resume-{uuid4()}"
        async with Worker(
            env.client,
            task_queue=queue,
            workflows=[DatasetPublishWorkflow],
            activities=a.all(),
        ):
            result = await env.client.execute_workflow(
                DatasetPublishWorkflow.run, request, id=str(uuid4()), task_queue=queue
            )
    assert result.task_total == 4
    assert a.calls == ["publish", "verify", "replay", "cleanup"]


def _child_starts(history: WorkflowHistory, workflow_type: str) -> list[Any]:
    """Child starts of one workflow type the parent recorded."""
    return [
        event.start_child_workflow_execution_initiated_event_attributes
        for event in _activity_events(
            history, EventType.EVENT_TYPE_START_CHILD_WORKFLOW_EXECUTION_INITIATED
        )
        if (
            event.start_child_workflow_execution_initiated_event_attributes.workflow_type.name
            == workflow_type
        )
    ]


async def test_a_completed_publication_starts_the_followup_detached() -> None:
    """Cleanup starts the follow-up child, and the child outlives the parent."""
    activities = SuccessfulActivities()
    request = _workflow_input()
    async with (
        asyncio.timeout(30),
        await WorkflowEnvironment.start_time_skipping() as env,
    ):
        queue = f"followup-{uuid4()}"
        async with Worker(
            env.client,
            task_queue=queue,
            workflows=[DatasetPublishWorkflow, RecordingFollowupWorkflow],
            activities=activities.all(),
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await env.client.start_workflow(
                DatasetPublishWorkflow.run,
                request,
                id=f"dataset-publish-{uuid4()}",
                task_queue=queue,
            )
            result = await handle.result()
            followups = _child_starts(
                await handle.fetch_history(), "DatasetCliRunFollowupWorkflow"
            )
            child = env.client.get_workflow_handle("dataset-cli-run-followup")
            child_result = await child.result()
    assert len(followups) == 1
    assert followups[0].parent_close_policy == workflow.ParentClosePolicy.ABANDON
    assert result.status == "succeeded"
    assert child_result == request.run_id
    assert activities.calls[-1] == "cleanup"


async def test_a_failed_publication_starts_no_followup() -> None:
    """A curation failure ends the run before any follow-up child starts."""

    class PartialActivities(SuccessfulActivities):
        """A publication whose curation reports one failure."""

        @activity.defn(name="dataset_curate")
        async def curate(self, request: DatasetWorkflowInput) -> CurationResult:
            """Record the stage and return a curation with one failure."""
            self.calls.append("curate")
            return CurationResult("sha256:" + "a" * 64, 4, 1)

    activities = PartialActivities()
    async with (
        asyncio.timeout(30),
        await WorkflowEnvironment.start_time_skipping() as env,
    ):
        queue = f"followup-fail-{uuid4()}"
        async with Worker(
            env.client,
            task_queue=queue,
            workflows=[DatasetPublishWorkflow, RecordingFollowupWorkflow],
            activities=activities.all(),
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await env.client.start_workflow(
                DatasetPublishWorkflow.run,
                _workflow_input(),
                id=str(uuid4()),
                task_queue=queue,
            )
            with pytest.raises(WorkflowFailureError):
                await handle.result()
            followups = _child_starts(
                await handle.fetch_history(), "DatasetCliRunFollowupWorkflow"
            )
    assert followups == []
    assert activities.calls[-1].startswith("mark_failed:")


class _FollowupPasses:
    """Records each follow-up pass, and holds the first one when told to."""

    def __init__(self, *, hold_first: bool = False) -> None:
        """Initialize recorded pass calls and optional first-pass hold state."""
        self.calls: list[str] = []
        self.hold_first = hold_first
        self.release = asyncio.Event()

    @activity.defn(name="dataset_cli_run_followup")
    async def cli_run_followup(self, run_id: str) -> None:
        """Record the pass, waiting out the first one until released."""
        self.calls.append(run_id)
        if self.hold_first and len(self.calls) == 1:
            await self.release.wait()


async def _publish(client: Any, queue: str, activities: SuccessfulActivities) -> str:
    """Run one publication and return its id."""
    request = _workflow_input()
    await client.execute_workflow(
        DatasetPublishWorkflow.run,
        request,
        id=f"dataset-publish-{uuid4()}",
        task_queue=queue,
    )
    return request.run_id


async def test_a_second_publication_starts_its_own_followup() -> None:
    """A publication after the first follow-up closed starts the import again."""
    activities = SuccessfulActivities()
    passes = _FollowupPasses()
    async with (
        asyncio.timeout(30),
        await WorkflowEnvironment.start_time_skipping() as env,
    ):
        queue = f"followup-again-{uuid4()}"
        async with Worker(
            env.client,
            task_queue=queue,
            workflows=[DatasetPublishWorkflow, DatasetCliRunFollowupWorkflow],
            activities=[*activities.all(), passes.cli_run_followup],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            first = await _publish(env.client, queue, activities)
            await env.client.get_workflow_handle("dataset-cli-run-followup").result()
            second = await _publish(env.client, queue, activities)
            await env.client.get_workflow_handle("dataset-cli-run-followup").result()
    assert passes.calls == [first, second]


async def test_an_overlapping_publication_asks_for_another_pass() -> None:
    """A publication while the follow-up is open runs the import a second time."""
    activities = SuccessfulActivities()
    passes = _FollowupPasses(hold_first=True)
    async with (
        asyncio.timeout(30),
        await WorkflowEnvironment.start_time_skipping() as env,
    ):
        queue = f"followup-overlap-{uuid4()}"
        async with Worker(
            env.client,
            task_queue=queue,
            workflows=[DatasetPublishWorkflow, DatasetCliRunFollowupWorkflow],
            activities=[*activities.all(), passes.cli_run_followup],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            first = await _publish(env.client, queue, activities)
            await _publish(env.client, queue, activities)
            passes.release.set()
            await env.client.get_workflow_handle("dataset-cli-run-followup").result()
    # The ask signal carries no run id, so the second pass repeats the first's.
    assert passes.calls == [first, first]

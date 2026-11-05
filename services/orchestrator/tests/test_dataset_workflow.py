from __future__ import annotations

import asyncio
from datetime import timedelta
from pathlib import PurePosixPath
from types import SimpleNamespace
from uuid import uuid4

import pytest
from images_stub import RecordingImagesWorkflow
from temporalio import activity
from temporalio.client import WorkflowFailureError
from temporalio.exceptions import ActivityError, ApplicationError, CancelledError
from temporalio.service import RPCError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker
from temporalio.worker.workflow_sandbox import (
    SandboxedWorkflowRunner,
    SandboxRestrictions,
)

from ge_api.services.harbor_dataset_import import ImportDiagnostic, ImportReport
from ge_api.services.temporal_control import TemporalDatasetWorkflowClient
from ge_core.config import TemporalSettings
from ge_core.dataset_pipeline import DatasetPipelineDefinition
from ge_orchestrator import dataset_workflow
from ge_orchestrator.dataset_activities import (
    DatasetActivities,
    _pinned_definition,
    _publication_failure,
)
from ge_orchestrator.dataset_workflow import (
    ClassificationResult,
    CurationResult,
    DatasetCancellationInput,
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
    child_id: str | None = None,
    auto_publish_images: bool = False,
    child_absent: bool = False,
) -> DatasetWorkflowResult:
    async with await WorkflowEnvironment.start_time_skipping() as env:
        task_queue = f"dataset-test-{uuid4()}"
        async with Worker(
            env.client,
            task_queue=task_queue,
            workflows=[DatasetPublishWorkflow, RecordingImagesWorkflow],
            activities=activities.all(),
        ):
            result = await env.client.execute_workflow(
                DatasetPublishWorkflow.run,
                _workflow_input(auto_publish_images=auto_publish_images),
                id=f"dataset-publish-{uuid4()}",
                task_queue=task_queue,
                execution_timeout=timedelta(minutes=5),
            )
            if child_id is not None:
                child = env.client.get_workflow_handle(child_id)
                if child_absent:
                    # A never-started child has no execution to fetch.
                    with pytest.raises(RPCError):
                        await child.result()
                else:
                    prefix = "dataset-images/plain/"
                    assert await child.result() == child_id.removeprefix(prefix)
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


async def test_a_published_dataset_starts_its_image_publish_detached() -> None:
    """When auto image publish is opted in, the pipeline hands the images
    workflow its dataset the moment it lands (166)."""
    activities = SuccessfulActivities()
    dataset = _definition().catalog_dataset_id
    result = await _run_workflow(
        activities,
        child_id=f"dataset-images/plain/{dataset}",
        auto_publish_images=True,
    )
    assert result.status == "succeeded"
    assert activities.calls[-3:] == ["verify", "replay", "cleanup"]


async def test_auto_image_publish_is_off_by_default() -> None:
    """The auto build runs a dataset's build.sh on the build host, so it stays
    dormant unless opted in; a default publish starts no images child (175)."""
    activities = SuccessfulActivities()
    dataset = _definition().catalog_dataset_id
    result = await _run_workflow(
        activities,
        child_id=f"dataset-images/plain/{dataset}",
        child_absent=True,
    )
    assert result.status == "succeeded"
    assert activities.calls[-3:] == ["verify", "replay", "cleanup"]


async def test_every_pipeline_activity_is_scheduled_with_a_heartbeat_timeout() -> None:
    """A dead attempt must be noticed in minutes, not at the 24 hour timeout."""
    activities = SuccessfulActivities()
    async with await WorkflowEnvironment.start_time_skipping() as env:
        task_queue = f"dataset-test-{uuid4()}"
        async with Worker(
            env.client,
            task_queue=task_queue,
            workflows=[DatasetPublishWorkflow, RecordingImagesWorkflow],
            activities=activities.all(),
        ):
            handle = await env.client.start_workflow(
                DatasetPublishWorkflow.run,
                _workflow_input(),
                id=f"dataset-publish-{uuid4()}",
                task_queue=task_queue,
                execution_timeout=timedelta(minutes=5),
            )
            await handle.result()
            history = await handle.fetch_history()
    attributes = [
        event.activity_task_scheduled_event_attributes
        for event in history.events
        if event.HasField("activity_task_scheduled_event_attributes")
    ]
    scheduled = {
        item.activity_type.name: item.heartbeat_timeout.ToTimedelta()
        for item in attributes
    }
    # Releases restart the worker mid-publish; the long activities ride out many,
    # but each classify retry asks the paid taxonomy model again.
    ceilings = {
        item.activity_type.name: item.retry_policy.maximum_attempts
        for item in attributes
    }
    assert ceilings == {
        name: 5 if name == "dataset_classify" else 20 for name in ceilings
    }
    assert "dataset_classify" in ceilings
    assert set(scheduled) == {f"dataset_{call}" for call in activities.calls}
    assert all(
        timeout == dataset_workflow._HEARTBEAT_TIMEOUT for timeout in scheduled.values()
    )
    # The failure path also goes through `_activity`, so it must beat as well.
    for name in {*scheduled, "dataset_mark_failed"}:
        method = getattr(DatasetActivities, name.removeprefix("dataset_"))
        assert hasattr(method, "__wrapped__"), f"{name} does not heartbeat"
    assert timedelta(0) < dataset_workflow._HEARTBEAT_TIMEOUT <= timedelta(minutes=10)


async def test_workflow_outlasts_repeated_worker_restarts_on_one_activity() -> None:
    """Six release restarts in a row must not fail the run."""

    class RestartedActivities(SuccessfulActivities):
        """Publish fails on its first six attempts."""

        attempts = 0

        @activity.defn(name="dataset_publish")
        async def publish(self, request: DatasetWorkflowInput) -> PublishResult:
            """Fail like an attempt cut by a worker restart, then succeed."""
            self.attempts += 1
            if self.attempts <= 6:
                raise RuntimeError("Worker is shutting down")
            return PublishResult(status="accepted", dataset_id=str(uuid4()))

    activities = RestartedActivities()

    result = await _run_workflow(activities)

    assert result.status == "succeeded"
    assert activities.attempts == 7


async def test_workflow_retries_an_attempt_that_stops_heartbeating(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A lost attempt never heartbeats again; the timeout must hand it to a retry."""

    class LostAttemptActivities(SuccessfulActivities):
        """Publish hangs silently on its first attempt, as a killed worker would."""

        attempts = 0

        @activity.defn(name="dataset_publish")
        async def publish(self, request: DatasetWorkflowInput) -> PublishResult:
            """Hang without heartbeating once, then succeed."""
            self.attempts += 1
            if self.attempts == 1:
                await asyncio.Event().wait()
            return PublishResult(status="accepted", dataset_id=str(uuid4()))

    activities = LostAttemptActivities()
    # Time does not skip while an activity runs, so shrink the real timeout; the
    # workflow module passes through the sandbox so the patched value is read.
    monkeypatch.setattr(dataset_workflow, "_HEARTBEAT_TIMEOUT", timedelta(seconds=1))
    runner = SandboxedWorkflowRunner(
        restrictions=SandboxRestrictions.default.with_passthrough_modules(
            "ge_orchestrator.dataset_workflow"
        )
    )

    async with await WorkflowEnvironment.start_time_skipping() as env:
        task_queue = f"dataset-test-{uuid4()}"
        async with Worker(
            env.client,
            task_queue=task_queue,
            workflows=[DatasetPublishWorkflow, RecordingImagesWorkflow],
            activities=activities.all(),
            workflow_runner=runner,
        ):
            handle = await env.client.start_workflow(
                DatasetPublishWorkflow.run,
                _workflow_input(),
                id=f"dataset-publish-{uuid4()}",
                task_queue=task_queue,
                execution_timeout=timedelta(hours=1),
            )
            result = await asyncio.wait_for(handle.result(), timeout=60)

    assert result.status == "succeeded"
    assert activities.attempts == 2


async def test_cancellation_finalizer_keeps_the_short_retry_ceiling() -> None:
    """The 20-attempt ceiling is for restart-prone activities, not the finalizer."""

    class HangingActivities(SuccessfulActivities):
        """Prepare hangs so the run can be cancelled while it is in flight."""

        started = False

        @activity.defn(name="dataset_prepare")
        async def prepare(self, request: DatasetWorkflowInput) -> int:
            """Hang until the run is cancelled."""
            self.started = True
            await asyncio.Event().wait()
            return 4

    activities = HangingActivities()
    async with await WorkflowEnvironment.start_time_skipping() as env:
        task_queue = f"dataset-test-{uuid4()}"
        async with Worker(
            env.client,
            task_queue=task_queue,
            workflows=[DatasetPublishWorkflow, RecordingImagesWorkflow],
            activities=activities.all(),
        ):
            handle = await env.client.start_workflow(
                DatasetPublishWorkflow.run,
                _workflow_input(),
                id=f"dataset-publish-{uuid4()}",
                task_queue=task_queue,
                execution_timeout=timedelta(minutes=5),
            )
            async with asyncio.timeout(60):
                while not activities.started:
                    await asyncio.sleep(0.05)
            await handle.cancel()
            with pytest.raises(WorkflowFailureError):
                await handle.result()
            history = await handle.fetch_history()
    finalizer = [
        event.activity_task_scheduled_event_attributes
        for event in history.events
        if event.HasField("activity_task_scheduled_event_attributes")
        and event.activity_task_scheduled_event_attributes.activity_type.name
        == "dataset_mark_cancelled"
    ]
    assert [item.retry_policy.maximum_attempts for item in finalizer] == [5]


async def test_failure_finalizer_keeps_the_short_retry_ceiling() -> None:
    """`dataset_mark_failed` is as short as the cancel finalizer and caps alike."""

    class FailingActivities(SuccessfulActivities):
        """Prepare fails terminally so the failure finalizer runs."""

        @activity.defn(name="dataset_prepare")
        async def prepare(self, request: DatasetWorkflowInput) -> int:
            """Refuse the run."""
            raise ApplicationError("refused", type="refused", non_retryable=True)

    activities = FailingActivities()
    async with await WorkflowEnvironment.start_time_skipping() as env:
        task_queue = f"dataset-test-{uuid4()}"
        async with Worker(
            env.client,
            task_queue=task_queue,
            workflows=[DatasetPublishWorkflow, RecordingImagesWorkflow],
            activities=activities.all(),
        ):
            handle = await env.client.start_workflow(
                DatasetPublishWorkflow.run,
                _workflow_input(),
                id=f"dataset-publish-{uuid4()}",
                task_queue=task_queue,
                execution_timeout=timedelta(minutes=5),
            )
            with pytest.raises(WorkflowFailureError):
                await handle.result()
            history = await handle.fetch_history()
    caps = [
        event.activity_task_scheduled_event_attributes.retry_policy.maximum_attempts
        for event in history.events
        if event.HasField("activity_task_scheduled_event_attributes")
        and event.activity_task_scheduled_event_attributes.activity_type.name
        == "dataset_mark_failed"
    ]
    assert caps == [5]


@pytest.mark.parametrize("stage", ["curate", "classify"])
async def test_count_mismatch_failures_keep_the_short_finalizer_ceiling(
    stage: str,
) -> None:
    """The curation and taxonomy count checks fail the run through the same cap."""

    class MismatchedActivities(SuccessfulActivities):
        """One stage reports totals that disagree with the inventory."""

        @activity.defn(name="dataset_curate")
        async def curate(self, request: DatasetWorkflowInput) -> CurationResult:
            """Report a failed task when this stage is the mismatched one."""
            return CurationResult(
                manifest_digest="sha256:" + "a" * 64,
                task_total=4,
                failure_total=1 if stage == "curate" else 0,
            )

        @activity.defn(name="dataset_classify")
        async def classify(self, request: DatasetWorkflowInput) -> ClassificationResult:
            """Classify fewer tasks than were curated."""
            return ClassificationResult(
                report_digest="sha256:" + "c" * 64, task_total=3, unresolved_total=0
            )

    activities = MismatchedActivities()
    async with await WorkflowEnvironment.start_time_skipping() as env:
        task_queue = f"dataset-test-{uuid4()}"
        async with Worker(
            env.client,
            task_queue=task_queue,
            workflows=[DatasetPublishWorkflow, RecordingImagesWorkflow],
            activities=activities.all(),
        ):
            handle = await env.client.start_workflow(
                DatasetPublishWorkflow.run,
                _workflow_input(),
                id=f"dataset-publish-{uuid4()}",
                task_queue=task_queue,
                execution_timeout=timedelta(minutes=5),
            )
            with pytest.raises(WorkflowFailureError):
                await handle.result()
            history = await handle.fetch_history()
    caps = [
        event.activity_task_scheduled_event_attributes.retry_policy.maximum_attempts
        for event in history.events
        if event.HasField("activity_task_scheduled_event_attributes")
        and event.activity_task_scheduled_event_attributes.activity_type.name
        == "dataset_mark_failed"
    ]
    assert caps == [5]

from __future__ import annotations

import asyncio
from datetime import timedelta
from uuid import uuid4

import pytest
from temporalio import activity
from temporalio.client import WorkflowFailureError
from temporalio.exceptions import ActivityError, ApplicationError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from ge_orchestrator.image_workflow import (
    DatasetImagesInput,
    DatasetImagesResult,
    DatasetImagesWorkflow,
    ImageInventory,
    ImagePublished,
    ImagePublishRequest,
)


class FakeImageActivities:
    def __init__(self, *, fail_with: str | None = None) -> None:
        self.published: list[ImagePublishRequest] = []
        self.fail_with = fail_with

    @activity.defn(name="dataset_images_inventory")
    async def inventory(self, request: DatasetImagesInput) -> ImageInventory:
        return ImageInventory(
            dataset_dir="ds-dir",
            references=["ds-env:1", "ds-grader:1"],
            mapped=["ds-env:1"],
            mapped_to={"ds-env:1": "r/ds-env@sha256:" + "e" * 64},
        )

    @activity.defn(name="dataset_image_publish")
    async def publish(self, request: ImagePublishRequest) -> ImagePublished:
        self.published.append(request)
        if self.fail_with:
            raise ApplicationError(
                "build.sh exited 1", type=self.fail_with, non_retryable=True
            )
        return ImagePublished(request.reference, "build", f"r/{request.reference}")

    def all(self) -> list[object]:
        return [self.inventory, self.publish]


async def _run(
    activities: FakeImageActivities, request: DatasetImagesInput
) -> DatasetImagesResult:
    async with await WorkflowEnvironment.start_time_skipping() as env:
        queue = f"images-test-{uuid4()}"
        async with Worker(
            env.client,
            task_queue=queue,
            workflows=[DatasetImagesWorkflow],
            activities=activities.all(),
        ):
            return await env.client.execute_workflow(
                DatasetImagesWorkflow.run,
                request,
                id=f"dataset-images-{uuid4()}",
                task_queue=queue,
                execution_timeout=timedelta(minutes=5),
            )


async def test_only_unmapped_images_are_published() -> None:
    activities = FakeImageActivities()
    result = await _run(activities, DatasetImagesInput(dataset="ds"))
    assert [r.reference for r in activities.published] == ["ds-grader:1"]
    assert activities.published[0].dataset_dir == "ds-dir"
    assert [(p.reference, p.action, p.mapped) for p in result.published] == [
        ("ds-env:1", "mapped", "r/ds-env@sha256:" + "e" * 64),
        ("ds-grader:1", "build", "r/ds-grader:1"),
    ]


async def test_force_republishes_mapped_images_too() -> None:
    activities = FakeImageActivities()
    await _run(activities, DatasetImagesInput(dataset="ds", force=True))
    assert [r.reference for r in activities.published] == ["ds-env:1", "ds-grader:1"]
    assert all(r.force for r in activities.published)


async def test_a_named_build_failure_fails_the_workflow_once() -> None:
    activities = FakeImageActivities(fail_with="image_build_failed")
    with pytest.raises(WorkflowFailureError) as exc:
        await _run(activities, DatasetImagesInput(dataset="ds"))
    cause = exc.value.cause
    assert isinstance(cause, ActivityError)
    assert isinstance(cause.cause, ApplicationError)
    assert cause.cause.type == "image_build_failed"
    assert len(activities.published) == 1


async def test_waiting_for_the_build_slot_keeps_heartbeating(monkeypatch) -> None:
    from ge_orchestrator import image_activities as ia

    beats: list[str] = []
    monkeypatch.setattr(ia.activity, "heartbeat", beats.append)
    acts = ia.ImageActivities.__new__(ia.ImageActivities)
    acts._build_lock = asyncio.Lock()
    await acts._build_lock.acquire()
    waiter = asyncio.ensure_future(acts._acquire_build_slot("ds-env:1", poll=0.01))
    await asyncio.sleep(0.05)
    acts._build_lock.release()
    await waiter
    assert acts._build_lock.locked() and beats and "ds-env:1" in beats[0]

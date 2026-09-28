"""Publish every local-only image a dataset names, one activity per image."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy

_INVENTORY_TIMEOUT = timedelta(hours=2)
#: A cold `build.sh` can take an hour; the heartbeat proves it is still going.
_PUBLISH_TIMEOUT = timedelta(hours=4)
_HEARTBEAT_TIMEOUT = timedelta(minutes=10)
#: A submit waits for the probe; past this the caller fails open anyway.
IMAGE_LIVENESS_TIMEOUT = timedelta(seconds=30)
_RETRY_POLICY = RetryPolicy(
    initial_interval=timedelta(seconds=5),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(minutes=2),
    maximum_attempts=3,
)


@dataclass(frozen=True)
class DatasetImagesInput:
    dataset: str
    force: bool = False


@dataclass(frozen=True)
class ImageInventory:
    dataset_dir: str
    references: list[str] = field(default_factory=list)
    mapped: list[str] = field(default_factory=list)
    mapped_to: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class ImagePublishRequest:
    dataset: str
    dataset_dir: str
    reference: str
    force: bool = False


@dataclass(frozen=True)
class ImagePublished:
    reference: str
    action: str
    mapped: str


@dataclass(frozen=True)
class DatasetImagesResult:
    dataset: str
    published: list[ImagePublished] = field(default_factory=list)


@dataclass(frozen=True)
class ImageLivenessInput:
    references: list[str] = field(default_factory=list)


@workflow.defn
class ImageLivenessWorkflow:
    """The submit-time registry probe, run where docker and registry auth live."""

    @workflow.run
    async def run(self, request: ImageLivenessInput) -> list[str]:
        return await workflow.execute_activity(
            "image_liveness",
            request,
            start_to_close_timeout=IMAGE_LIVENESS_TIMEOUT,
            retry_policy=RetryPolicy(maximum_attempts=1),
            result_type=list[str],
        )


@workflow.defn
class DatasetImagesWorkflow:
    @workflow.run
    async def run(self, request: DatasetImagesInput) -> DatasetImagesResult:
        inventory: ImageInventory = await workflow.execute_activity(
            "dataset_images_inventory",
            request,
            start_to_close_timeout=_INVENTORY_TIMEOUT,
            heartbeat_timeout=_HEARTBEAT_TIMEOUT,
            retry_policy=_RETRY_POLICY,
            result_type=ImageInventory,
        )
        published: list[ImagePublished] = []
        for reference in inventory.references:
            if reference in inventory.mapped and not request.force:
                published.append(
                    ImagePublished(
                        reference, "mapped", inventory.mapped_to.get(reference, "")
                    )
                )
                continue
            # Sequential on purpose: one build host, one docker build at a time.
            outcome: ImagePublished = await workflow.execute_activity(
                "dataset_image_publish",
                ImagePublishRequest(
                    dataset=request.dataset,
                    dataset_dir=inventory.dataset_dir,
                    reference=reference,
                    force=request.force,
                ),
                start_to_close_timeout=_PUBLISH_TIMEOUT,
                heartbeat_timeout=_HEARTBEAT_TIMEOUT,
                retry_policy=_RETRY_POLICY,
                result_type=ImagePublished,
            )
            published.append(outcome)
        return DatasetImagesResult(dataset=request.dataset, published=published)


__all__ = [
    "IMAGE_LIVENESS_TIMEOUT",
    "DatasetImagesInput",
    "DatasetImagesResult",
    "DatasetImagesWorkflow",
    "ImageInventory",
    "ImageLivenessInput",
    "ImageLivenessWorkflow",
    "ImagePublishRequest",
    "ImagePublished",
]

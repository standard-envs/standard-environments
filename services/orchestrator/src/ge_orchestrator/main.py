"""Temporal worker entrypoint for beast-native dataset publication."""

from __future__ import annotations

import asyncio
import logging
import signal

from temporalio.worker import Worker

from ge_api.temporal_client import WORKFLOW_RUNNER, connect_temporal
from ge_core.config import get_settings
from ge_core.process_logging import configure_process_logging

from .dataset_activities import DatasetActivities
from .dataset_attempts import track_attempt_threads
from .dataset_workflow import CatalogSyncWorkflow, DatasetPublishWorkflow
from .image_activities import ImageActivities
from .image_workflow import DatasetImagesWorkflow, ImageLivenessWorkflow
from .runner_image_workflow import RunnerPublicationWorkflow

logger = logging.getLogger("ge_orchestrator")


async def run() -> None:
    """Serve catalog execution and receipt storage without access to signing keys."""
    configured = get_settings()
    if (
        configured.runner_publication.signing_key_file is not None
        or configured.runner_publication.admission_signing_key_file is not None
    ):
        raise ValueError(
            "catalog worker must not be configured with a runner signing key"
        )
    settings = configured.temporal
    configure_process_logging()
    # Before any thread exists, so every dataset attempt's threads hold its run lock.
    track_attempt_threads(asyncio.get_running_loop())
    client = await connect_temporal(settings)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    activities = DatasetActivities()
    images = ImageActivities()
    worker = Worker(
        client,
        task_queue=settings.dataset_task_queue,
        workflows=[
            DatasetPublishWorkflow,
            DatasetImagesWorkflow,
            CatalogSyncWorkflow,
            ImageLivenessWorkflow,
            RunnerPublicationWorkflow,
        ],
        activities=[*activities.all(), *images.all()],
        workflow_runner=WORKFLOW_RUNNER,
    )
    logger.info(
        "dataset worker starting namespace=%s queue=%s",
        settings.namespace,
        settings.dataset_task_queue,
    )
    async with worker:
        await stop.wait()


def main() -> None:
    """Start the catalog worker role."""
    asyncio.run(run())


if __name__ == "__main__":  # pragma: no cover
    main()

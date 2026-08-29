"""Temporal worker entrypoint for beast-native dataset publication."""

from __future__ import annotations

import asyncio
import logging
import signal

from temporalio.client import Client
from temporalio.worker import Worker

from ge_core.config import get_settings

from .dataset_activities import DatasetActivities
from .dataset_workflow import DatasetPublishWorkflow
from .image_activities import ImageActivities
from .image_workflow import DatasetImagesWorkflow

logger = logging.getLogger("ge_orchestrator")


async def run() -> None:
    settings = get_settings().temporal
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-5s [%(name)s] %(message)s",
    )
    client = await Client.connect(settings.endpoint, namespace=settings.namespace)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    activities = DatasetActivities()
    images = ImageActivities()
    worker = Worker(
        client,
        task_queue=settings.dataset_task_queue,
        workflows=[DatasetPublishWorkflow, DatasetImagesWorkflow],
        activities=[*activities.all(), *images.all()],
    )
    logger.info(
        "dataset worker starting namespace=%s queue=%s",
        settings.namespace,
        settings.dataset_task_queue,
    )
    async with worker:
        await stop.wait()


def main() -> None:
    asyncio.run(run())


if __name__ == "__main__":  # pragma: no cover
    main()

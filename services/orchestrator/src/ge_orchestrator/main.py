"""Temporal worker entrypoint for beast-native dataset publication."""

from __future__ import annotations

import asyncio
import logging
import signal
from datetime import timedelta

from temporalio.worker import Worker

from ge_api.db.background import stop_beside
from ge_api.db.session import dispose_engine, get_sessionmaker
from ge_api.services.analyze_rebuild import ask_owed_beside, set_rebuild_starter
from ge_api.services.round_registry_ask import (
    ask_marked_beside,
    set_round_registry_starter,
)
from ge_api.services.score_drain import ask_waiting_beside, set_score_drain_starter
from ge_api.services.temporal_control import TemporalDatasetWorkflowClient
from ge_api.temporal_client import WORKFLOW_RUNNER, connect_temporal
from ge_core.config import get_settings
from ge_core.process_logging import configure_process_logging

from .dataset_activities import DatasetActivities
from .dataset_workflow import (
    CatalogSyncWorkflow,
    DatasetCliRunFollowupWorkflow,
    DatasetPublishWorkflow,
    DatasetRetryWorkflow,
    McpCatalogSyncWorkflow,
)
from .image_activities import ImageActivities
from .image_workflow import DatasetImagesWorkflow, ImageLivenessWorkflow
from .runner_image_workflow import RunnerPublicationWorkflow

SHUTDOWN_GRACE = timedelta(seconds=30)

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
            DatasetCliRunFollowupWorkflow,
            DatasetRetryWorkflow,
            DatasetImagesWorkflow,
            CatalogSyncWorkflow,
            McpCatalogSyncWorkflow,
            ImageLivenessWorkflow,
            RunnerPublicationWorkflow,
        ],
        activities=[*activities.all(), *images.all()],
        workflow_runner=WORKFLOW_RUNNER,
        # A stage cut off at shutdown is reported as a retryable WorkerShutdown failure,
        # never a run cancel; the unit's TimeoutStopSec stays above this grace.
        graceful_shutdown_timeout=SHUTDOWN_GRACE,
    )
    # A publish marks boards and queues a score row per family it adds; like the API
    # and job worker, its commit asks for those workflows instead of doing their work.
    starters = TemporalDatasetWorkflowClient(configured.job_temporal, client=client)
    set_rebuild_starter(starters.start_analyze_rebuild)
    set_score_drain_starter(starters.start_score_drain)
    set_round_registry_starter(starters.start_round_registry)
    # Start each owner whose rebuild start a dead process lost.
    ask_owed_beside(get_sessionmaker())
    # Start the drain if a dead process lost its start and a change still waits.
    ask_waiting_beside(get_sessionmaker())
    # Register rounds if a dead process lost its ask and a mark still waits.
    ask_marked_beside(get_sessionmaker())
    logger.info(
        "dataset worker starting namespace=%s queue=%s",
        settings.namespace,
        settings.dataset_task_queue,
    )
    try:
        async with worker:
            await stop.wait()
    finally:
        set_rebuild_starter(None)
        set_score_drain_starter(None)
        set_round_registry_starter(None)
        # The start pass and every background start end before the engine does.
        await stop_beside()
        await dispose_engine()


def main() -> None:
    """Start the catalog worker role."""
    asyncio.run(run())


if __name__ == "__main__":  # pragma: no cover
    main()

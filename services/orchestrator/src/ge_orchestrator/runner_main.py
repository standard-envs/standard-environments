"""Trusted runner signing worker; deploy apart from catalog build execution."""

from __future__ import annotations

import asyncio
import logging
import signal

from temporalio.worker import Worker

from ge_api.services.temporal_control import connect_temporal
from ge_api.settings import get_api_settings
from ge_core.config import get_settings
from ge_core.runner_publications import RunnerPublicationConfigurationError, signing_key

from .runner_build_executor import remote_target
from .runner_image_activities import RunnerImageActivities
from .runner_image_workflow import RunnerImageWorkflow

logger = logging.getLogger("ge_runner_image_worker")


async def run() -> None:
    """Preflight signing authority before serving only trusted runner builds."""
    configured = get_settings()
    signing_key()
    host = configured.runner_publication.docker_host
    catalog_host = get_api_settings().image_build_host
    if host and not catalog_host:
        raise RunnerPublicationConfigurationError(
            "GE_API_IMAGE_BUILD_HOST is required when runner Docker host is configured"
        )
    if (
        host
        and catalog_host
        and host.rstrip("/") == f"ssh://{catalog_host}".rstrip("/")
    ):
        raise RunnerPublicationConfigurationError(
            "runner signing worker cannot share the catalog Docker host"
        )
    remote_target(host)
    settings = configured.temporal
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-5s [%(name)s] %(message)s",
    )
    client = await connect_temporal(settings)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    activities = RunnerImageActivities()
    worker = Worker(
        client,
        task_queue=settings.runner_image_task_queue,
        workflows=[RunnerImageWorkflow],
        activities=[activities.prepare],
    )
    logger.info(
        "runner signing worker starting namespace=%s queue=%s",
        settings.namespace,
        settings.runner_image_task_queue,
    )
    async with worker:
        await stop.wait()


def main() -> None:
    """Start the trusted runner build role on its dedicated deployment host."""
    asyncio.run(run())


if __name__ == "__main__":  # pragma: no cover
    main()

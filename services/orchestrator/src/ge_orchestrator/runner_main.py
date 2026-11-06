"""Trusted runner signing worker; deploy apart from catalog build execution."""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import socket
from pathlib import Path

from temporalio.worker import Worker

from ge_api.temporal_client import WORKFLOW_RUNNER, connect_temporal
from ge_core.config import get_settings
from ge_core.process_logging import configure_process_logging
from ge_core.runner_build_admission import admission_public_key
from ge_core.runner_publications import signing_key

from .runner_build_events import build_events
from .runner_build_executor import cloud_build_settings
from .runner_image_activities import RunnerImageActivities
from .runner_image_workflow import RunnerImageWorkflow

logger = logging.getLogger("ge_runner_image_worker")


def notify_ready() -> None:
    """Tell systemd the Temporal worker has started; skip this in local development."""
    address = os.environ.get("NOTIFY_SOCKET")
    if not address:
        return
    if address.startswith("@"):
        address = "\0" + address[1:]
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as notification:
        notification.connect(address)
        notification.sendall(b"READY=1")


async def run() -> None:
    """Preflight signing authority before serving only trusted runner builds."""
    configured = get_settings()
    signing_key()
    admission_public_key()
    build_config = cloud_build_settings()
    settings = configured.temporal
    configure_process_logging()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    logger.info(
        "runner signing worker starting namespace=%s queue=%s",
        settings.namespace,
        settings.runner_image_task_queue,
    )
    state_directory = Path(
        os.environ.get("STATE_DIRECTORY", "/var/lib/ge-runner-builder")
    )
    async with build_events.consume(
        build_config, state_directory, configured.deployment
    ):
        client = await connect_temporal(settings)
        activities = RunnerImageActivities()
        worker = Worker(
            client,
            task_queue=settings.runner_image_task_queue,
            workflows=[RunnerImageWorkflow],
            activities=[activities.prepare],
            workflow_runner=WORKFLOW_RUNNER,
        )
        async with worker:
            notify_ready()
            await stop.wait()


def main() -> None:
    """Start the trusted runner build role on its dedicated deployment host."""
    asyncio.run(run())


if __name__ == "__main__":  # pragma: no cover
    main()

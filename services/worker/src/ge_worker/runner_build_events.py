"""The existing estate reconcile wakes active runner builds as one batch."""

from __future__ import annotations

import asyncio

from ge_core.adapters.factory import gcp_worker_credentials
from ge_core.config import Settings
from ge_core.runner_build_events import RECONCILE_TYPE


async def publish_build_reconcile(topic: str | None, settings: Settings) -> None:
    """Publish one deployment-scoped hint with the worker's existing credentials."""
    if not topic:
        return
    from google.cloud.pubsub_v1 import PublisherClient

    client = PublisherClient(credentials=await gcp_worker_credentials(settings))
    try:
        message = client.publish(
            topic,
            b"{}",
            type=RECONCILE_TYPE,
            deployment=settings.deployment,
            project=topic.split("/")[1],
        )
        await asyncio.to_thread(message.result, timeout=20)
    finally:
        client.stop()
        client.transport.close()

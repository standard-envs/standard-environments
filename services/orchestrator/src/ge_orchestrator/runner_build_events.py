"""Cloud Build notices wake the existing signer's generation-fenced intents."""

from __future__ import annotations

import asyncio
import fcntl
import json
import logging
import os
import re
import socket
from collections import OrderedDict, defaultdict
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from ge_core.config import RunnerCloudBuildSettings
from ge_core.runner_build_events import RECONCILE_TYPE
from ge_core.runner_publications import RunnerPublicationConfigurationError

from .runner_cloud_build import GoogleCloudBuild, controller_credentials

logger = logging.getLogger(__name__)
_TAG = re.compile(r"ge-runner-([0-9a-f]{32})-([1-9][0-9]*)")
# Eviction can only repeat a provider snapshot; durable intents fence creates.
MAX_SEEN_NOTICES = 4096


def subscription_path(config: RunnerCloudBuildSettings) -> str:
    """Give each existing signer host its own durable subscription."""
    if not config.events_subscription_prefix:
        raise RunnerPublicationConfigurationError(
            "runner publication configuration: provision the Cloud Build event "
            "subscription before starting the signer"
        )
    return (
        f"projects/{config.project}/subscriptions/"
        f"{config.events_subscription_prefix}-{socket.gethostname()}"
    )


def build_notice(
    message: Any, config: RunnerCloudBuildSettings
) -> dict[str, str] | None:
    """Keep only the invocation tag, provider ID and status of this region's builds."""
    try:
        build = json.loads(message.data)
        build_id, status = build["id"], build["status"]
        # Canonical names use the project number; projectId below binds the alias.
        resource = build.get("name", "")
        if not isinstance(resource, str) or len(resource.split("/")) != 6:
            return None
        project = resource.split("/")[1]
        if project != config.project and not project.isdecimal():
            return None
        name = f"projects/{project}/locations/{config.location}/builds/{build_id}"
        if (
            build.get("projectId") != config.project
            or build.get("name") != name
            or message.attributes.get("buildId") != build_id
            or message.attributes.get("status") != status
            or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", build_id)
            or not re.fullmatch(r"[A-Z_]{1,32}", status)
        ):
            return None
        tags = [tag for tag in build.get("tags", []) if _TAG.fullmatch(tag)]
        if len(tags) == 1:
            return {"tag": tags[0], "build_id": build_id, "status": status}
    except (ValueError, KeyError, TypeError):
        return None
    return None


class BuildEvents:
    """Fan out this host's durable provider notices without rereading idle builds."""

    def __init__(self) -> None:
        """Keep waiter ownership local; GCS intents survive process loss."""
        self.available = False
        self._waiters: dict[str, set[asyncio.Event]] = defaultdict(set)
        self._seen: OrderedDict[tuple[str, str, str], None] = OrderedDict()
        self._deployment = ""

    def connection_changed(self, available: bool) -> None:
        """Resnapshot active intents after a reconnect; retain them during an outage."""
        self.available = available
        for waiters in tuple(self._waiters.values()):
            for event in tuple(waiters):
                event.set()

    async def wait_until(self, tag: str, ready: Callable[[], Awaitable[bool]]) -> None:
        """Register before the first snapshot and read again only after a notice."""
        event = asyncio.Event()
        self._waiters[tag].add(event)
        try:
            while True:
                event.clear()
                if self.available and await ready():
                    return
                await event.wait()
        finally:
            self._waiters[tag].discard(event)
            if not self._waiters[tag]:
                del self._waiters[tag]

    async def handle(self, message: Any, storage: GoogleCloudBuild) -> None:
        """Persist a minimal notice before waking its owner and acknowledging it."""
        if message.attributes.get("type") == RECONCILE_TYPE:
            if (
                message.attributes.get("deployment") == self._deployment
                and message.attributes.get("project") == storage.config.project
            ):
                # Intents survive ACK; new owners snapshot after registering.
                self.connection_changed(self.available)
            message.ack()
            return
        notice = build_notice(message, storage.config)
        if notice is None:
            message.ack()
            return
        try:
            await storage.save_notice(notice)
        except BaseException:
            message.nack()
            raise
        key = (notice["tag"], notice["build_id"], notice["status"])
        if key not in self._seen:
            self._seen[key] = None
            if len(self._seen) > MAX_SEEN_NOTICES:
                self._seen.popitem(last=False)
            for event in tuple(self._waiters.get(notice["tag"], ())):
                event.set()
        message.ack()

    @asynccontextmanager
    async def consume(
        self, config: RunnerCloudBuildSettings, state_directory: Path, deployment: str
    ) -> AsyncIterator[None]:
        """Preflight this host's subscription before accepting Temporal activities."""
        from google.cloud.pubsub_v1 import SubscriberClient

        path = subscription_path(config)
        self._deployment = deployment
        state_directory.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(
            state_directory / "build-events.lock",
            os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
            0o600,
        )
        client: Any = None
        storage: GoogleCloudBuild | None = None
        stream: Any = None
        monitor: asyncio.Task[None] | None = None
        pending: set[asyncio.Task[None]] = set()
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            credentials = await asyncio.to_thread(controller_credentials, config)
            client = SubscriberClient(credentials=credentials)
            storage = await asyncio.to_thread(GoogleCloudBuild, config)
            subscription = await asyncio.to_thread(
                client.get_subscription,
                request={"subscription": path},
                timeout=20,
                retry=None,
            )
            if subscription.topic != f"projects/{config.project}/topics/cloud-builds":
                raise RunnerPublicationConfigurationError(
                    "runner publication configuration: "
                    "subscription must read cloud-builds"
                )
            permissions = await asyncio.to_thread(
                client.test_iam_permissions,
                request={
                    "resource": path,
                    "permissions": ["pubsub.subscriptions.consume"],
                },
                timeout=20,
                retry=None,
            )
            if "pubsub.subscriptions.consume" not in permissions.permissions:
                raise RunnerPublicationConfigurationError(
                    "runner publication configuration: "
                    "subscription consume permission missing"
                )
            loop = asyncio.get_running_loop()

            def receive(message: Any) -> None:
                """Hand the library's callback thread to this process's event loop."""

                def schedule() -> None:
                    """Retain tasks until their durable write and ACK finish."""
                    assert storage is not None
                    task = asyncio.create_task(self.handle(message, storage))
                    pending.add(task)
                    task.add_done_callback(delivered)

                loop.call_soon_threadsafe(schedule)

            def delivered(task: asyncio.Task[None]) -> None:
                """Report delivery failure after the message has been returned."""
                pending.discard(task)
                if not task.cancelled() and task.exception():
                    logger.warning("Cloud Build notice persistence failed")

            stream = client.subscribe(path, receive, await_callbacks_on_shutdown=True)
            if stream.done():
                stream.result()
            self.connection_changed(True)

            async def supervise() -> None:
                """Retry failed streams; Pub/Sub retains notices across disconnects."""
                nonlocal stream
                while True:
                    try:
                        # Pub/Sub 2.42.0 StreamingPullFuture inherits
                        # concurrent.futures.Future, so wrap_future supports it.
                        await asyncio.wrap_future(stream)
                    except Exception:  # noqa: BLE001 -- reconnect only after transport failure
                        logger.warning(
                            "Cloud Build event stream unavailable; reconnecting"
                        )
                    self.connection_changed(False)
                    await asyncio.sleep(5)
                    try:
                        stream = client.subscribe(
                            path, receive, await_callbacks_on_shutdown=True
                        )
                    except Exception:  # noqa: BLE001 -- a failed subscription is retryable
                        continue
                    self.connection_changed(True)

            monitor = asyncio.create_task(supervise())
            yield
        finally:
            try:
                self.connection_changed(False)
                if monitor:
                    monitor.cancel()
                    await asyncio.gather(monitor, return_exceptions=True)
                if stream:
                    stream.cancel()
                    await asyncio.gather(
                        asyncio.wrap_future(stream), return_exceptions=True
                    )
                await asyncio.gather(*pending, return_exceptions=True)
                if client:
                    client.close()
                if storage:
                    await storage.close()
            finally:
                os.close(descriptor)


build_events = BuildEvents()

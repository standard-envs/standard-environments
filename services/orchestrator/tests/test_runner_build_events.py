"""Durable notices preserve ownership across races, redelivery and subscriber loss."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from google.api_core.exceptions import NotFound, PreconditionFailed
from google.cloud.pubsub_v1.subscriber.futures import StreamingPullFuture

from ge_core.config import RunnerCloudBuildSettings
from ge_core.runner_publications import RunnerPublicationConfigurationError
from ge_orchestrator import runner_build_events as module
from ge_orchestrator.runner_cloud_build import GoogleCloudBuild

TAG = "ge-runner-" + "a" * 32 + "-1"


def streaming_future():
    """Use the pinned library's real future and its manager-close callback contract."""
    manager = MagicMock()
    stream = StreamingPullFuture(manager)

    def finish(error=None):
        """Complete through the callback the real StreamingPull manager registers."""
        manager.add_close_callback.call_args.args[0](manager, error)

    manager.close.side_effect = finish
    return stream, finish


@pytest.fixture
def config():
    """Use the existing controller's regional provider and source-bucket shape."""
    return RunnerCloudBuildSettings(
        project="runner-project",
        location="us-east1",
        source_bucket="runner-source",
        toolchain_image="registry.test/toolchain@sha256:" + "1" * 64,
        service_account="build@runner-project.iam.gserviceaccount.com",
    )


def notice(config, *, status="WORKING", tag=TAG):  # noqa: ANN001
    """Make the regional Build resource and attributes Cloud Build publishes."""
    build = {
        "id": "provider-1",
        "status": status,
        "projectId": config.project,
        "name": (
            f"projects/453345977606/locations/{config.location}/builds/provider-1"
        ),
        "tags": [tag],
        "steps": [{"args": ["never persist this payload"]}],
    }
    return SimpleNamespace(
        data=json.dumps(build).encode(),
        attributes={"buildId": build["id"], "status": status},
        ack=MagicMock(),
        nack=MagicMock(),
    )


def test_canonical_numeric_project_name_is_a_valid_provider_notice(config):
    """The provider's resource name uses its project number beside projectId."""
    message = notice(config)
    build = json.loads(message.data)
    build["name"] = "projects/453345977606/locations/us-east1/builds/provider-1"
    message.data = json.dumps(build).encode()
    assert module.build_notice(message, config) == {
        "tag": TAG,
        "build_id": "provider-1",
        "status": "WORKING",
    }


async def test_notice_is_durable_before_ack_and_duplicate_wakes_once(config):
    """A crash after persistence is recovered by the next owner's initial snapshot."""
    events = module.BuildEvents()
    events.connection_changed(True)
    message = notice(config)

    async def persist(value):
        """Assert the stored envelope contains neither steps nor selected source."""
        message.ack.assert_not_called()
        assert value == {"tag": TAG, "build_id": "provider-1", "status": "WORKING"}

    storage = SimpleNamespace(config=config, save_notice=AsyncMock(side_effect=persist))
    await events.handle(message, storage)
    message.ack.assert_called_once()
    storage.save_notice.side_effect = None
    reads, completed = 0, False
    observed = asyncio.Event()

    async def snapshot():
        """Read provider state only when the owner has a reason to look."""
        nonlocal reads
        reads += 1
        observed.set()
        return completed

    task = asyncio.create_task(events.wait_until(TAG, snapshot))
    await observed.wait()
    await events.handle(notice(config), storage)
    for _ in range(10):
        await asyncio.sleep(0)
    assert reads == 1
    for status in ("SUCCESS", "QUEUED"):
        await events.handle(notice(config, status=status), storage)
        for _ in range(10):
            await asyncio.sleep(0)
        assert not task.done()
    completed = True
    await events.handle(notice(config, status="FAILURE"), storage)
    await asyncio.wait_for(task, 1)
    assert reads == 4


async def test_notice_during_snapshot_cannot_be_lost(config):
    """A notice arriving between registration and snapshot completion is reread."""
    events = module.BuildEvents()
    events.connection_changed(True)
    storage = SimpleNamespace(config=config, save_notice=AsyncMock())
    reads = 0

    async def snapshot():
        """Deliver the provider transition during the first authoritative read."""
        nonlocal reads
        reads += 1
        if reads == 1:
            await events.handle(notice(config), storage)
            return False
        return True

    await asyncio.wait_for(events.wait_until(TAG, snapshot), 1)
    assert reads == 2 and not events._waiters


async def test_unowned_notices_have_bounded_duplicate_retention(config, monkeypatch):
    """A long-lived signer retains recent duplicate keys within a fixed memory bound."""
    monkeypatch.setattr(module, "MAX_SEEN_NOTICES", 3, raising=False)
    events = module.BuildEvents()
    storage = SimpleNamespace(config=config, save_notice=AsyncMock())
    for status in ("QUEUED", "WORKING", "SUCCESS", "FAILURE", "CANCELLED"):
        await events.handle(notice(config, status=status), storage)
    assert len(events._seen) <= 3
    assert storage.save_notice.await_count == 5


async def test_failed_notice_write_is_nacked_and_redelivered(config):
    """A failed sidecar write leaves Pub/Sub responsible for redelivery."""
    events = module.BuildEvents()
    storage = SimpleNamespace(
        config=config, save_notice=AsyncMock(side_effect=OSError())
    )
    message = notice(config)
    with pytest.raises(OSError):
        await events.handle(message, storage)
    message.nack.assert_called_once()
    message.ack.assert_not_called()
    storage.save_notice.side_effect = None
    await events.handle(message, storage)
    message.ack.assert_called_once()


@pytest.mark.parametrize(
    "field,value",
    [
        ("projectId", "foreign-project"),
        ("name", "projects/foreign/builds/provider-1"),
        ("tags", ["other-build"]),
        ("tags", [TAG, TAG]),
        ("id", "../intent"),
    ],
)
async def test_foreign_or_malformed_notices_cannot_create_sidecars(
    config, field, value
):
    """Only a matching regional invocation can produce a durable wake hint."""
    message = notice(config)
    data = json.loads(message.data)
    data[field] = value
    message.data = json.dumps(data).encode()
    storage = SimpleNamespace(config=config, save_notice=AsyncMock())
    await module.BuildEvents().handle(message, storage)
    storage.save_notice.assert_not_awaited()
    message.ack.assert_called_once()


@pytest.mark.parametrize(
    "field,value", [("deployment", "staging"), ("project", "foreign-project")]
)
async def test_shared_repair_wakes_only_active_owners_of_its_deployment(
    config, field, value
):
    """The existing estate hint repairs lost events without scanning old intents."""
    events = module.BuildEvents()
    events._deployment = "prod"
    events.connection_changed(True)
    storage = SimpleNamespace(config=config, save_notice=AsyncMock())
    ready = False
    reads = 0
    observed = asyncio.Event()

    async def snapshot():
        """Read only this currently adopted intent."""
        nonlocal reads
        reads += 1
        observed.set()
        return ready

    task = asyncio.create_task(events.wait_until(TAG, snapshot))
    await observed.wait()
    hint = SimpleNamespace(
        attributes={
            "type": "ge.runner-build.reconcile",
            "project": config.project,
            "deployment": "prod",
        },
        ack=MagicMock(),
    )
    hint.attributes[field] = value
    await events.handle(hint, storage)
    await asyncio.sleep(0)
    assert reads == 1
    ready = True
    hint.attributes.update(deployment="prod", project=config.project)
    await events.handle(hint, storage)
    await asyncio.wait_for(task, 1)
    assert reads == 2 and not events._waiters
    storage.save_notice.assert_not_awaited()


async def test_status_sidecar_is_immutable_and_contains_only_identity(config):
    """A redelivery reuses the first generation without overwriting provider data."""
    client = GoogleCloudBuild.__new__(GoogleCloudBuild)
    client.bucket = MagicMock()
    client.bucket.blob.return_value.upload_from_string.side_effect = PreconditionFailed(
        "exists"
    )
    value = {"tag": TAG, "build_id": "provider-1", "status": "SUCCESS"}
    await client.save_notice(value)
    assert client.bucket.blob.call_args.args == (
        f"runner-builds/{'a' * 32}/events/1/provider-1/SUCCESS.json",
    )
    args = client.bucket.blob.return_value.upload_from_string.call_args
    assert json.loads(args.args[0]) == value and args.kwargs["if_generation_match"] == 0


@pytest.mark.parametrize("failure", ["missing", "wrong_topic", "consume"])
async def test_subscription_preflight_refuses_before_serving(
    config, tmp_path, monkeypatch, failure
):
    """Missing or unusable events fail startup before any paid build."""
    config.events_subscription_prefix = "runner-events"
    client = MagicMock()
    client.get_subscription.return_value.topic = (
        f"projects/{config.project}/topics/cloud-builds"
    )
    client.test_iam_permissions.return_value.permissions = [
        "pubsub.subscriptions.consume"
    ]
    if failure == "missing":
        client.get_subscription.side_effect = NotFound("missing")
    elif failure == "wrong_topic":
        client.get_subscription.return_value.topic = "projects/foreign/topics/other"
    else:
        client.test_iam_permissions.return_value.permissions = []
    storage = SimpleNamespace(close=AsyncMock())
    monkeypatch.setattr("google.cloud.pubsub_v1.SubscriberClient", lambda **_: client)
    monkeypatch.setattr(module, "controller_credentials", lambda _: None)
    monkeypatch.setattr(module, "GoogleCloudBuild", lambda _: storage)
    with pytest.raises((NotFound, RunnerPublicationConfigurationError)):
        async with module.BuildEvents().consume(config, tmp_path, "prod"):
            pytest.fail("started with unusable provider events")
    client.subscribe.assert_not_called()
    client.close.assert_called_once()
    storage.close.assert_awaited_once()


async def test_per_host_subscription_and_single_process_lock(
    config, tmp_path, monkeypatch
):
    """Two signer processes on one host cannot compete for the same subscription."""
    config.events_subscription_prefix = "runner-events"
    monkeypatch.setattr(module.socket, "gethostname", lambda: "existing-host")
    client = MagicMock()
    client.get_subscription.return_value.topic = (
        f"projects/{config.project}/topics/cloud-builds"
    )
    client.test_iam_permissions.return_value.permissions = [
        "pubsub.subscriptions.consume"
    ]
    stream, _finish = streaming_future()
    client.subscribe.return_value = stream
    storage = SimpleNamespace(close=AsyncMock())
    monkeypatch.setattr("google.cloud.pubsub_v1.SubscriberClient", lambda **_: client)
    monkeypatch.setattr(module, "controller_credentials", lambda _: None)
    monkeypatch.setattr(module, "GoogleCloudBuild", lambda _: storage)
    events = module.BuildEvents()
    async with events.consume(config, tmp_path, "prod"):
        assert events.available
        assert (
            client.subscribe.call_args.args[0]
            == f"projects/{config.project}/subscriptions/runner-events-existing-host"
        )
        with pytest.raises(BlockingIOError):
            async with module.BuildEvents().consume(config, tmp_path, "prod"):
                pytest.fail("a competing subscriber started")
    assert not events.available and not events._waiters


@pytest.mark.parametrize("outcome", ["closed", "failed"])
async def test_real_stream_future_reconnects_and_resnapshots_active_owner(
    config, tmp_path, monkeypatch, outcome
):
    """Real StreamingPull completion and failure resubscribe before waking owners."""
    config.events_subscription_prefix = "runner-events"
    first, finish = streaming_future()
    second, _finish_second = streaming_future()
    client = MagicMock()
    client.get_subscription.return_value.topic = (
        f"projects/{config.project}/topics/cloud-builds"
    )
    client.test_iam_permissions.return_value.permissions = [
        "pubsub.subscriptions.consume"
    ]
    client.subscribe.side_effect = [first, second]
    storage = SimpleNamespace(close=AsyncMock())
    monkeypatch.setattr("google.cloud.pubsub_v1.SubscriberClient", lambda **_: client)
    monkeypatch.setattr(module, "controller_credentials", lambda _: None)
    monkeypatch.setattr(module, "GoogleCloudBuild", lambda _: storage)
    disconnected, resume, observed = asyncio.Event(), asyncio.Event(), asyncio.Event()
    sleep = asyncio.sleep

    async def backoff(seconds):
        """Control only failed-stream backoff; owner waits remain event driven."""
        if seconds == 5:
            disconnected.set()
            await resume.wait()
        else:
            await sleep(seconds)

    monkeypatch.setattr(module.asyncio, "sleep", backoff)
    events = module.BuildEvents()
    reads, ready = 0, False

    async def snapshot():
        """Observe authoritative reads before disconnect and after resubscription."""
        nonlocal reads
        reads += 1
        observed.set()
        return ready

    async with events.consume(config, tmp_path, "prod"):
        owner = asyncio.create_task(events.wait_until(TAG, snapshot))
        try:
            await asyncio.wait_for(observed.wait(), 1)
            await asyncio.to_thread(
                finish, RuntimeError("stream lost") if outcome == "failed" else None
            )
            await asyncio.wait_for(disconnected.wait(), 1)
            assert not events.available and reads == 1
            ready = True
            resume.set()
            await asyncio.wait_for(owner, 1)
            assert events.available and reads == 2
            assert client.subscribe.call_count == 2
        finally:
            owner.cancel()
            await asyncio.gather(owner, return_exceptions=True)
    assert second.done() and second.cancelled()
    client.close.assert_called_once()
    storage.close.assert_awaited_once()


def test_missing_subscription_prefix_keeps_settings_compatible_and_refuses_startup(
    config,
):
    """Legacy settings parse; signer startup requires event infrastructure."""
    assert config.events_subscription_prefix is None
    with pytest.raises(RunnerPublicationConfigurationError, match="provision"):
        module.subscription_path(config)

"""Durable notices preserve ownership across races, redelivery and subscriber loss."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from google.api_core.exceptions import NotFound
from google.cloud.pubsub_v1.subscriber.futures import StreamingPullFuture

from ge_core.config import RunnerCloudBuildSettings
from ge_core.runner_publications import RunnerPublicationConfigurationError
from ge_orchestrator import runner_build_events as module
from ge_orchestrator import runner_build_identity

TAG = "ge-runner-" + "a" * 32 + "-1"


@pytest.mark.parametrize("sequence", [1, 2, 17])
def test_runner_attempt_tags_round_trip(sequence):
    """Provider hints and build submission share the canonical identity."""
    invocation = "a" * 32
    tag = runner_build_identity.build_tag(invocation, sequence)
    assert tag == f"ge-runner-{invocation}-{sequence}"
    assert runner_build_identity.parse_build_tag(tag) == (invocation, sequence)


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


def subscriber_client(config):
    """Model separate provider/recovery subscriptions with valid consume authority."""
    client = MagicMock()

    def get_subscription(*, request, **_):
        """Return the actual topic for each independently provisioned subscription."""
        topic = (
            "ge-runner-build-recovery"
            if request["subscription"].endswith("-recovery")
            else f"{config.events_subscription_prefix}-{module.socket.gethostname()}"
        )
        return SimpleNamespace(topic=f"projects/{config.project}/topics/{topic}")

    client.get_subscription.side_effect = get_subscription
    client.test_iam_permissions.return_value.permissions = [
        "pubsub.subscriptions.consume"
    ]
    return client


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


async def test_registered_provider_flood_has_one_bounded_batch(config, monkeypatch):
    """Arbitrary IDs and statuses cannot cause unbounded writes or snapshots."""
    events = module.BuildEvents()
    events.register(TAG)
    events.connection_changed(True)
    observed = asyncio.Queue()

    async def snapshot():
        """Count real owner reads while leaving the build active."""
        observed.put_nowait(True)
        return False

    task = asyncio.create_task(events.wait_until(TAG, snapshot))
    await asyncio.wait_for(observed.get(), 1)
    loop = asyncio.get_running_loop()
    call_later = loop.call_later
    schedule = MagicMock()

    def controlled(delay, callback, *args, **kwargs):
        """Capture only the provider batch timer, retaining real test timeouts."""
        if callback == events._wake_provider:
            return schedule(delay, callback)
        return call_later(delay, callback, *args, **kwargs)

    monkeypatch.setattr(loop, "call_later", controlled)
    to_thread = AsyncMock()
    monkeypatch.setattr(module.asyncio, "to_thread", to_thread)
    try:
        for index in range(100):
            message = notice(config, status="WORKING")
            body = json.loads(message.data)
            body["id"] = f"provider-{index}"
            body["name"] = (
                f"projects/453345977606/locations/{config.location}/builds/provider-{index}"
            )
            message.data = json.dumps(body).encode()
            message.attributes["buildId"] = body["id"]
            await events.handle(message, config)
            message.ack.assert_called_once()
            if index == 0:
                await asyncio.wait_for(observed.get(), 1)
            else:
                (waiter,) = events._waiters[TAG]
                assert not waiter.is_set()
        assert observed.empty() and events._provider_pending == {TAG}
        assert schedule.call_count == 1
        assert 299 < schedule.call_args.args[0] <= 300
        schedule.call_args.args[1]()
        await asyncio.wait_for(observed.get(), 1)
        assert observed.empty() and events._provider_timer is None
        schedule.return_value.cancel.assert_called_once()
        to_thread.assert_not_awaited()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        events.unregister(TAG)


async def test_notice_during_snapshot_cannot_be_lost(config):
    """A notice arriving between registration and snapshot completion is reread."""
    events = module.BuildEvents()
    events.register(TAG)
    events.connection_changed(True)
    reads = 0

    async def snapshot():
        """Deliver the provider transition during the first authoritative read."""
        nonlocal reads
        reads += 1
        if reads == 1:
            await events.handle(notice(config), config)
            return False
        return True

    await asyncio.wait_for(events.wait_until(TAG, snapshot), 1)
    events.unregister(TAG)
    assert reads == 2 and not events._waiters


async def test_expired_provider_timer_is_cancelled_before_immediate_wake(config):
    """A hint at the deadline cannot leave a second scheduled batch behind."""
    events = module.BuildEvents()
    events.register(TAG)
    waiter = asyncio.Event()
    events._waiters[TAG].add(waiter)
    await events.handle(notice(config), config)
    waiter.clear()
    await events.handle(notice(config), config)
    timer = events._provider_timer
    assert timer is not None and not timer.cancelled()
    assert events._last_provider is not None
    events._last_provider -= module.PROVIDER_INTERVAL_SECONDS + 1
    await events.handle(notice(config), config)
    assert waiter.is_set() and timer.cancelled() and events._provider_timer is None
    events.unregister(TAG)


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
async def test_foreign_or_malformed_notices_cannot_wake_an_owner(config, field, value):
    """Invalid payloads cannot wake a registered owner."""
    message = notice(config)
    data = json.loads(message.data)
    data[field] = value
    message.data = json.dumps(data).encode()
    events = module.BuildEvents()
    events.register(TAG)
    waiter = asyncio.Event()
    events._waiters[TAG].add(waiter)
    await events.handle(message, config)
    assert not waiter.is_set() and events._provider_timer is None
    message.ack.assert_called_once()


@pytest.mark.parametrize("field", ["buildId", "status"])
@pytest.mark.parametrize("missing", [False, True])
async def test_provider_attributes_must_match_the_valid_body(config, field, missing):
    """Missing or mismatched envelope attributes never create a durable hint."""
    message = notice(config)
    body = message.data
    if missing:
        del message.attributes[field]
    else:
        message.attributes[field] = "OTHER"
    events = module.BuildEvents()
    events.register(TAG)
    waiter = asyncio.Event()
    events._waiters[TAG].add(waiter)
    await events.handle(message, config)
    assert message.data == body
    assert not waiter.is_set() and events._provider_timer is None
    message.ack.assert_called_once()
    message.nack.assert_not_called()


async def test_unknown_provider_status_cannot_wake_an_owner(config):
    """A matching envelope with a forged status is not a Cloud Build event."""
    events = module.BuildEvents()
    events.register(TAG)
    waiter = asyncio.Event()
    events._waiters[TAG].add(waiter)
    message = notice(config, status="FORGED")
    await events.handle(message, config)
    assert not waiter.is_set() and events._provider_timer is None
    message.ack.assert_called_once()


async def test_deeply_nested_provider_payload_is_acknowledged(config):
    """A deeply nested message is dropped without blocking subscriber capacity."""
    events = module.BuildEvents()
    events.register(TAG)
    message = notice(config)
    message.data = b'{"nested":' + b"[" * 20000 + b"0" + b"]" * 20000 + b"}"
    await events.handle(message, config)
    message.ack.assert_called_once()
    message.nack.assert_not_called()
    assert not events._waiters and events._provider_timer is None


async def test_idle_provider_message_is_acknowledged_without_decoding(
    config, monkeypatch
):
    """An idle signer does not parse publisher-controlled messages."""
    events = module.BuildEvents()
    decode = MagicMock(side_effect=AssertionError("decoded while idle"))
    monkeypatch.setattr(module, "build_notice", decode)
    message = notice(config)
    await events.handle(message, config)
    message.ack.assert_called_once()
    message.nack.assert_not_called()
    decode.assert_not_called()


@pytest.mark.parametrize(
    "field,value",
    [("deployment", "staging"), ("project", "foreign-project"), ("type", "unknown")],
)
async def test_shared_repair_wakes_only_active_owners_of_its_deployment(
    config, field, value
):
    """The existing estate hint repairs lost events without scanning old intents."""
    events = module.BuildEvents()
    events._deployment = "prod"
    events.connection_changed(True)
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
    (waiter,) = events._waiters[TAG]
    assert not waiter.is_set()
    hint = SimpleNamespace(
        attributes={
            "type": "ge.runner-build.reconcile",
            "project": config.project,
            "deployment": "prod",
        },
        ack=MagicMock(),
    )
    hint.attributes[field] = value
    events.handle_recovery(hint, config)
    assert not waiter.is_set()
    assert reads == 1
    ready = True
    hint.attributes.update(
        deployment="prod", project=config.project, type="ge.runner-build.reconcile"
    )
    events.handle_recovery(hint, config)
    await asyncio.wait_for(task, 1)
    assert reads == 2 and not events._waiters


async def test_recovery_rechecks_active_owner_while_provider_is_disconnected(config):
    """A validated recovery wake can repair state while provider delivery is down."""
    events = module.BuildEvents()
    events._deployment = "prod"
    events.connection_changed(True)
    observed = asyncio.Queue()
    ready = False

    async def snapshot():
        """Expose each authoritative read of the active intent."""
        observed.put_nowait(True)
        return ready

    task = asyncio.create_task(events.wait_until(TAG, snapshot))
    try:
        await asyncio.wait_for(observed.get(), 1)
        (waiter,) = events._waiters[TAG]
        parked = asyncio.Event()
        wait = waiter.wait

        async def wait_disconnected():
            """Expose the active owner's disconnected event wait."""
            if not events.available:
                parked.set()
            return await wait()

        waiter.wait = wait_disconnected
        events.connection_changed(False)
        await asyncio.wait_for(parked.wait(), 1)
        assert not waiter.is_set() and observed.empty()
        ready = True
        hint = SimpleNamespace(
            attributes={
                "type": "ge.runner-build.reconcile",
                "project": config.project,
                "deployment": "prod",
            },
            ack=MagicMock(),
        )
        events.handle_recovery(hint, config)
        await asyncio.wait_for(task, 1)
        await asyncio.wait_for(observed.get(), 1)
        assert not events.available
        hint.ack.assert_called_once()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_recovery_timer_is_cancelled_when_last_owner_leaves(config):
    """An idle callback cannot consume a later active owner's recovery window."""
    events = module.BuildEvents()
    events._deployment = "prod"
    events.connection_changed(True)
    observed = asyncio.Queue()

    async def snapshot():
        """Expose each active owner's authoritative read."""
        observed.put_nowait(True)
        return False

    hint = SimpleNamespace(
        attributes={
            "type": "ge.runner-build.reconcile",
            "project": config.project,
            "deployment": "prod",
        },
        ack=MagicMock(),
    )
    first = asyncio.create_task(events.wait_until(TAG, snapshot))
    second = None
    timer = None
    try:
        await asyncio.wait_for(observed.get(), 1)
        events.handle_recovery(hint, config)
        await asyncio.wait_for(observed.get(), 1)
        events.handle_recovery(hint, config)
        timer = events._recovery_timer
        assert timer is not None and not timer.cancelled()
        first.cancel()
        await asyncio.gather(first, return_exceptions=True)
        assert timer.cancelled() and events._recovery_timer is None

        assert events._last_recovery is not None
        events._last_recovery -= module.RECOVERY_INTERVAL_SECONDS + 1
        last, epoch = events._last_recovery, events._recovery_epoch
        events._wake_recovery()
        assert (events._last_recovery, events._recovery_epoch) == (last, epoch)
        second = asyncio.create_task(events.wait_until(TAG, snapshot))
        await asyncio.wait_for(observed.get(), 1)
        events.handle_recovery(hint, config)
        await asyncio.wait_for(observed.get(), 1)
        assert events._recovery_timer is None
    finally:
        if timer is not None:
            timer.cancel()
        first.cancel()
        if second is not None:
            second.cancel()
        await asyncio.gather(
            *(t for t in (first, second) if t is not None), return_exceptions=True
        )


async def test_recovery_timer_survives_when_another_owner_remains(config):
    """Removing one waiter preserves the pending wake for the other owner."""
    events = module.BuildEvents()
    events._deployment = "prod"
    events.connection_changed(True)
    observed = asyncio.Queue()

    async def snapshot():
        """Expose each provider read without completing the owner."""
        observed.put_nowait(True)
        return False

    hint = SimpleNamespace(
        attributes={
            "type": "ge.runner-build.reconcile",
            "project": config.project,
            "deployment": "prod",
        },
        ack=MagicMock(),
    )
    first = asyncio.create_task(events.wait_until(TAG, snapshot))
    second = asyncio.create_task(events.wait_until("other-owner", snapshot))
    timer = None
    try:
        await asyncio.wait_for(observed.get(), 1)
        await asyncio.wait_for(observed.get(), 1)
        events._last_recovery = module.time.monotonic()
        events.handle_recovery(hint, config)
        timer = events._recovery_timer
        assert timer is not None and not timer.cancelled()
        first.cancel()
        await asyncio.gather(first, return_exceptions=True)
        assert not timer.cancelled() and events._recovery_timer is timer
        events._wake_recovery()
        await asyncio.wait_for(observed.get(), 1)
        assert timer.cancelled() and events._recovery_timer is None
    finally:
        if timer is not None:
            timer.cancel()
        first.cancel()
        second.cancel()
        await asyncio.gather(first, second, return_exceptions=True)


@pytest.mark.parametrize("failure", ["missing", "wrong_topic", "other_host", "consume"])
@pytest.mark.parametrize("recovery", [False, True])
async def test_subscription_preflight_refuses_before_serving(
    config, tmp_path, monkeypatch, failure, recovery
):
    """Missing or unusable events fail startup before any paid build."""
    config.events_subscription_prefix = "runner-events"
    client = subscriber_client(config)
    get_subscription = client.get_subscription.side_effect

    def preflight_subscription(*, request, **kwargs):
        """Fail only the chosen ingress so both trust boundaries are exercised."""
        if request["subscription"].endswith("-recovery") == recovery:
            if failure == "missing":
                raise NotFound("missing")
            if failure == "wrong_topic":
                return SimpleNamespace(topic="projects/foreign/topics/other")
            if failure == "other_host":
                return SimpleNamespace(
                    topic=f"projects/{config.project}/topics/runner-events-other-host"
                )
        return get_subscription(request=request, **kwargs)

    def preflight_permissions(*, request, **_):
        """Remove consume authority from only the chosen subscription."""
        denied = (
            failure == "consume"
            and request["resource"].endswith("-recovery") == recovery
        )
        return SimpleNamespace(
            permissions=[] if denied else ["pubsub.subscriptions.consume"]
        )

    client.get_subscription.side_effect = preflight_subscription
    client.test_iam_permissions.side_effect = preflight_permissions
    monkeypatch.setattr("google.cloud.pubsub_v1.SubscriberClient", lambda **_: client)
    monkeypatch.setattr(module, "controller_credentials", lambda _: None)
    with pytest.raises((NotFound, RunnerPublicationConfigurationError)):
        async with module.BuildEvents().consume(config, tmp_path, "prod"):
            pytest.fail("started with unusable provider events")
    client.subscribe.assert_not_called()
    client.close.assert_called_once()


async def test_per_host_subscription_and_single_process_lock(
    config, tmp_path, monkeypatch
):
    """Two signer processes on one host cannot compete for the same subscription."""
    config.events_subscription_prefix = "runner-events"
    monkeypatch.setattr(module.socket, "gethostname", lambda: "existing-host")
    client = subscriber_client(config)
    stream, _finish = streaming_future()
    client.subscribe.return_value = stream
    monkeypatch.setattr("google.cloud.pubsub_v1.SubscriberClient", lambda **_: client)
    monkeypatch.setattr(module, "controller_credentials", lambda _: None)
    events = module.BuildEvents()
    async with events.consume(config, tmp_path, "prod"):
        assert events.available
        assert (
            client.subscribe.call_args_list[0].args[0]
            == f"projects/{config.project}/subscriptions/runner-events-existing-host"
        )
        recovery = client.subscribe.call_args_list[1]
        assert recovery.args[0].endswith("runner-events-existing-host-recovery")
        assert recovery.kwargs["flow_control"].max_messages == 1
        provider_flow = client.subscribe.call_args_list[0].kwargs["flow_control"]
        assert provider_flow.max_messages == 1
        assert provider_flow.max_bytes == recovery.kwargs["flow_control"].max_bytes
        forged = notice(config)
        forged.attributes.update(
            type="ge.runner-build.reconcile", deployment="prod", project=config.project
        )
        acknowledged = asyncio.Event()
        forged.ack.side_effect = acknowledged.set
        recovery.args[1](forged)
        await asyncio.wait_for(acknowledged.wait(), 1)
        forged.ack.assert_called_once()
        events._waiters[TAG].add(asyncio.Event())
        acknowledged.clear()
        recovery.args[1](forged)
        await asyncio.wait_for(acknowledged.wait(), 1)
        acknowledged.clear()
        recovery.args[1](forged)
        await asyncio.wait_for(acknowledged.wait(), 1)
        pending_recovery = events._recovery_timer
        assert pending_recovery is not None
        events._waiters.clear()
        with pytest.raises(BlockingIOError):
            async with module.BuildEvents().consume(config, tmp_path, "prod"):
                pytest.fail("a competing subscriber started")
    assert not events.available and not events._waiters
    assert pending_recovery.cancelled() and events._recovery_timer is None


@pytest.mark.parametrize("outcome", ["closed", "failed"])
@pytest.mark.parametrize("recovery", [False, True])
async def test_real_stream_future_reconnects_and_resnapshots_active_owner(
    config, tmp_path, monkeypatch, outcome, recovery
):
    """Real StreamingPull completion and failure resubscribe before waking owners."""
    config.events_subscription_prefix = "runner-events"
    first, finish = streaming_future()
    second, _finish_second = streaming_future()
    client = subscriber_client(config)
    recovery_stream, _finish_recovery = streaming_future()
    streams = iter(
        [recovery_stream, first, second]
        if recovery
        else [first, recovery_stream, second]
    )
    resubscribed = asyncio.Event()

    def subscribe(*args, **kwargs):
        """Signal after the supervisor has installed the replacement stream."""
        stream = next(streams)
        if stream is second:
            asyncio.get_running_loop().call_soon(resubscribed.set)
        return stream

    client.subscribe.side_effect = subscribe
    monkeypatch.setattr("google.cloud.pubsub_v1.SubscriberClient", lambda **_: client)
    monkeypatch.setattr(module, "controller_credentials", lambda _: None)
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
            assert events.available is recovery and reads == 1
            ready = True
            resume.set()
            await asyncio.wait_for(resubscribed.wait(), 1)
            if recovery:
                assert reads == 1 and not owner.done()
                hint = SimpleNamespace(
                    attributes={
                        "type": "ge.runner-build.reconcile",
                        "project": config.project,
                        "deployment": "prod",
                    },
                    ack=MagicMock(),
                )
                events.handle_recovery(hint, config)
            await asyncio.wait_for(owner, 1)
            assert events.available and reads == 2
            assert client.subscribe.call_count == 3
        finally:
            owner.cancel()
            await asyncio.gather(owner, return_exceptions=True)
    assert second.done() and second.cancelled()
    client.close.assert_called_once()


def test_missing_subscription_prefix_keeps_settings_compatible_and_refuses_startup(
    config,
):
    """Legacy settings parse; signer startup requires event infrastructure."""
    assert config.events_subscription_prefix is None
    with pytest.raises(RunnerPublicationConfigurationError, match="provision"):
        module.subscription_path(config)


async def test_recovery_ingress_cannot_persist_provider_shaped_payloads(config):
    """The lower-trust subscription cannot create signer-authority sidecars."""
    events = module.BuildEvents()
    events._deployment = "prod"
    forged = notice(config)
    forged.attributes.update(
        type="ge.runner-build.reconcile", deployment="prod", project=config.project
    )
    events.handle_recovery(forged, config)
    forged.ack.assert_called_once()
    assert not events._provider_pending and not events._waiters
    assert events._recovery_timer is None


async def test_recovery_unique_tuples_coalesce_without_retention(config, monkeypatch):
    """Arbitrary publisher keys cannot bypass one bounded active-owner wake window."""
    events = module.BuildEvents()
    events._deployment = "prod"
    events.connection_changed(True)
    clock = [1000.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])
    schedule = MagicMock()
    monkeypatch.setattr(asyncio.get_running_loop(), "call_later", schedule)
    waiter = asyncio.Event()
    events._waiters[TAG].add(waiter)
    for index in range(100):
        hint = notice(config, status=f"STATUS_{index}", tag=f"ge-runner-{index:032x}-1")
        hint.attributes.update(
            type="ge.runner-build.reconcile", deployment="prod", project=config.project
        )
        events.handle_recovery(hint, config)
        assert waiter.is_set() is (index == 0)
        waiter.clear()
        hint.ack.assert_called_once()
    assert not events._provider_pending and list(events._waiters) == [TAG]
    schedule.assert_called_once_with(300, events._wake_recovery)
    clock[0] += 300
    schedule.call_args.args[1]()
    assert waiter.is_set() and events._recovery_timer is None
    schedule.return_value.cancel.assert_called_once()
    assert schedule.call_count == 1


async def test_unregistered_provider_notice_has_no_work(config):
    """An unowned hint is acknowledged without storage, reads or timers."""
    events = module.BuildEvents()
    message = notice(config)
    await events.handle(message, config)
    message.ack.assert_called_once()
    assert not events._provider_pending and events._provider_timer is None

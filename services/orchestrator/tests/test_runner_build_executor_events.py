"""Runner build events preserve authoritative adoption and cancellation fences."""

import asyncio
import copy
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from test_runner_build_executor import (
    ManagedService,
    no_command,
)
from test_runner_build_executor import (
    archive_stub as archive_stub,
)
from test_runner_build_executor import (
    config as config,
)
from test_runner_build_executor import (
    context as context,
)
from test_runner_build_executor import (
    evaluator_admission as evaluator_admission,
)
from test_runner_build_executor import (
    image_request as image_request,
)

from ge_cli_core.harbor.pin import HarborPin
from ge_core.runner_publications import RunnerPublicationConfigurationError
from ge_orchestrator import runner_build_executor as module
from ge_orchestrator.runner_build_events import build_notice


async def test_idle_event_wait_keeps_heartbeating_accepted_checkpoint(
    context, monkeypatch
):
    """A parked build renews its Temporal heartbeat without provider reads."""
    checkpoint = {"phase": "accepted", "build_id": "provider-1"}
    started, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()
    intervals, permits = asyncio.Queue(), asyncio.Queue()
    real_wait = asyncio.wait

    async def operation():
        """Hold the event wait until the test releases its owner."""
        started.set()
        await release.wait()
        finished.set()

    async def controlled_wait(tasks, *, timeout):
        """Advance each heartbeat interval only when the test permits it."""
        intervals.put_nowait(timeout)
        await permits.get()
        return await real_wait(tasks, timeout=0)

    monkeypatch.setattr(module, "HEARTBEAT_SECONDS", 5)
    monkeypatch.setattr(module.asyncio, "wait", controlled_wait)
    waiting = asyncio.create_task(module._wait_for_event(operation(), checkpoint, 30))
    assert await asyncio.wait_for(intervals.get(), 1) == 5
    await asyncio.wait_for(started.wait(), 1)
    assert context[1] == [checkpoint]
    permits.put_nowait(None)
    assert await asyncio.wait_for(intervals.get(), 1) == 5
    assert context[1] == [checkpoint, checkpoint] and not waiting.done()
    release.set()
    await asyncio.wait_for(finished.wait(), 1)
    permits.put_nowait(None)
    await asyncio.wait_for(waiting, 1)


async def test_running_build_reads_only_after_a_notice_or_reconnect(
    context, archive_stub, image_request, tmp_path, monkeypatch
):
    """An unchanged running build waits through idle time and subscriber loss."""
    service = ManagedService(status="WORKING")
    parked = asyncio.Event()
    reads = 0
    original = service.get
    wait_until = module.build_events.wait_until

    async def get(build_id):
        """Count authoritative snapshots independently of the provider's state."""
        nonlocal reads
        reads += 1
        return await original(build_id)

    async def observe_wait(tag, ready):
        """Expose completion of the running-build snapshot before its event wait."""

        async def snapshot():
            """Signal a nonterminal snapshot without changing its result."""
            result = await ready()
            if not result:
                parked.set()
            return result

        await wait_until(tag, snapshot)

    monkeypatch.setattr(module.build_events, "wait_until", observe_wait)
    service.get = get
    task = asyncio.create_task(
        module.remote_build(image_request, tmp_path, {}, no_command, client=service)
    )
    await asyncio.wait_for(parked.wait(), 1)
    ((waiter,),) = module.build_events._waiters.values()
    assert not waiter.is_set()
    assert reads == 1
    reparked = asyncio.Event()
    wait = waiter.wait

    async def wait_after_disconnect():
        """Expose the consumer's transition back to its disconnected wait."""
        if not module.build_events.available:
            reparked.set()
        return await wait()

    monkeypatch.setattr(waiter, "wait", wait_after_disconnect)
    module.build_events.connection_changed(False)
    service.status = "SUCCESS"
    await asyncio.wait_for(reparked.wait(), 1)
    assert not waiter.is_set()
    assert reads == 1 and not task.done() and not service.cancelled
    module.build_events.connection_changed(True)
    assert (
        await asyncio.wait_for(task, 1)
        == image_request.repository + "@sha256:" + "d" * 64
    )
    assert reads == 2 and len(service.builds) == 1


@pytest.mark.parametrize("status", ["SUCCESS", "FAILURE"])
async def test_terminal_notice_wakes_authoritative_build_read(
    context, config, archive_stub, image_request, tmp_path, monkeypatch, status
):
    """Terminal hints wake the accepted owner to read the provider's actual state."""
    service = ManagedService(status="WORKING")
    reads, parked = [], asyncio.Event()
    get, wait_until = service.get, module.build_events.wait_until

    async def observed_get(build_id):
        """Record authoritative reads of the accepted build ID."""
        reads.append(build_id)
        return await get(build_id)

    async def observed_wait(tag, ready):
        """Signal when the first nonterminal snapshot is complete."""

        async def snapshot():
            """Expose parking without replacing the real snapshot."""
            result = await ready()
            if not result:
                parked.set()
            return result

        await wait_until(tag, snapshot)

    service.get = observed_get
    monkeypatch.setattr(module.build_events, "wait_until", observed_wait)
    task = asyncio.create_task(
        module.remote_build(image_request, tmp_path, {}, no_command, client=service)
    )
    try:
        await asyncio.wait_for(parked.wait(), 1)
        build_id = service.intent.data["build_id"]
        body = {
            "id": build_id,
            "status": status,
            "projectId": config.project,
            "name": f"projects/123456789/locations/{config.location}/builds/{build_id}",
            "tags": [service.intent.data["tag"]],
        }
        message = SimpleNamespace(
            data=json.dumps(body).encode(),
            attributes={"buildId": build_id, "status": status},
            ack=MagicMock(),
        )
        assert build_notice(message, config) == {
            "tag": body["tags"][0],
            "build_id": build_id,
            "status": status,
        }
        service.status = status
        if status == "FAILURE":
            service.probe_exit = 1
        await module.build_events.handle(message, config)
        message.ack.assert_called_once()
        if status == "SUCCESS":
            assert await asyncio.wait_for(task, 1) == (
                image_request.repository + "@sha256:" + "d" * 64
            )
        else:
            with pytest.raises(RuntimeError, match="managed runner image build failed"):
                await asyncio.wait_for(task, 1)
        assert reads == [build_id, build_id] and len(service.builds) == 1
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


async def test_retry_after_listener_loss_adopts_one_paid_build_through_all_attempts(
    context, archive_stub, image_request, tmp_path
):
    """Even the last activity retry keeps the accepted GCS build ID."""
    service = ManagedService()
    original = service.get
    observed = []

    async def interrupted(build_id):
        """Simulate an attempt lost to a subscriber process failure."""
        observed.append(build_id)
        if context[0].attempt < 3:
            raise ConnectionError("subscriber process lost")
        return await original(build_id)

    service.get = interrupted
    for attempt in (1, 2):
        context[0].attempt = attempt
        with pytest.raises(ConnectionError, match="subscriber process lost"):
            await module.remote_build(
                image_request, tmp_path, {}, no_command, client=service
            )
        assert service.intent.data["phase"] == "accepted"
        assert not service.cancelled and not service.deleted
    context[0].attempt = 3
    await module.remote_build(image_request, tmp_path, {}, no_command, client=service)
    assert observed == ["1", "1", "1"] and len(service.builds) == 1


async def test_cross_host_retry_keeps_the_original_build_topic(
    context, config, archive_stub, image_request, tmp_path, monkeypatch
):
    """A successor adopts the same build while its original topic remains isolated."""
    from ge_orchestrator import runner_build_events

    host = ["first-host"]
    monkeypatch.setattr(runner_build_events.socket, "gethostname", lambda: host[0])
    service = ManagedService()
    get = service.get
    service.get = AsyncMock(side_effect=ConnectionError("first host stopped"))
    with pytest.raises(ConnectionError, match="first host stopped"):
        await module.remote_build(
            image_request, tmp_path, {}, no_command, client=service
        )
    original_topic = service.intent.data["config"]["options"]["pubsubTopic"]
    assert original_topic == (
        f"projects/{config.project}/topics/{config.events_subscription_prefix}-first-host"
    )
    host[0] = "second-host"
    context[0].attempt = 2
    service.status = "WORKING"
    parked = asyncio.Event()
    wait_until = module.build_events.wait_until

    async def observe(tag, ready):
        """Expose the new owner's first nonterminal provider snapshot."""

        async def snapshot():
            """Signal when the original build remains active."""
            result = await ready()
            if not result:
                parked.set()
            return result

        await wait_until(tag, snapshot)

    monkeypatch.setattr(module.build_events, "wait_until", observe)
    service.get = get
    task = asyncio.create_task(
        module.remote_build(image_request, tmp_path, {}, no_command, client=service)
    )
    await asyncio.wait_for(parked.wait(), 1)
    ((waiter,),) = module.build_events._waiters.values()
    assert not waiter.is_set() and not task.done()
    service.status = "SUCCESS"
    module.build_events._deployment = "prod"
    hint = SimpleNamespace(
        attributes={
            "type": "ge.runner-build.reconcile",
            "project": "runner-project",
            "deployment": "prod",
        },
        ack=lambda: None,
    )
    module.build_events.handle_recovery(hint, module.cloud_build_settings())
    await asyncio.wait_for(task, 1)
    assert len(service.builds) == 1
    assert service.builds[0]["options"]["pubsubTopic"] == original_topic


async def test_pre_id_notice_is_covered_by_the_first_snapshot(
    context, config, archive_stub, image_request, tmp_path, monkeypatch
):
    """A notice before ID persistence is safe to ACK before the initial read."""
    service = ManagedService()
    create = service.create
    acknowledged = []

    async def early(configured):
        """Deliver the valid provider hint before create returns its accepted ID."""
        build = await create(configured)
        tag = build["tags"][0]
        assert tag in module.build_events._registered
        build.update(
            projectId=config.project,
            name=f"projects/123/locations/{config.location}/builds/1",
        )
        message = SimpleNamespace(
            data=json.dumps(build).encode(),
            attributes={"buildId": "1", "status": "QUEUED"},
            ack=lambda: acknowledged.append(True),
        )
        await module.build_events.handle(message, config)
        return build

    monkeypatch.setattr(service, "create", early)
    result = await module.remote_build(
        image_request, tmp_path, {}, no_command, client=service
    )
    assert acknowledged == [True] and len(service.builds) == 1
    assert result == image_request.repository + "@sha256:" + "d" * 64
    assert not module.build_events._registered


@pytest.mark.parametrize("routing", [None, "projects/foreign/topics/unowned"])
async def test_retry_rejects_an_unowned_or_legacy_topic(
    context, archive_stub, image_request, tmp_path, monkeypatch, routing
):
    """A durable intent cannot redirect or silently fall back to a shared topic."""
    service = ManagedService()
    service.get = AsyncMock(side_effect=ConnectionError("first host stopped"))
    with pytest.raises(ConnectionError, match="first host stopped"):
        await module.remote_build(
            image_request, tmp_path, {}, no_command, client=service
        )
    saved = service.intent.data
    if routing is None:
        saved["config"]["options"].pop("pubsubTopic")
    else:
        saved["config"]["options"]["pubsubTopic"] = routing
    context[0].attempt = 2
    with pytest.raises(
        RunnerPublicationConfigurationError, match="notification routing"
    ):
        await module.remote_build(
            image_request, tmp_path, {}, no_command, client=service
        )
    assert len(service.builds) == 1 and not service.cancelled


async def test_deadline_snapshot_preserves_a_completed_build_with_a_lost_notice(
    context, archive_stub, image_request, tmp_path, monkeypatch
):
    """A build that completes after an idle snapshot is recovered at the deadline."""
    _expire_after_first_snapshot(monkeypatch)
    service = ManagedService(status="WORKING")
    get = service.get
    reads = []

    async def finish_at_deadline(build_id):
        """Return WORKING first and SUCCESS only on the deadline snapshot."""
        if reads:
            service.status = "SUCCESS"
        result = await get(build_id)
        reads.append(result["status"])
        return result

    service.get = finish_at_deadline
    result = await module.remote_build(
        image_request, tmp_path, {}, no_command, client=service
    )
    assert result == image_request.repository + "@sha256:" + "d" * 64
    assert reads == ["WORKING", "SUCCESS"]
    assert not service.cancelled and len(service.builds) == 1


async def test_slow_deadline_snapshot_leaves_build_cleanup_time(
    context, archive_stub, image_request, tmp_path, monkeypatch
):
    """A stalled final provider read cannot consume the cancellation reserve."""
    _expire_after_first_snapshot(monkeypatch)
    monkeypatch.setattr(module, "HEARTBEAT_SECONDS", 5)
    assert module.CLEANUP_RESERVE_SECONDS >= (
        module.FINAL_SNAPSHOT_SECONDS + 3 * 12 * module.HEARTBEAT_SECONDS
    )
    monkeypatch.setattr(module, "FINAL_SNAPSHOT_SECONDS", 0.01)
    service = ManagedService(status="WORKING")
    get = service.get
    reads = 0
    cancelled_read = asyncio.Event()

    async def stalled(build_id):
        """Block only the final snapshot and expose its cancellation."""
        nonlocal reads
        reads += 1
        if reads == 1:
            return await get(build_id)
        try:
            await asyncio.Event().wait()
        finally:
            cancelled_read.set()

    service.get = stalled
    with pytest.raises(TimeoutError):
        await module.remote_build(
            image_request, tmp_path, {}, no_command, client=service
        )
    assert reads == 2 and cancelled_read.is_set()
    assert service.cancelled == ["1"]
    assert service.deleted == [(service.intent.data["source_name"], "1")]


def _expire_after_first_snapshot(monkeypatch):
    """Trigger the one-shot deadline only after a nonterminal snapshot completes."""
    first_snapshot = asyncio.Event()
    wait_until = module.build_events.wait_until

    async def observe_wait(tag, ready):
        """Expose the first unsuccessful authoritative snapshot."""

        async def snapshot():
            """Preserve the real read and signal only after it returns."""
            result = await ready()
            if not result:
                first_snapshot.set()
            return result

        await wait_until(tag, snapshot)

    async def deadline(operation, _checkpoint, _seconds):
        """Expire after that snapshot without relying on wall-clock scheduling."""
        task = asyncio.create_task(operation)
        try:
            await asyncio.wait_for(first_snapshot.wait(), 1)
            raise TimeoutError
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    monkeypatch.setattr(module.build_events, "wait_until", observe_wait)
    monkeypatch.setattr(module, "_wait_for_event", deadline)


async def test_recovery_adopts_a_build_first_visible_at_the_deadline(
    context, config, archive_stub, image_request, tmp_path, monkeypatch
):
    """A lost notice can still adopt the accepted build without another POST."""
    from unittest.mock import AsyncMock

    _expire_after_first_snapshot(monkeypatch)
    expected = module.build_config(
        image_request,
        config,
        HarborPin("git", None, "https://private.invalid/fork", "c" * 40),
        1200,
        checkout=tmp_path,
    )
    tag = "ge-runner-" + "a" * 32 + "-1"
    expected["tags"] = [tag, "ge-config-" + "b" * 32]
    expected["source"] = {
        "storageSource": {
            "bucket": config.source_bucket,
            "object": "runner-builds/source.tar.gz",
            "generation": "1",
        }
    }
    build = {**copy.deepcopy(expected), "id": "provider-1"}
    client = SimpleNamespace(
        find=AsyncMock(side_effect=[[], [build]]),
        create=AsyncMock(),
        cancel=AsyncMock(),
    )
    result = await module._recover(client, {"tag": tag, "config": expected})
    assert result["id"] == "provider-1"
    assert client.find.await_count == 2
    client.create.assert_not_awaited()
    client.cancel.assert_not_awaited()


async def test_uncertain_submission_waits_until_its_deadline_without_repeat_lookups(
    context,
):
    """An unchanged lookup is an idle wait, with only a final deadline recheck."""
    reads = 0

    async def absent(_):
        """Keep provider state absent independently of how often it is read."""
        nonlocal reads
        reads += 1
        return []

    with pytest.raises(RuntimeError, match="refusing duplicate POST"):
        await module._recover(
            SimpleNamespace(find=absent),
            {"tag": "unaccepted", "config": {}},
            seconds=0.02,
        )
    assert reads == 2


async def test_notice_adopts_an_initially_absent_uncertain_submission(
    context, config, archive_stub, image_request, tmp_path, monkeypatch
):
    """A matching notice adopts the accepted build before the uncertainty deadline."""
    service = ManagedService(lost_ack=True)
    with pytest.raises(RuntimeError, match="lost submission"):
        await module.remote_build(
            image_request, tmp_path, {}, no_command, client=service
        )
    context[0].attempt = 2
    parked, lookups = asyncio.Event(), []
    find, wait_until = service.find, module.build_events.wait_until

    async def initially_absent(tag):
        """Expose the accepted build only after the first recovery snapshot."""
        lookups.append(tag)
        return [] if len(lookups) == 1 else await find(tag)

    async def observed_wait(tag, ready):
        """Expose the real recovery wait after its empty authoritative snapshot."""

        async def snapshot():
            """Signal parking while preserving the provider lookup result."""
            result = await ready()
            if not result:
                parked.set()
            return result

        await wait_until(tag, snapshot)

    monkeypatch.setattr(service, "find", initially_absent)
    monkeypatch.setattr(module.build_events, "wait_until", observed_wait)
    monkeypatch.setattr(module, "RECONCILE_SECONDS", 30)
    task = asyncio.create_task(
        module.remote_build(image_request, tmp_path, {}, no_command, client=service)
    )
    try:
        await asyncio.wait_for(parked.wait(), 1)
        tag = service.intent.data["tag"]
        assert lookups == [tag] and not task.done()
        message = SimpleNamespace(
            data=json.dumps(
                {
                    "id": "1",
                    "status": "SUCCESS",
                    "projectId": config.project,
                    "name": f"projects/123/locations/{config.location}/builds/1",
                    "tags": [tag],
                }
            ).encode(),
            attributes={"buildId": "1", "status": "SUCCESS"},
            ack=MagicMock(),
        )
        await module.build_events.handle(message, config)
        assert await asyncio.wait_for(task, 1) == (
            image_request.repository + "@sha256:" + "d" * 64
        )
        assert lookups == [tag, tag]
        assert len(service.builds) == 1 and not service.cancelled
        message.ack.assert_called_once()
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

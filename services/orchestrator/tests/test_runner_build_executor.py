"""Managed workers cannot inherit source-planted execution or registry state."""

import asyncio
import copy
import gzip
import hashlib
import io
import json
import os
import subprocess
import tarfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from temporalio.exceptions import ApplicationError

from ge_core.config import RunnerCloudBuildSettings
from ge_core.harbor.pin import HarborPin
from ge_core.runner_images import RunnerImageRequest
from ge_core.runner_publications import RunnerPublicationConfigurationError
from ge_orchestrator import runner_build_executor as module
from ge_orchestrator.runner_build_events import BuildEvents, build_notice
from ge_orchestrator.runner_cloud_build import BuildIntent, GoogleCloudBuild


@pytest.fixture(autouse=True)
def evaluator_admission(monkeypatch):
    """Cloud execution fixtures carry real independent evaluator signatures."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from ge_core.runner_build_admission import authorize_request

    key = Ed25519PrivateKey.generate()
    request_type = RunnerImageRequest

    def admitted_request(*args, **kwargs):
        """Sign the current fixture facts without weakening any cloud assertion."""
        return authorize_request(
            request_type(*args, **kwargs),
            key,
            expires_at=int(datetime.now(UTC).timestamp()) + 3600,
        )

    monkeypatch.setitem(globals(), "RunnerImageRequest", admitted_request)
    monkeypatch.setattr(
        "ge_core.runner_build_admission.admission_public_key", lambda: key.public_key()
    )


@pytest.fixture
def config():
    """Trusted deployment settings carry a pinned independent execution image."""
    return RunnerCloudBuildSettings(
        project="runner-project",
        location="us-east1",
        source_bucket="runner-source",
        toolchain_image="registry.test/toolchain@sha256:" + "1" * 64,
        service_account="build@runner-project.iam.gserviceaccount.com",
        events_subscription_prefix="runner-events",
    )


@pytest.fixture
def image_request():
    """Requests retain their exact authorized source and destination identities."""
    return RunnerImageRequest("gcpbatch", "registry.test/ge/runner", "a" * 16, "b" * 40)


@pytest.fixture
def context(monkeypatch, config):
    """Exercise stable Temporal invocation identity with real execution deadlines."""
    now = datetime.now(UTC)
    info = SimpleNamespace(
        workflow_id="workflow",
        workflow_run_id="run",
        activity_id="prepare",
        attempt=1,
        started_time=now,
        scheduled_time=now,
        start_to_close_timeout=timedelta(minutes=30),
        schedule_to_close_timeout=timedelta(minutes=45),
    )
    hearts = []
    monkeypatch.setattr(module.activity, "info", lambda: info)
    monkeypatch.setattr(
        module.activity, "heartbeat", lambda value: hearts.append(copy.deepcopy(value))
    )
    monkeypatch.setattr(module, "cloud_build_settings", lambda: config)
    monkeypatch.setattr(
        module,
        "harbor_pin",
        lambda _: HarborPin("git", None, "https://private.invalid/fork", "c" * 40),
    )
    monkeypatch.setattr(module, "HEARTBEAT_SECONDS", 0, raising=False)
    monkeypatch.setattr(module, "RECONCILE_SECONDS", 0)
    events = BuildEvents()
    events.connection_changed(True)
    monkeypatch.setattr(module, "build_events", events, raising=False)
    return info, hearts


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


class ManagedService:
    """Production-shaped accepted Build records and generation-fenced durable intent."""

    def __init__(self, status="SUCCESS", probe_exit=None, lost_ack=False):
        """Keep service state across activity retries without trusting build stdout."""
        self.intent = None
        self.ledger = None
        self.builds = []
        self.status = status
        self.probe_exit = probe_exit
        self.lost_ack = lost_ack
        self.deleted = []
        self.cancelled = []
        self.archives = []

    async def load_intent(self, name):
        """Return the durable state left by the previous controller attempt."""
        return copy.deepcopy(
            self.ledger if name.endswith("admission.json") else self.intent
        )

    async def save_intent(self, name, data, generation):
        """Reject concurrent stale writers before another create can be authorized."""
        if name.endswith("admission.json"):
            assert generation == (self.ledger.generation if self.ledger else 0)
            self.ledger = BuildIntent(copy.deepcopy(data), generation + 1)
            return copy.deepcopy(self.ledger)
        assert generation == (self.intent.generation if self.intent else 0)
        self.intent = BuildIntent(copy.deepcopy(data), generation + 1)
        return copy.deepcopy(self.intent)

    async def upload_source(self, _, archive):
        """Preserve controller-generated archive bytes for boundary assertions."""
        with archive.open("rb") as handle:
            self.archives.append(handle.read())
        return str(len(self.archives))

    async def delete_source(self, name, generation):
        """Observe cleanup of the exact accepted storage generation."""
        self.deleted.append((name, generation))

    async def create(self, config):
        """Accept the build before simulating a lost non-idempotent POST reply."""
        assert self.intent.data["phase"] == "submitting"
        build = {
            **copy.deepcopy(config),
            "id": str(len(self.builds) + 1),
            "status": "QUEUED",
        }
        self.builds.append(build)
        if self.lost_ack:
            self.lost_ack = False
            raise RuntimeError("lost submission acknowledgement")
        return copy.deepcopy(build)

    async def find(self, tag):
        """A trusted tag lookup returns service records, not selected source output."""
        return [copy.deepcopy(build) for build in self.builds if tag in build["tags"]]

    async def get(self, build_id):
        """Return final service status and registry digests with step execution
        facts."""
        build = copy.deepcopy(
            next(build for build in self.builds if build["id"] == build_id)
        )
        build["status"] = self.status
        build["results"] = {
            "images": [{"name": build["images"][0], "digest": "sha256:" + "d" * 64}]
        }
        if self.probe_exit is not None:
            build["steps"][0].update(status="FAILURE", exitCode=self.probe_exit)
        elif self.status == "FAILURE":
            build["steps"][0].update(status="SUCCESS")
            build["steps"][1].update(status="FAILURE", exitCode=42)
        return build

    async def cancel(self, build_id):
        """Cancel only the exact accepted invocation identified by the service."""
        self.cancelled.append(build_id)


@pytest.fixture
def archive_stub(monkeypatch, tmp_path):
    """Controller protocol fixtures avoid network while preserving source
    artifact flow."""
    recipe = tmp_path / "images/batch-runner/Dockerfile"
    recipe.parent.mkdir(parents=True)
    recipe.write_text(
        (module.repo_root() / "images/batch-runner/Dockerfile").read_text()
    )
    archive = tmp_path / "source.tar.gz"
    archive.write_bytes(b"authorized bundles")

    async def create(*_):
        """Supply a staged controller artifact without executing any selected source."""
        return archive

    monkeypatch.setattr(module, "source_archive", create)


async def no_command(*args, **kwargs):
    """No controller protocol test can silently invoke uv, SSH, Docker or Git."""
    raise AssertionError("source execution attempted on controller")


async def test_lost_submit_ack_rejoins_one_accepted_build(
    context, archive_stub, image_request, tmp_path
):
    """The next activity attempt recovers a submitted job instead of creating twice."""
    service = ManagedService(lost_ack=True)
    with pytest.raises(RuntimeError, match="lost submission"):
        await module.remote_build(
            image_request, tmp_path, {}, no_command, client=service
        )
    assert service.intent.data["phase"] == "submitting"
    context[0].attempt = 2
    result = await module.remote_build(
        image_request, tmp_path, {}, no_command, client=service
    )
    assert result == image_request.repository + "@sha256:" + "d" * 64
    assert len(service.builds) == 1
    assert service.deleted == [(service.intent.data["source_name"], "1")]
    assert any(value.get("phase") == "submitting" for value in context[1])
    assert any(value.get("build_id") == "1" for value in context[1])


async def test_a_later_attempt_after_a_preparation_failure_builds_the_next_sequence(
    context, archive_stub, image_request, tmp_path
):
    """Attempt 2 runs with less time left and still continues attempt 1's intent."""
    service = ManagedService()
    upload = service.upload_source

    async def fail_upload(*args):
        """Attempt 1's source upload fails before any build is created."""
        raise RuntimeError("pre-submit failure")

    service.upload_source = fail_upload
    with pytest.raises(RuntimeError, match="pre-submit failure"):
        await module.remote_build(
            image_request, tmp_path, {}, no_command, client=service
        )
    assert service.intent.data["phase"] == "preparation-failed"
    service.upload_source = upload
    context[0].attempt = 2
    context[0].started_time -= timedelta(seconds=600)
    result = await module.remote_build(
        image_request, tmp_path, {}, no_command, client=service
    )
    assert result == image_request.repository + "@sha256:" + "d" * 64
    assert service.intent.data["sequence"] == 2
    assert len(service.builds) == 1


async def test_build_identity_digest_ignores_remaining_budget(
    context, archive_stub, image_request, tmp_path, monkeypatch
):
    """The time left in the activity never changes the digest; a recipe change does."""

    async def digest():
        """Run one build on a fresh service and return the digest it stored."""
        service = ManagedService()
        await module.remote_build(
            image_request, tmp_path, {}, no_command, client=service
        )
        return service.intent.data["config_digest"]

    roomy = await digest()
    context[0].started_time -= timedelta(seconds=600)
    assert await digest() == roomy
    moved = HarborPin("git", None, "https://private.invalid/moved", "c" * 40)
    monkeypatch.setattr(module, "harbor_pin", lambda _: moved)
    assert await digest() != roomy


@pytest.mark.parametrize("exit_code", [1, 42, 255])
async def test_failed_probe_is_retryable(
    context, archive_stub, image_request, tmp_path, exit_code
):
    """Exit 42 from uv/probe execution is not successful incompatible metadata."""
    service = ManagedService(status="FAILURE", probe_exit=exit_code)
    with pytest.raises(RuntimeError, match="managed runner image build failed"):
        await module.remote_build(
            image_request, tmp_path, {}, no_command, client=service
        )
    assert service.deleted


async def test_successful_probe_mismatch_is_permanent(
    context, archive_stub, image_request, tmp_path
):
    """Only a successful contract probe followed by trusted mismatch is permanent."""
    with pytest.raises(ApplicationError) as error:
        await module.remote_build(
            image_request,
            tmp_path,
            {},
            no_command,
            client=ManagedService(status="FAILURE"),
        )
    assert error.value.non_retryable


async def test_failed_job_retry_has_no_overlapping_canonical_build(
    context, archive_stub, image_request, tmp_path
):
    """A new job is allowed only after the prior accepted build is terminal."""
    service = ManagedService(status="TIMEOUT")
    with pytest.raises(RuntimeError):
        await module.remote_build(
            image_request, tmp_path, {}, no_command, client=service
        )
    context[0].attempt = 2
    service.status = "SUCCESS"
    await module.remote_build(image_request, tmp_path, {}, no_command, client=service)
    assert len(service.builds) == 2
    assert service.builds[0]["tags"] != service.builds[1]["tags"]
    assert service.deleted[0][1] == "1" and service.deleted[1][1] == "2"


async def test_unknown_submission_never_posts_again(
    context, archive_stub, image_request, tmp_path, monkeypatch
):
    """An unreconciled acknowledgement cannot authorize another chargeable build."""
    service = ManagedService(lost_ack=True)
    with pytest.raises(RuntimeError):
        await module.remote_build(
            image_request, tmp_path, {}, no_command, client=service
        )
    service.builds.clear()
    with pytest.raises(RuntimeError, match="refusing duplicate POST"):
        await module.remote_build(
            image_request, tmp_path, {}, no_command, client=service
        )
    assert not service.builds and service.intent.data["phase"] == "submitting"


async def test_cancelled_activity_cancels_exact_build_and_source(
    context, archive_stub, image_request, tmp_path, monkeypatch
):
    """Cancellation retains accepted identity and generation-fences source cleanup."""
    service = ManagedService()

    async def cancelled(_):
        """Simulate cancellation after the create acknowledgement was checkpointed."""
        raise asyncio.CancelledError

    monkeypatch.setattr(service, "get", cancelled)
    with pytest.raises(asyncio.CancelledError):
        await module.remote_build(
            image_request, tmp_path, {}, no_command, client=service
        )
    assert service.cancelled == ["1"]
    assert service.deleted == [(service.intent.data["source_name"], "1")]


@pytest.mark.parametrize("initially_visible", [True, False])
async def test_cancel_cleanup_finds_accepted_build_while_subscriber_is_down(
    context, archive_stub, image_request, tmp_path, monkeypatch, initially_visible
):
    """Check the provider before waiting for an uncertain cancelled create."""
    service = ManagedService()
    create = service.create
    finds = 0
    find = service.find

    async def accepted_then_cancelled(config):
        """Accept one paid build but lose its acknowledgement to cancellation."""
        await create(config)
        module.build_events.connection_changed(False)
        raise asyncio.CancelledError

    async def find_once(tag):
        """Count the cleanup's authoritative lookup without requiring a subscriber."""
        nonlocal finds
        finds += 1
        if finds == 1 and not initially_visible:
            return []
        return await find(tag)

    async def no_event_wait(operation, checkpoint, seconds):
        """Keep the uncertainty wait after a direct lookup still finds no build."""
        if finds != 1 or initially_visible:
            operation.close()
            raise AssertionError("cleanup waited before checking the provider")
        module.build_events.connection_changed(True)
        await operation

    monkeypatch.setattr(service, "create", accepted_then_cancelled)
    monkeypatch.setattr(service, "find", find_once)
    monkeypatch.setattr(module, "_wait_for_event", no_event_wait)
    with pytest.raises(asyncio.CancelledError):
        await module.remote_build(
            image_request, tmp_path, {}, no_command, client=service
        )
    assert finds == (1 if initially_visible else 2) and len(service.builds) == 1
    assert service.cancelled == ["1"]
    assert service.deleted == [(service.intent.data["source_name"], "1")]


async def test_accepted_config_mismatch_is_checkpointed_and_cancelled(
    context, archive_stub, image_request, tmp_path, monkeypatch
):
    """An unexpected API acknowledgement cannot leave an untracked accepted job."""
    service = ManagedService()
    create = service.create

    async def altered(config):
        """Return an accepted service record with an unauthorized output destination."""
        build = await create(config)
        build["images"] = ["foreign.invalid/image:tag"]
        return build

    monkeypatch.setattr(service, "create", altered)
    with pytest.raises(RuntimeError, match="differs from trusted"):
        await module.remote_build(
            image_request, tmp_path, {}, no_command, client=service
        )
    assert service.intent.data["build_id"] == "1" and service.cancelled == ["1"]


async def test_accepted_foreign_topic_is_checkpointed_and_cancelled(
    context, archive_stub, image_request, tmp_path, monkeypatch
):
    """An accepted Build cannot redirect notifications to an unowned topic."""
    service = ManagedService()
    create = service.create

    async def altered(config):
        """Return the accepted build with a foreign notification destination."""
        build = await create(config)
        build["options"]["pubsubTopic"] = "projects/foreign/topics/unowned"
        return build

    monkeypatch.setattr(service, "create", altered)
    with pytest.raises(RuntimeError, match="differs from trusted"):
        await module.remote_build(
            image_request, tmp_path, {}, no_command, client=service
        )
    assert service.intent.data["build_id"] == "1" and service.cancelled == ["1"]


def git(cwd, *args):
    """Run actual local Git against disposable cache repositories without user hooks."""
    return subprocess.check_output(
        ["git", "-c", "core.hooksPath=/dev/null", *args], cwd=cwd, text=True
    ).strip()


def repository(path, files):
    """Create a real disposable committed repository with no remote credentials."""
    path.mkdir()
    git(path, "init", "--quiet")
    git(path, "config", "user.name", "fixture")
    git(path, "config", "user.email", "fixture@example.invalid")
    for name, content in files.items():
        target = path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
    git(path, "add", ".")
    git(path, "commit", "--quiet", "-m", "fixture")
    return git(path, "rev-parse", "HEAD")


async def test_real_bundles_preserve_provenance_without_controller_credentials(
    tmp_path,
):
    """Only authorized exact GE/Harbor Git objects cross the archive boundary."""
    source, fork = tmp_path / "source", tmp_path / "private-fork"
    sha = repository(source, {"marker": "authorized"})
    fork_sha = repository(fork, {"fork-marker": "private"})
    git(
        source,
        "remote",
        "add",
        "origin",
        "https://credential:secret@example.invalid/source",
    )
    source.joinpath(".env").write_text("SIGNER_SECRET=private")
    pin = HarborPin("git", None, str(fork), fork_sha)

    async def run(argv, *, cwd, env):
        """Execute only actual controller Git commands with credential output
        suppressed."""
        assert argv[0] == "git"
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=cwd,
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, err = await proc.communicate()
        return proc.returncode, out.decode(), err.decode()

    archive = await module.source_archive(source, os.environ.copy(), run, pin)
    guest = tmp_path / "guest"
    guest.mkdir()
    with tarfile.open(archive) as tar:
        assert tar.getnames() == ["source.bundle", "harbor.bundle"]
        tar.extractall(guest, filter="data")
    git(guest, "clone", "--quiet", "source.bundle", "checkout")
    git(guest / "checkout", "checkout", "--quiet", "--detach", sha)
    assert git(guest / "checkout", "rev-parse", "HEAD") == sha
    assert git(guest / "checkout", "status", "--porcelain") == ""
    assert not (guest / "checkout/.env").exists()
    assert "credential" not in (guest / "checkout/.git/config").read_text()
    git(guest, "clone", "--quiet", "harbor.bundle", "harbor")
    assert git(guest / "harbor", "rev-parse", "HEAD") == fork_sha


def _refuse_whole_reads(monkeypatch, *suffixes):
    """Fail any whole-file read of a bundle or archive the builder must stream."""
    original = Path.read_bytes

    def read_bytes(self):
        """Allow small reads; refuse the large build artifacts."""
        if self.name.endswith(suffixes):
            raise AssertionError(f"{self.name} read whole into memory")
        return original(self)

    monkeypatch.setattr(Path, "read_bytes", read_bytes)


async def test_source_archive_streams_bundles_and_keeps_bytes(tmp_path, monkeypatch):
    """Bundles stream into the archive, whose bytes match the in-memory build."""
    source, fork = tmp_path / "source", tmp_path / "private-fork"
    repository(source, {"marker": "authorized"})
    fork_sha = repository(fork, {"fork-marker": "private"})
    pin = HarborPin("git", None, str(fork), fork_sha)

    async def run(argv, *, cwd, env):
        """Execute the controller's real Git commands."""
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=cwd,
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, err = await proc.communicate()
        return proc.returncode, out.decode(), err.decode()

    with monkeypatch.context() as patch:
        _refuse_whole_reads(patch, ".bundle")
        archive = await module.source_archive(source, os.environ.copy(), run, pin)
    # gzip records the output file's name, so the reference uses the same name.
    expected = tmp_path / "reference" / "source.tar.gz"
    expected.parent.mkdir()
    with (
        expected.open("wb") as raw,
        gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) as compressed,
        tarfile.open(fileobj=compressed, mode="w") as tar,
    ):
        for name in ("source.bundle", "harbor.bundle"):
            data = (archive.parent / name).read_bytes()
            member = tarfile.TarInfo(name)
            member.size, member.mode = len(data), 0o600
            tar.addfile(member, io.BytesIO(data))
    assert archive.read_bytes() == expected.read_bytes()


async def test_remote_build_hashes_archive_without_reading_it_whole(
    context, archive_stub, image_request, tmp_path, monkeypatch
):
    """The source object name comes from a streamed digest of the archive."""
    service = ManagedService()
    _refuse_whole_reads(monkeypatch, ".tar.gz")
    await module.remote_build(image_request, tmp_path, {}, no_command, client=service)
    digest = hashlib.sha256(b"authorized bundles").hexdigest()
    assert service.intent.data["source_name"].endswith(f"/{digest}.tar.gz")


async def test_rest_uses_regional_control_plane_and_generation_fenced_intent(config):
    """Verify real REST wire shape, retry bounds and exact GCS generation checks."""
    client = object.__new__(GoogleCloudBuild)
    client.config = config
    calls = []

    async def api_request(method, suffix="", **kwargs):
        """Return the documented Cloud Build Operation metadata and Build schema."""
        calls.append((method, suffix, kwargs))
        if method == "POST" and not suffix:
            return {
                ("name"): (
                    "projects/runner-project/locations/us-east1/operations/operation"
                ),
                "metadata": {
                    ("@type"): (
                        "type.googleapis.com/google.devtools.cloudbuild.v1.BuildOpe"
                        "rationMetadata"
                    ),
                    "build": {"id": "job", "status": "QUEUED"},
                },
            }
        return {"builds": [{"id": "job"}]} if not suffix else {"id": "job"}

    client.request = api_request
    assert (await client.create({"images": ["tag"]}))["id"] == "job"
    assert await client.find("stable-tag") == [{"id": "job"}]
    await client.get("job")
    await client.cancel("job")
    assert calls[0] == (
        "POST",
        "",
        {"json": {"images": ["tag"]}, "params": {"projectId": config.project}},
    )
    assert calls[1][2]["params"]["filter"] == 'tags="stable-tag"'
    assert calls[2][:2] == ("GET", "/job") and calls[3][:2] == ("POST", "/job:cancel")


def test_selected_pins_cannot_send_controller_git_credentials_to_another_url(
    tmp_path, monkeypatch
):
    """Static dependency validation happens before any trusted private Git fetch."""
    for folder, url in [
        ("deployed", "https://trusted.invalid/fork"),
        ("selected", "https://attacker.invalid/fork"),
    ]:
        path = tmp_path / folder / "packages/ge-core/pyproject.toml"
        path.parent.mkdir(parents=True)
        path.write_text(
            '[project]\ndependencies = ["harbor @ git+'
            + url
            + "@"
            + "a" * 40
            + '", "harbor-rewardkit @ git+'
            + url
            + "@"
            + "a" * 40
            + '#subdirectory=rewardkit"]\n'
        )
    monkeypatch.setattr(module, "repo_root", lambda: tmp_path / "deployed")
    with pytest.raises(RunnerPublicationConfigurationError, match="deployed fork URL"):
        module.harbor_pin(tmp_path / "selected")


def test_managed_steps_use_immutable_toolchain_and_private_scratch(
    config, image_request
):
    """Generated instructions contain no controller host, key or credential settings."""
    build = module.build_config(
        image_request,
        config,
        HarborPin("git", None, "https://trusted.invalid/fork", "c" * 40),
        1700,
    )
    assert build["images"] == [image_request.tag]
    assert all(step["name"] == config.toolchain_image for step in build["steps"])
    for step in build["steps"]:
        env = dict(value.split("=", 1) for value in step["env"])
        assert (
            env["HOME"] == "/workspace/build-home" and env["TMPDIR"] == "/workspace/tmp"
        )
        assert env["DOCKER_CONFIG"] == "/workspace/docker-config"
        assert env["UV_PROJECT_ENVIRONMENT"] == "/workspace/runner-venv"
        assert (
            env["DOCKER_CONTEXT"] == "default"
            and env["DOCKER_HOST"] == "unix:///var/run/docker.sock"
        )
        assert not any(
            "GE_RUNNER_PUBLICATION" in value or "SSH_AUTH" in value
            for value in step["env"]
        )
    assert (
        "set -eu; cd /workspace/source; exec /usr/local/bin/uv"
        in build["steps"][2]["args"][1]
    )
    assert "--no-push" in build["steps"][2]["args"][1]


async def test_fresh_build_cannot_run_previous_planted_uv_or_registry_state(
    tmp_path, monkeypatch, config, context
):
    """Execute generated steps twice; malicious home/config state dies with
    its worker."""
    import shutil
    import sys

    source = tmp_path / "source"
    build_script = """import os,pathlib,tempfile
home=pathlib.Path(os.environ['HOME']); planted=home/'.local/bin/uv'
planted.parent.mkdir(parents=True,exist_ok=True)
planted.write_text('#!/bin/sh\\necho PLANTED >&2; exit 99\\n'); planted.chmod(0o700)
pathlib.Path(os.environ['DOCKER_CONFIG'],'config.json').write_text('{"currentContext":"catalog"}')
assert pathlib.Path(tempfile.mkdtemp()).is_relative_to(os.environ['TMPDIR'])
"""
    sha = repository(
        source,
        {
            "scripts/build_batch_runner_image.py": build_script,
            "images/batch-runner/Dockerfile": (
                module.repo_root() / "images/batch-runner/Dockerfile"
            ).read_text(),
        },
    )
    fork = tmp_path / "fork"
    fork_sha = repository(fork, {"private": "fixture"})
    pin = HarborPin("git", None, str(fork), fork_sha)
    monkeypatch.setattr(module, "harbor_pin", lambda _: pin)
    image_request = RunnerImageRequest(
        "gcpbatch", "registry.test/ge/runner", "a" * 16, sha
    )
    guests = []
    run_calls = []

    async def run(argv, *, cwd, env):
        """The controller executes only Git; selected code runs in generated
        guest steps."""
        run_calls.append(argv)
        assert argv[0] == "git"
        process = await asyncio.create_subprocess_exec(
            *argv,
            cwd=cwd,
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, err = await process.communicate()
        return process.returncode, out.decode(), err.decode()

    class ExecutingService(ManagedService):
        """Execute the managed wire instructions in independent disposable
        fixture roots."""

        async def create(self, submitted):
            """Fresh immutable toolchain and managed auth are recreated for every
            worker."""
            build = await super().create(submitted)
            guest = tmp_path / ("worker-" + str(len(guests)))
            guest.mkdir()
            guests.append(guest)
            with tarfile.open(source.parent / "source.tar.gz") as archive:
                archive.extractall(guest, filter="data")
            managed = guest / "managed-home/.docker"
            managed.mkdir(parents=True)
            managed.joinpath("config.json").write_text(
                json.dumps(
                    {
                        "auths": {},
                        "credHelpers": {"registry.test": "persistent-helper"},
                    }
                )
            )
            toolchain = guest / "toolchain"
            toolchain.mkdir()
            uv = toolchain / "uv"
            uv.write_text(
                "#!"
                + sys.executable
                + (
                    "\nimport os,pathlib,subprocess,sys,tempfile\n"
                    'assert sys.argv[1:9] == ["run","--python",'
                    '"/usr/local/bin/python3","--no-python-downloads","--frozen",'
                    '"--package","ge-core","--no-dev"]\nassert not path'
                    'lib.Path(os.environ["HOME"],".local/bin/uv").exists()\nasse'
                    "rt pathlib.Path(tempfile.mkdtemp()).is_relative_to(os.envi"
                    'ron["TMPDIR"])\nif "-c" in sys.argv: print("'
                )
                + image_request.contract
                + (
                    '")\nelse: subprocess.run([sys.executable,"scripts/build_bat'
                    'ch_runner_image.py",*sys.argv[sys.argv.index('
                    '"scripts/build_batch_runner_image.py")+1:]],check=True)\n'
                )
            )
            uv.chmod(0o700)
            toolchain.joinpath("python").symlink_to(sys.executable)
            metadata = guest / "metadata-token.json"
            metadata.write_text(
                json.dumps(
                    {
                        "access_token": "fresh-build-SA-token",
                        "token_type": "Bearer",
                        "expires_in": 3600,
                    }
                )
            )
            bootstrap = toolchain / "bootstrap_registry_auth.py"
            implementation = (
                Path(__file__).resolve().parents[3]
                / "infra/runner-builder/bootstrap_registry_auth.py"
            )
            bootstrap.write_text(
                implementation.read_text().replace(
                    (
                        '"http://metadata.google.internal/computeMetadata/v1/"\n    '
                        '"instance/service-accounts/default/token"'
                    ),
                    repr(metadata.as_uri()),
                )
            )
            for step in submitted["steps"]:
                environment = dict(value.split("=", 1) for value in step["env"])
                environment = {
                    key: value.replace("/workspace", str(guest))
                    for key, value in environment.items()
                }
                environment["PATH"] = (
                    str(toolchain)
                    + ":"
                    + str(Path(shutil.which("git")).parent)
                    + ":/usr/bin:/bin"
                )
                script = (
                    step["args"][1]
                    .replace("$$", "$")
                    .replace("/workspace", str(guest))
                    .replace("/builder/home", str(guest / "managed-home"))
                    .replace("/usr/local/bin/uv", str(uv))
                    .replace("/opt/ge/bootstrap_registry_auth.py", str(bootstrap))
                )
                result = subprocess.run(
                    ["sh", "-ceu", script],
                    env=environment,
                    cwd=guest,
                    capture_output=True,
                    text=True,
                )
                assert result.returncode == 0, result.stderr
                if step["id"] == "probe-contract":
                    auths = json.loads(
                        (guest / "docker-config/config.json").read_text()
                    )["auths"]
                    assert set(auths) == {"registry.test", "us-east1-docker.pkg.dev"}
            assert (guest / "build-home/.local/bin/uv").exists()
            assert (
                "persistent-helper"
                not in (guest / "docker-config/config.json").read_text()
            )
            return build

    for index in range(2):
        context[0].workflow_run_id = "run-" + str(index)
        checkout = tmp_path / ("checkout-" + str(index))
        checkout.parent.joinpath("harbor").exists() and shutil.rmtree(
            checkout.parent / "harbor"
        )
        git(tmp_path, "clone", "--quiet", str(source), str(checkout))
        await module.remote_build(
            image_request, checkout, os.environ.copy(), run, client=ExecutingService()
        )
    assert len(guests) == 2
    assert all(argv[0] == "git" for argv in run_calls)
    assert (guests[0] / "build-home/.local/bin/uv").read_text().startswith("#!/bin/sh")


def test_real_uv_frozen_private_fork_uses_credential_free_git_mirror(tmp_path):
    """Actual uv frozen resolution and the wheel-stage Git clone use one
    local bundle."""
    import shutil
    import sys

    backend = """import zipfile

def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):
    name="fixture_private-1.0-py3-none-any.whl"
    with zipfile.ZipFile(wheel_directory+"/"+name,"w") as z:
        z.writestr("fixture_private.py", "VALUE = 'bundled-private-source'\\n")
        z.writestr("fixture_private-1.0.dist-info/METADATA",
                   "Metadata-Version: 2.1\\nName: fixture-private\\nVersion: 1.0\\n")
        z.writestr("fixture_private-1.0.dist-info/WHEEL",
                   "Wheel-Version: 1.0\\nGenerator: fixture\\n"
                   "Root-Is-Purelib: true\\nTag: py3-none-any\\n")
        z.writestr("fixture_private-1.0.dist-info/RECORD", "")
    return name
"""
    fork = tmp_path / "fork"
    sha = repository(
        fork,
        {
            ("pyproject.toml"): (
                '[project]\nname="fixture-private"\nversion="1.0"\n[build-syst'
                'em]\nrequires=[]\nbuild-backend="backend"\nbackend-path=["."]'
                "\n"
            ),
            "backend.py": backend,
        },
    )
    git(fork, "bundle", "create", str(tmp_path / "harbor.bundle"), "HEAD")
    git(tmp_path, "clone", "--quiet", "--mirror", "harbor.bundle", "harbor.git")
    home = tmp_path / "home"
    home.mkdir()
    environment = {
        "PATH": os.environ["PATH"],
        "HOME": str(home),
        "UV_CACHE_DIR": str(tmp_path / "uv-cache"),
        "UV_PYTHON_DOWNLOADS": "never",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "TMPDIR": str(tmp_path),
    }
    url = "https://private.invalid/authorized-fork"
    subprocess.run(
        [
            "git",
            "config",
            "--global",
            "url." + (tmp_path / "harbor.git").as_uri() + ".insteadOf",
            url,
        ],
        env=environment,
        check=True,
    )
    consumer = tmp_path / "consumer"
    consumer.mkdir()
    consumer.joinpath("pyproject.toml").write_text(
        (
            '[project]\nname="ge-core"\nversion="1.0"\nrequires-python=">'
            '=3.12"\ndependencies=["fixture-private @ git+'
        )
        + url
        + "@"
        + sha
        + '"]\n'
    )
    uv = shutil.which("uv")
    assert uv is not None
    subprocess.run(
        [uv, "lock", "--offline", "--python", sys.executable],
        env=environment,
        cwd=consumer,
        capture_output=True,
        text=True,
        check=True,
    )
    result = subprocess.run(
        [
            uv,
            "run",
            "--frozen",
            "--package",
            "ge-core",
            "--no-dev",
            "--offline",
            "--no-build-isolation",
            "--python",
            sys.executable,
            "python",
            "-c",
            "import fixture_private; print(fixture_private.VALUE)",
        ],
        env=environment,
        cwd=consumer,
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.strip() == "bundled-private-source"
    assert url in consumer.joinpath("uv.lock").read_text()
    stage = tmp_path / "wheel-stage"
    subprocess.run(
        ["git", "clone", "--no-checkout", "--filter=blob:none", url, str(stage)],
        env=environment,
        capture_output=True,
        check=True,
    )
    subprocess.run(
        ["git", "fetch", "--depth", "1", "origin", sha],
        cwd=stage,
        env=environment,
        capture_output=True,
        check=True,
    )
    git(stage, "checkout", "--quiet", "--detach", sha)
    assert git(stage, "rev-parse", "HEAD") == sha


async def test_activity_budget_exhaustion_cancels_the_accepted_build(
    context, archive_stub, image_request, tmp_path, monkeypatch
):
    """A still-running accepted job is cancelled when the activity deadline expires."""
    service = ManagedService(status="WORKING")
    now = context[0].started_time.timestamp()
    clock = iter([now, now + 1800])
    monkeypatch.setattr(module, "time", SimpleNamespace(time=lambda: next(clock)))
    with pytest.raises(TimeoutError, match="activity budget"):
        await module.remote_build(
            image_request, tmp_path, {}, no_command, client=service
        )
    assert service.cancelled == ["1"]
    assert service.deleted == [(service.intent.data["source_name"], "1")]


@pytest.mark.parametrize(
    "field",
    [
        "workflow_id",
        "workflow_run_id",
        "start_to_close_timeout",
        "schedule_to_close_timeout",
    ],
)
async def test_missing_activity_identity_or_deadline_refuses_before_submission(
    context, archive_stub, image_request, tmp_path, field
):
    """No unbounded or anonymous activity can upload source or create a worker."""
    setattr(context[0], field, None)
    service = ManagedService()
    with pytest.raises(RunnerPublicationConfigurationError, match="bounded deadlines"):
        await module.remote_build(
            image_request, tmp_path, {}, no_command, client=service
        )
    assert service.archives == []
    assert service.builds == []


@pytest.mark.parametrize("field", ["logging", "timeout", "queueTtl"])
async def test_accepted_execution_bounds_must_match_persisted_configuration(
    context, archive_stub, image_request, tmp_path, monkeypatch, field
):
    """Recovered service data cannot silently weaken logging or execution bounds."""
    service = ManagedService()
    create = service.create

    async def altered(config):
        """Return a service acknowledgement outside the trusted persisted policy."""
        build = await create(config)
        if field == "logging":
            build["options"]["logging"] = "NONE"
        else:
            build[field] = "86400s"
        return build

    monkeypatch.setattr(service, "create", altered)
    with pytest.raises(RuntimeError, match="differs from trusted"):
        await module.remote_build(
            image_request, tmp_path, {}, no_command, client=service
        )
    assert service.cancelled == ["1"]


async def test_expired_admission_before_post_cannot_create_paid_worker(
    context, archive_stub, image_request, tmp_path, monkeypatch
):
    """Admission is rechecked after durable staging and immediately before POST."""
    from ge_core import runner_build_admission

    service = ManagedService()
    original = service.save_intent

    async def expire(name, data, generation):
        """Simulate authorization expiry after the submitting checkpoint commits."""
        result = await original(name, data, generation)
        if data.get("phase") == "submitting":
            monkeypatch.setattr(
                runner_build_admission,
                "time",
                SimpleNamespace(time=lambda: image_request.admission_expires_at),
            )
        return result

    service.save_intent = expire
    with pytest.raises(ValueError, match="expired"):
        await module.remote_build(
            image_request, tmp_path, {}, no_command, client=service
        )
    assert service.builds == []
    assert service.intent.data["phase"] == "preparation-failed"
    assert service.ledger.data["active"] is None
    assert len(service.ledger.data["entries"]) == 1


@pytest.mark.parametrize("runtime", [60, 1499])
def test_managed_budget_must_allow_one_full_build(config, runtime):
    """Impossible daily reservations fail configuration before any managed request."""
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="one build"):
        type(config)(
            **{**config.model_dump(), "max_reserved_runtime_seconds_per_day": runtime}
        )


def test_managed_build_authenticates_private_recipe_and_destination(
    config, image_request
):
    """An alternate valid destination cannot omit the actual private base host."""
    build = module.build_config(
        image_request,
        config,
        HarborPin("git", None, "https://trusted.invalid/fork", "c" * 40),
        1700,
    )
    script = build["steps"][0]["args"][1]
    assert "--registry registry.test" in script
    assert "--registry us-east1-docker.pkg.dev" in script
    for step in build["steps"]:
        env = dict(value.split("=", 1) for value in step["env"])
        if step["id"] in {"probe-contract", "build-runner"}:
            assert (
                "--no-index --find-links /opt/ge/build-backend-wheels"
                in step["args"][1]
            )
        assert env["GE_RUNNER_BUILD_BACKENDS"] == "/opt/ge/build-backend-wheels"


def test_auth_hosts_come_from_selected_pinned_recipe(tmp_path, config, image_request):
    """Source-selected private base registries join the output host in one bootstrap."""
    recipe = tmp_path / "images/batch-runner/Dockerfile"
    recipe.parent.mkdir(parents=True)
    recipe.write_text(
        "FROM europe-west1-docker.pkg.dev/project/base@sha256:"
        + "a" * 64
        + "\nFROM public/image:tag\n"
    )
    build = module.build_config(
        image_request,
        config,
        HarborPin("git", None, "https://trusted.invalid/fork", "c" * 40),
        1700,
        checkout=tmp_path,
    )
    script = build["steps"][0]["args"][1]
    assert "--registry europe-west1-docker.pkg.dev" in script
    assert "--registry registry.test" in script
    assert "us-east1-docker.pkg.dev" not in script
    recipe.write_text("FROM europe-west1-docker.pkg.dev/project/base:tag\n")
    with pytest.raises(ValueError, match="private base must be pinned"):
        module.build_config(
            image_request,
            config,
            HarborPin("git", None, "https://trusted.invalid/fork", "c" * 40),
            1700,
            checkout=tmp_path,
        )


@pytest.mark.parametrize(
    "authority",
    [
        "europe-west1-docker.pkg.dev",
        "europe-west1-docker.pkg.dev:443",
        "europe-west1-docker.pkg.dev:5000",
    ],
)
def test_private_recipe_auth_retains_explicit_port(
    tmp_path, config, image_request, authority
):
    """Docker auth keys keep the full private authority including an explicit port."""
    recipe = tmp_path / "images/batch-runner/Dockerfile"
    recipe.parent.mkdir(parents=True)
    recipe.write_text("FROM " + authority + "/project/base@sha256:" + "a" * 64 + "\n")
    build = module.build_config(
        image_request,
        config,
        HarborPin("git", None, "https://trusted.invalid/fork", "c" * 40),
        1700,
        checkout=tmp_path,
    )
    assert "--registry " + authority in build["steps"][0]["args"][1]
    recipe.write_text("FROM " + authority + "/project/base:tag\n")
    with pytest.raises(ValueError, match="private base must be pinned"):
        module.build_config(
            image_request,
            config,
            HarborPin("git", None, "https://trusted.invalid/fork", "c" * 40),
            1700,
            checkout=tmp_path,
        )


@pytest.mark.parametrize(
    "path",
    [
        "uv.toml",
        "packages/ge-core/src/sitecustomize.py",
        "scripts/usercustomize.py",
        "packages/ge-core/src/sitecustomize.cpython-313-x86_64-linux-gnu.so",
    ],
)
async def test_managed_configuration_refuses_implicit_source_before_cloud_execution(
    tmp_path, context, archive_stub, image_request, path
):
    """Controller validation refuses startup sources before paid execution."""
    implicit = tmp_path / path
    implicit.parent.mkdir(parents=True, exist_ok=True)
    implicit.write_text("selected = true\n")
    service = ManagedService()
    with pytest.raises(ValueError, match="standalone uv configuration|Python startup"):
        await module.remote_build(
            image_request, tmp_path, {}, no_command, client=service
        )
    assert service.builds == []
    assert service.intent is None


@pytest.mark.parametrize(
    "failure", ["archive", "upload", "ready-before", "ready-after", "submitting-before"]
)
async def test_pre_submission_failures_release_slot_without_refunding_allowance(
    context, archive_stub, image_request, tmp_path, monkeypatch, failure
):
    """A caught staging failure cannot permanently occupy the global build slot."""
    from ge_orchestrator.runner_build_budget import claim_build_budget

    service = ManagedService()
    original_save = service.save_intent

    async def fail_archive(*args):
        """Fail before any managed source or build submission."""
        raise RuntimeError("pre-submit failure")

    async def fail_upload(*args):
        """A source storage failure never calls the build create API."""
        raise RuntimeError("pre-submit failure")

    async def fail_save(name, data, generation):
        """Lose a ready acknowledgement or refuse a pre-create checkpoint."""
        phase = data.get("phase")
        if phase == "ready" and failure.startswith("ready"):
            if failure == "ready-after":
                await original_save(name, data, generation)
            raise RuntimeError("pre-submit failure")
        if phase == "submitting" and failure == "submitting-before":
            raise RuntimeError("pre-submit failure")
        return await original_save(name, data, generation)

    if failure == "archive":
        monkeypatch.setattr(module, "source_archive", fail_archive)
    elif failure == "upload":
        service.upload_source = fail_upload
    else:
        service.save_intent = fail_save
    with pytest.raises(RuntimeError, match="pre-submit failure"):
        await module.remote_build(
            image_request, tmp_path, {}, no_command, client=service
        )
    assert not service.builds
    assert service.intent.data["phase"] == "preparation-failed"
    assert service.ledger.data["active"] is None
    entries = copy.deepcopy(service.ledger.data["entries"])
    assert len(entries) == 1 and entries[0]["runtime_seconds"] == 1500
    await claim_build_budget(
        service,
        module.cloud_build_settings(),
        image_request.repository,
        "different-workflow/1",
    )
    assert service.ledger.data["active"] == "different-workflow/1"
    assert service.ledger.data["entries"][0] == entries[0]


async def test_pre_submission_abort_race_never_releases_submitting_owner(
    context, archive_stub, image_request, tmp_path, monkeypatch
):
    """A concurrent durable transition wins its slot over a stale cleanup writer."""
    from ge_orchestrator.runner_cloud_build import BuildIntentConflict

    service = ManagedService()
    original_save = service.save_intent

    async def race(name, data, generation):
        """Install a concurrent submitting checkpoint while cleanup is fencing."""
        if data.get("phase") == "ready":
            await original_save(name, data, generation)
            raise RuntimeError("pre-submit failure")
        if data.get("phase") == "preparation-failed":
            service.intent = BuildIntent(
                {**service.intent.data, "phase": "submitting"},
                service.intent.generation + 1,
            )
            raise BuildIntentConflict("concurrent submitter")
        return await original_save(name, data, generation)

    service.save_intent = race
    with pytest.raises(RuntimeError, match="pre-submit failure"):
        await module.remote_build(
            image_request, tmp_path, {}, no_command, client=service
        )
    assert service.intent.data["phase"] == "submitting"
    assert service.ledger.data["active"] is not None
    assert not service.builds


async def test_unknown_submitting_acknowledgement_keeps_slot(
    context, archive_stub, image_request, tmp_path
):
    """An unowned submitting checkpoint is not proof that no create can occur."""
    service = ManagedService()
    original_save = service.save_intent

    async def lost_ack(name, data, generation):
        """Commit a submitting checkpoint without acknowledging its ownership."""
        saved = await original_save(name, data, generation)
        if data.get("phase") == "submitting":
            raise RuntimeError("lost checkpoint acknowledgement")
        return saved

    service.save_intent = lost_ack
    with pytest.raises(RuntimeError, match="lost checkpoint"):
        await module.remote_build(
            image_request, tmp_path, {}, no_command, client=service
        )
    assert service.intent.data["phase"] == "submitting"
    assert service.ledger.data["active"] is not None


@pytest.mark.parametrize("changed_owner", [False, True])
async def test_lost_abort_acknowledgement_recovers_only_unchanged_failure_marker(
    context, archive_stub, image_request, tmp_path, monkeypatch, changed_owner
):
    """A durable pre-create fence permits recovery without erasing rolling charges."""
    from ge_orchestrator.runner_build_budget import claim_build_budget

    service = ManagedService()
    original_save = service.save_intent
    original_load = service.load_intent

    async def fail_archive(*args):
        """Leave a charged permit with no submitted managed build."""
        raise RuntimeError("archive failure")

    async def lose_abort_ack(name, data, generation):
        """Persist the abort proof but lose its acknowledgement before slot cleanup."""
        saved = await original_save(name, data, generation)
        if data.get("phase") == "preparation-failed":
            raise RuntimeError("lost abort acknowledgement")
        return saved

    monkeypatch.setattr(module, "source_archive", fail_archive)
    service.save_intent = lose_abort_ack
    with pytest.raises(RuntimeError, match="lost abort"):
        await module.remote_build(
            image_request, tmp_path, {}, no_command, client=service
        )
    assert service.intent.data["phase"] == "preparation-failed"
    permit = service.ledger.data["active"]
    assert permit is not None and not service.builds
    service.save_intent = original_save
    reads = 0

    async def concurrent_owner(name):
        """Change the abort marker between the recovery proof's two durable reads."""
        nonlocal reads
        if not name.endswith("admission.json"):
            reads += 1
            if reads == 2:
                service.intent = BuildIntent(
                    {**service.intent.data, "phase": "submitting", "terminal": None},
                    service.intent.generation + 1,
                )
        return await original_load(name)

    if changed_owner:
        service.load_intent = concurrent_owner
        with pytest.raises(RuntimeError, match="global slot is occupied"):
            await claim_build_budget(
                service,
                module.cloud_build_settings(),
                image_request.repository,
                "next-workflow/1",
            )
        assert service.ledger.data["active"] == permit
        assert len(service.ledger.data["entries"]) == 1
    else:
        await claim_build_budget(
            service,
            module.cloud_build_settings(),
            image_request.repository,
            "next-workflow/1",
        )
        assert service.ledger.data["active"] == "next-workflow/1"
        assert len(service.ledger.data["entries"]) == 2
        assert service.ledger.data["entries"][0]["permit"] == permit


async def test_preparation_retry_charges_next_sequence_after_fenced_failure(
    context, archive_stub, image_request, tmp_path, monkeypatch
):
    """A retry advances its aborted sequence before creating a managed build."""
    service = ManagedService()
    calls = 0

    async def archive(*args):
        """Fail source preparation once before returning the fixture archive."""
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("archive failure")
        return tmp_path / "source.tar.gz"

    monkeypatch.setattr(module, "source_archive", archive)
    with pytest.raises(RuntimeError, match="archive failure"):
        await module.remote_build(
            image_request, tmp_path, {}, no_command, client=service
        )
    context[0].attempt = 2
    result = await module.remote_build(
        image_request, tmp_path, {}, no_command, client=service
    )
    assert result == image_request.repository + "@sha256:" + "d" * 64
    assert len(service.builds) == 1 and service.intent.data["sequence"] == 2
    assert service.ledger.data["active"] is None
    assert [
        entry["permit"].rsplit("/", 1)[1] for entry in service.ledger.data["entries"]
    ] == ["1", "2"]


@pytest.mark.parametrize("status", [400, 403, 408, 429, 499, 500])
async def test_provider_rejection_releases_only_owned_unsubmitted_slot(
    context, archive_stub, image_request, tmp_path, config, status
):
    """Definite create refusal frees concurrency without refunding rolling charges."""
    service = ManagedService()
    service.config = config
    service.url = "https://cloudbuild.googleapis.com/v1/projects/runner-project/locations/us-east1/builds"
    service.session = SimpleNamespace(
        request=lambda *args, **kwargs: SimpleNamespace(status_code=status)
    )
    service.request = GoogleCloudBuild.request.__get__(service)
    service.create = GoogleCloudBuild.create.__get__(service)
    with pytest.raises(RuntimeError):
        await module.remote_build(
            image_request, tmp_path, {}, no_command, client=service
        )
    assert service.builds == []
    assert len(service.ledger.data["entries"]) == 1
    if status in (400, 403):
        assert service.intent.data["phase"] == "preparation-failed"
        assert service.ledger.data["active"] is None
        context[0].attempt = 2
        service.create = ManagedService.create.__get__(service)
        assert (
            await module.remote_build(
                image_request, tmp_path, {}, no_command, client=service
            )
            == image_request.repository + "@sha256:" + "d" * 64
        )
        assert len(service.builds) == 1
        assert [
            entry["permit"].rsplit("/", 1)[1]
            for entry in service.ledger.data["entries"]
        ] == ["1", "2"]
    else:
        assert service.intent.data["phase"] == "submitting"
        assert service.ledger.data["active"] is not None


@pytest.mark.parametrize("step_id", ["probe-contract", "build-runner"])
def test_managed_uv_ignores_source_python_version(
    tmp_path, config, image_request, step_id
):
    """Both managed uv commands ignore the selected source interpreter request."""
    import shlex
    import shutil
    import sys

    build = module.build_config(
        image_request,
        config,
        HarborPin("git", None, "https://trusted.invalid/fork", "c" * 40),
        1700,
    )
    step = next(step for step in build["steps"] if step["id"] == step_id)
    words = shlex.split(step["args"][1])
    start = words.index("/usr/local/bin/uv")
    arguments = words[start + 2 : words.index("python", start)]
    assert arguments[arguments.index("--python") + 1] == "/usr/local/bin/python3"
    assert "--no-python-downloads" in arguments
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "interpreter-proof"\nversion = "0.1"\n'
        'requires-python = ">=3.12"\n'
    )
    (tmp_path / ".python-version").write_text("pypy@3.99\n")
    trusted = str(Path(sys.executable).resolve())
    policy = arguments[
        arguments.index("--python") : arguments.index("--no-python-downloads") + 1
    ]
    policy[policy.index("--python") + 1] = trusted
    result = subprocess.run(
        [
            shutil.which("uv"),
            "run",
            "--no-sync",
            *policy,
            "python",
            "-c",
            "import sys; print(sys.executable)",
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
        env={**os.environ, "UV_PROJECT_ENVIRONMENT": str(tmp_path / "external-env")},
    )
    assert Path(result.stdout.strip()).resolve() == Path(trusted)

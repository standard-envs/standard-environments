"""Unauthorized requests and aggregate spend never reach paid runner execution."""

from contextlib import suppress
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from temporalio.exceptions import ApplicationError

from ge_core.runner_images import RunnerImageRequest
from ge_core.runner_images import RunnerImageRequest as UnsignedRequest
from ge_orchestrator.runner_image_activities import RunnerImageActivities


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


@pytest.mark.parametrize(
    "fault",
    ["unsigned", "expired", "repository", "contract", "source_commit", "authority"],
)
async def test_invalid_admission_never_inspects_registry_or_builds(monkeypatch, fault):
    """A Temporal caller cannot authorize a build by choosing public request facts."""
    from ge_core import runner_build_admission

    authorize_request = runner_build_admission.authorize_request

    key = Ed25519PrivateKey.generate()
    now = int(datetime.now(UTC).timestamp())
    request = RunnerImageRequest(
        "gcpbatch", "registry.test/ge/runner", "a" * 16, "b" * 40, "c" * 64
    )
    request = authorize_request(request, key, expires_at=now + 3600)
    if fault == "unsigned":
        request = replace(request, admission_signature="")
    elif fault == "expired":
        request = authorize_request(request, key, expires_at=now - 1)
    elif fault == "provider":
        request = replace(request, provider="local")
    else:
        request = replace(
            request,
            **{
                fault: {
                    "repository": "registry.test/ge/foreign",
                    "contract": "d" * 16,
                    "source_commit": "e" * 40,
                    "authority": "f" * 64,
                }[fault]
            },
        )
    activities = RunnerImageActivities.__new__(RunnerImageActivities)
    activities._inspect = AsyncMock(return_value=None)
    monkeypatch.setattr(
        "ge_core.runner_build_admission.admission_public_key", lambda: key.public_key()
    )
    monkeypatch.setattr(
        "ge_orchestrator.runner_image_activities.repo_root",
        lambda: __import__("pathlib").Path.cwd(),
    )
    monkeypatch.setattr(
        "ge_orchestrator.runner_image_activities.activity.info",
        lambda: SimpleNamespace(workflow_id=request.workflow_id),
    )
    monkeypatch.setattr(
        "ge_orchestrator.runner_image_activities.get_settings",
        lambda: SimpleNamespace(
            gcpbatch=SimpleNamespace(runner_image=request.repository + ":configured")
        ),
    )
    with pytest.raises(ApplicationError, match="admission"):
        await activities.prepare(request)
    activities._inspect.assert_not_awaited()


async def test_unsigned_temporal_request_refuses_before_registry(monkeypatch):
    """Public workflow facts are not authority to inspect or build a paid image."""
    from pathlib import Path

    request = UnsignedRequest(
        "gcpbatch", "registry.test/ge/runner", "a" * 16, "b" * 40, "c" * 64
    )
    activities = RunnerImageActivities.__new__(RunnerImageActivities)
    activities._lock = SimpleNamespace(acquire=AsyncMock(), release=lambda: None)
    activities._inspect = AsyncMock(side_effect=RuntimeError("registry reached"))
    monkeypatch.setattr(
        "ge_orchestrator.runner_image_activities.repo_root", lambda: Path.cwd()
    )
    monkeypatch.setattr(
        "ge_orchestrator.runner_image_activities.activity.info",
        lambda: SimpleNamespace(workflow_id=request.workflow_id),
    )
    monkeypatch.setattr(
        "ge_orchestrator.runner_image_activities.activity.heartbeat", lambda *_: None
    )
    monkeypatch.setattr(
        "ge_orchestrator.runner_image_activities.get_settings",
        lambda: SimpleNamespace(
            gcpbatch=SimpleNamespace(runner_image=request.repository + ":configured")
        ),
    )
    monkeypatch.setattr(
        "ge_orchestrator.runner_image_activities.public_key", lambda: None
    )
    monkeypatch.setattr(
        "ge_orchestrator.runner_image_activities.publication_authority",
        lambda _: request.authority,
    )
    with pytest.raises(ApplicationError, match="admission"):
        await activities.prepare(request)
    activities._inspect.assert_not_awaited()


async def test_unfinished_other_invocation_cannot_start_second_cloud_build(
    monkeypatch, tmp_path
):
    """A crashed first controller retains the one global build slot across clients."""
    from datetime import timedelta

    from test_runner_build_executor import ManagedService, no_command
    from test_runner_cloud_build import Bucket

    from ge_cli_core.harbor.pin import HarborPin
    from ge_core.config import RunnerCloudBuildSettings
    from ge_orchestrator import runner_build_executor as executor
    from ge_orchestrator.runner_build_events import BuildEvents
    from ge_orchestrator.runner_cloud_build import GoogleCloudBuild

    config = RunnerCloudBuildSettings(
        project="runner-project",
        location="us-east1",
        source_bucket="runner-source",
        toolchain_image="registry.test/toolchain@sha256:" + "1" * 64,
        service_account="build@runner-project.iam.gserviceaccount.com",
        events_subscription_prefix="runner-events",
    )
    request = RunnerImageRequest(
        "gcpbatch", "registry.test/ge/runner", "a" * 16, "b" * 40
    )
    now = datetime.now(UTC)
    info = SimpleNamespace(
        workflow_id="workflow",
        workflow_run_id="run-a",
        activity_id="prepare",
        attempt=1,
        started_time=now,
        scheduled_time=now,
        start_to_close_timeout=timedelta(minutes=30),
        schedule_to_close_timeout=timedelta(minutes=45),
    )
    monkeypatch.setattr(executor.activity, "info", lambda: info)
    monkeypatch.setattr(executor.activity, "heartbeat", lambda *_: None)
    monkeypatch.setattr(executor, "cloud_build_settings", lambda: config)
    events = BuildEvents()
    events.connection_changed(True)
    monkeypatch.setattr(executor, "build_events", events)
    monkeypatch.setattr(
        executor,
        "harbor_pin",
        lambda _: HarborPin("git", None, "https://private.invalid/fork", "c" * 40),
    )
    recipe = tmp_path / "images/batch-runner/Dockerfile"
    recipe.parent.mkdir(parents=True)
    recipe.write_bytes(
        (executor.repo_root() / "images/batch-runner/Dockerfile").read_bytes()
    )
    archive = tmp_path / "source.tar.gz"
    archive.write_bytes(b"authorized bundles")
    monkeypatch.setattr(executor, "source_archive", AsyncMock(return_value=archive))
    bucket = Bucket()

    class Service(ManagedService):
        """Use actual fenced storage methods with independent controller instances."""

        def __init__(self, crash=False):
            """Share only durable GCS state; no process-local admission lock."""
            super().__init__()
            self.bucket = bucket
            self.crash = crash

        async def load_intent(self, name):
            """Read the exact GCS generation through the production transport."""
            return await GoogleCloudBuild.load_intent(self, name)

        async def save_intent(self, name, data, generation):
            """Fence every intent and ledger write using the production transport."""
            result = await GoogleCloudBuild.save_intent(self, name, data, generation)
            if not name.endswith("admission.json"):
                self.intent = result
            return result

        async def get(self, build_id):
            """A crash leaves accepted paid execution without terminal proof."""
            if self.crash:
                raise RuntimeError("controller crashed")
            return await super().get(build_id)

    first, second = Service(crash=True), Service()
    with pytest.raises(RuntimeError, match="controller crashed"):
        await executor.remote_build(request, tmp_path, {}, no_command, client=first)
    info.workflow_run_id = "run-b"
    with suppress(ValueError, RuntimeError):
        await executor.remote_build(request, tmp_path, {}, no_command, client=second)
    assert len(first.builds) == 1
    assert second.builds == []


@pytest.mark.parametrize(
    "runtime_limit,build_limit,allowed",
    [(4500, 2, 2), (1500, 3, 1), (None, 2, 2), (1500, None, 1)],
)
async def test_rolling_allowance_counts_failures_and_reuses_exact_intent(
    runtime_limit, build_limit, allowed
):
    """Terminal failures stay charged until the rolling window expires."""
    from test_runner_cloud_build import Bucket

    from ge_core.config import RunnerCloudBuildSettings
    from ge_orchestrator.runner_build_budget import (
        LEDGER_NAME,
        claim_build_budget,
        complete_build_budget,
    )
    from ge_orchestrator.runner_cloud_build import GoogleCloudBuild

    client = GoogleCloudBuild.__new__(GoogleCloudBuild)
    client.bucket = Bucket()
    config = RunnerCloudBuildSettings(
        project="runner-project",
        location="us-east1",
        source_bucket="runner-source",
        toolchain_image="registry.test/toolchain@sha256:" + "1" * 64,
        service_account="build@runner-project.iam.gserviceaccount.com",
        max_builds_per_day=build_limit,
        max_reserved_runtime_seconds_per_day=runtime_limit,
    )
    for number in range(allowed):
        await claim_build_budget(
            client, config, "registry.test/ge/runner", str(number), now=100
        )
        await claim_build_budget(
            client, config, "registry.test/ge/runner", str(number), now=101
        )
        ledger = await client.load_intent(LEDGER_NAME)
        assert len(ledger.data["entries"]) == number + 1
        await complete_build_budget(client, str(number))
    with pytest.raises(ValueError, match="rolling runtime allowance"):
        await claim_build_budget(
            client, config, "registry.test/ge/runner", "denied", now=102
        )
    ledger = await client.load_intent(LEDGER_NAME)
    assert len(ledger.data["entries"]) == allowed
    assert (
        sum(entry["runtime_seconds"] for entry in ledger.data["entries"])
        == allowed * 1500
    )
    await claim_build_budget(
        client, config, "registry.test/ge/runner", "next-day", now=100 + 86401
    )
    ledger = await client.load_intent(LEDGER_NAME)
    assert len(ledger.data["entries"]) == 1
    assert ledger.data["active"] == "next-day"


async def test_independent_controllers_race_generation_fenced_global_slot():
    """Concurrent controllers that both read generation zero cannot both claim."""
    import asyncio
    import threading

    from test_runner_cloud_build import Blob, Bucket

    from ge_core.config import RunnerCloudBuildSettings
    from ge_orchestrator.runner_build_budget import LEDGER_NAME, claim_build_budget
    from ge_orchestrator.runner_cloud_build import GoogleCloudBuild

    barrier = threading.Barrier(2, timeout=5)
    lock = threading.Lock()

    class RacingBlob(Blob):
        """Force both production upload calls to contend for the same generation."""

        def upload_from_string(self, value, *, if_generation_match, **kwargs):
            """Storage atomically compares the generation even across worker threads."""
            if if_generation_match == 0:
                barrier.wait()
            with lock:
                return super().upload_from_string(
                    value, if_generation_match=if_generation_match, **kwargs
                )

    class RacingBucket(Bucket):
        """Return independent blob objects sharing one durable storage namespace."""

        def blob(self, name, generation=None):
            """Use the production-shaped CAS transport with a real thread barrier."""
            return RacingBlob(self, name, generation)

    bucket = RacingBucket()
    clients = [GoogleCloudBuild.__new__(GoogleCloudBuild) for _ in range(2)]
    for client in clients:
        client.bucket = bucket
    config = RunnerCloudBuildSettings(
        project="runner-project",
        location="us-east1",
        source_bucket="runner-source",
        toolchain_image="registry.test/toolchain@sha256:" + "1" * 64,
        service_account="build@runner-project.iam.gserviceaccount.com",
    )
    results = await asyncio.gather(
        *(
            claim_build_budget(
                client, config, "registry.test/ge/runner", str(index), now=100
            )
            for index, client in enumerate(clients)
        ),
        return_exceptions=True,
    )
    assert sum(result is None for result in results) == 1
    assert sum(isinstance(result, RuntimeError) for result in results) == 1
    assert not any(isinstance(result, ValueError) for result in results)
    ledger = await clients[0].load_intent(LEDGER_NAME)
    assert len(ledger.data["entries"]) == 1
    assert ledger.generation == 1
    assert len([call for call in bucket.calls if call[0] == "upload"]) == 1


@pytest.mark.parametrize(
    "field,value",
    [
        ("max_builds_per_day", 0),
        ("max_builds_per_day", float("inf")),
        ("max_reserved_runtime_seconds_per_day", 0),
        ("max_reserved_runtime_seconds_per_day", float("inf")),
    ],
)
def test_build_allowances_require_finite_positive_limits(field, value):
    """Explicit daily limits must be finite and positive."""
    from ge_core.config import RunnerCloudBuildSettings

    with pytest.raises(ValueError):
        RunnerCloudBuildSettings(
            project="runner-project",
            location="us-east1",
            source_bucket="runner-source",
            toolchain_image="registry.test/toolchain@sha256:" + "1" * 64,
            service_account="build@runner-project.iam.gserviceaccount.com",
            **{field: value},
        )


@pytest.mark.parametrize(
    "status",
    [
        "SUCCESS",
        "FAILURE",
        "WORKING",
        "UNKNOWN",
        "wrong_id",
        "wrong_project",
        "wrong_location",
        "wrong_config",
        "intent_changed",
        "ledger_changed",
    ],
)
@pytest.mark.parametrize(
    "acknowledgement", ["accepted", "lost", "empty", "foreign", "multiple"]
)
async def test_stopped_controller_slot_recovers_only_exact_provider_terminal_proof(
    status,
    acknowledgement,
):
    """A different invocation may recover only the exact finished accepted build."""
    import copy

    from test_runner_cloud_build import Bucket

    from ge_core.config import RunnerCloudBuildSettings
    from ge_orchestrator.runner_build_budget import LEDGER_NAME, claim_build_budget
    from ge_orchestrator.runner_cloud_build import GoogleCloudBuild

    config = RunnerCloudBuildSettings(
        project="runner-project",
        location="us-east1",
        source_bucket="runner-source",
        toolchain_image="registry.test/toolchain@sha256:" + "1" * 64,
        service_account="build@runner-project.iam.gserviceaccount.com",
    )
    client = GoogleCloudBuild.__new__(GoogleCloudBuild)
    client.bucket = Bucket()
    invocation = "a" * 32
    expected = {
        "source": {
            "storageSource": {
                "bucket": config.source_bucket,
                "object": "source",
                "generation": "1",
            }
        },
        "images": ["registry.test/ge/runner:toolchain"],
        "serviceAccount": (
            f"projects/{config.project}/serviceAccounts/{config.service_account}"
        ),
        "tags": ["ge-runner-" + invocation + "-1"],
        "timeout": "1500s",
        "queueTtl": "120s",
        "options": {"logging": "CLOUD_LOGGING_ONLY"},
        "steps": [{"name": config.toolchain_image, "args": ["deployed configuration"]}],
    }
    await claim_build_budget(
        client, config, "registry.test/ge/runner", invocation + "/1", now=100
    )
    await client.save_intent(
        f"runner-builds/{invocation}/intent.json",
        {
            "phase": "accepted" if acknowledgement == "accepted" else "submitting",
            "project": config.project,
            "location": config.location,
            **({"build_id": "accepted-id"} if acknowledgement == "accepted" else {}),
            "sequence": 1,
            "tag": expected["tags"][0],
            "config": expected,
        },
        0,
    )
    provider = {
        **copy.deepcopy(expected),
        "id": "accepted-id",
        "name": (
            f"projects/{config.project}/locations/{config.location}/builds/accepted-id"
        ),
        "projectId": config.project,
        "status": status,
    }
    if status.startswith("wrong_"):
        provider["status"] = "SUCCESS"
        if status == "wrong_id":
            provider["id"] = "foreign-id"
        elif status == "wrong_project":
            provider["projectId"] = "foreign-project"
        elif status == "wrong_location":
            provider["name"] = provider["name"].replace("us-east1", "us-west1")
        else:
            provider["steps"][0]["args"] = ["changed config"]
    if status in {"intent_changed", "ledger_changed"}:
        provider["status"] = "SUCCESS"

        async def changed_checkpoint(_):
            """A concurrent durable owner change invalidates terminal reconciliation."""
            if status == "intent_changed":
                name = f"runner-builds/{invocation}/intent.json"
                current = await client.load_intent(name)
                await client.save_intent(
                    name, {**current.data, "owner_update": True}, current.generation
                )
            else:
                current = await client.load_intent(LEDGER_NAME)
                await client.save_intent(
                    LEDGER_NAME,
                    {**current.data, "active": "f" * 32 + "/1"},
                    current.generation,
                )
            return provider

        client.get = AsyncMock(side_effect=changed_checkpoint)
    else:
        client.get = AsyncMock(return_value=provider)
    recovered = acknowledgement in {"accepted", "lost"}
    candidates = [{**copy.deepcopy(expected), "id": "accepted-id"}]
    if acknowledgement == "empty":
        candidates = []
    elif acknowledgement == "foreign":
        candidates[0]["source"] = {"foreign": True}
    elif acknowledgement == "multiple":
        candidates.append({**copy.deepcopy(expected), "id": "second-id"})
    client.find = AsyncMock(return_value=candidates)
    if status in ("SUCCESS", "FAILURE") and recovered:
        await claim_build_budget(
            client, config, "registry.test/ge/runner", "b" * 32 + "/1", now=2000
        )
        ledger = await client.load_intent(LEDGER_NAME)
        assert ledger.data["active"] == "b" * 32 + "/1"
        assert len(ledger.data["entries"]) == 2
        assert ledger.data["entries"][0]["runtime_seconds"] == 1500
    else:
        with pytest.raises(RuntimeError, match="global slot"):
            await claim_build_budget(
                client, config, "registry.test/ge/runner", "b" * 32 + "/1", now=2000
            )
        ledger = await client.load_intent(LEDGER_NAME)
        assert ledger.data["active"] == (
            "f" * 32 + "/1"
            if status == "ledger_changed" and recovered
            else invocation + "/1"
        )
        assert len(ledger.data["entries"]) == 1
    if recovered:
        client.get.assert_awaited_once_with("accepted-id")
    else:
        client.get.assert_not_awaited()


@pytest.mark.parametrize("daily_limits", [False, True])
async def test_distinct_builds_follow_optional_aggregate_allowance(
    monkeypatch, tmp_path, daily_limits
):
    """Defaults allow a fourth build; configured daily limits still refuse it."""
    from datetime import timedelta

    from test_runner_build_executor import ManagedService, no_command

    from ge_cli_core.harbor.pin import HarborPin
    from ge_core.config import RunnerCloudBuildSettings
    from ge_orchestrator import runner_build_executor as executor
    from ge_orchestrator.runner_build_events import BuildEvents

    config = RunnerCloudBuildSettings(
        project="runner-project",
        location="us-east1",
        source_bucket="runner-source",
        toolchain_image="registry.test/toolchain@sha256:" + "1" * 64,
        service_account="build@runner-project.iam.gserviceaccount.com",
        events_subscription_prefix="runner-events",
        **(
            {"max_builds_per_day": 3, "max_reserved_runtime_seconds_per_day": 4500}
            if daily_limits
            else {}
        ),
    )
    request = RunnerImageRequest(
        "gcpbatch", "registry.test/ge/runner", "a" * 16, "b" * 40
    )
    now = datetime.now(UTC)
    info = SimpleNamespace(
        workflow_id="workflow",
        workflow_run_id="run-0",
        activity_id="prepare",
        attempt=1,
        started_time=now,
        scheduled_time=now,
        start_to_close_timeout=timedelta(minutes=30),
        schedule_to_close_timeout=timedelta(minutes=45),
    )
    monkeypatch.setattr(executor.activity, "info", lambda: info)
    monkeypatch.setattr(executor.activity, "heartbeat", lambda *_: None)
    monkeypatch.setattr(executor, "cloud_build_settings", lambda: config)
    events = BuildEvents()
    events.connection_changed(True)
    monkeypatch.setattr(executor, "build_events", events)
    monkeypatch.setattr(
        executor,
        "harbor_pin",
        lambda _: HarborPin("git", None, "https://private.invalid/fork", "c" * 40),
    )
    recipe = tmp_path / "images/batch-runner/Dockerfile"
    recipe.parent.mkdir(parents=True)
    recipe.write_bytes(
        (executor.repo_root() / "images/batch-runner/Dockerfile").read_bytes()
    )
    archive = tmp_path / "source.tar.gz"
    archive.write_bytes(b"authorized bundles")
    monkeypatch.setattr(executor, "source_archive", AsyncMock(return_value=archive))
    client = ManagedService()
    for index in range(4):
        info.workflow_run_id = "run-" + str(index)
        client.intent = None
        if daily_limits and index == 3:
            with pytest.raises(ValueError, match="rolling runtime allowance"):
                await executor.remote_build(
                    request, tmp_path, {}, no_command, client=client
                )
        else:
            await executor.remote_build(
                request, tmp_path, {}, no_command, client=client
            )
    expected = 3 if daily_limits else 4
    assert len(client.builds) == expected
    assert len(client.archives) == expected
    assert len(client.ledger.data["entries"]) == expected


async def test_direct_cloud_helper_rejects_unsigned_before_cloud_configuration(
    monkeypatch, tmp_path
):
    """The internal cloud boundary cannot bypass the activity admission check."""
    from unittest.mock import Mock

    from ge_orchestrator import runner_build_executor as executor

    config = Mock(side_effect=RuntimeError("cloud configuration reached"))
    monkeypatch.setattr(executor, "cloud_build_settings", config)
    request = UnsignedRequest("gcpbatch", "registry.test/ge/runner", "a" * 16, "b" * 40)
    with pytest.raises(ValueError, match="admission"):
        await executor.remote_build(request, tmp_path, {}, AsyncMock(), client=object())
    config.assert_not_called()


async def test_expired_while_waiting_for_local_slot_refuses_registry(monkeypatch):
    """Initial authentication cannot authorize work after a serialized slot wait."""
    from pathlib import Path

    from ge_core import runner_build_admission as admission

    request = RunnerImageRequest(
        "gcpbatch", "registry.test/ge/runner", "a" * 16, "b" * 40
    )
    activities = RunnerImageActivities.__new__(RunnerImageActivities)
    activities._lock = SimpleNamespace(release=lambda: None)
    activities._inspect = AsyncMock(side_effect=RuntimeError("registry reached"))

    async def waited():
        """Advance only the admission clock past the request's signed expiration."""
        monkeypatch.setattr(
            admission,
            "time",
            SimpleNamespace(time=lambda: request.admission_expires_at),
        )

    activities._acquire = waited
    monkeypatch.setattr(
        "ge_orchestrator.runner_image_activities.public_key", lambda: None
    )
    monkeypatch.setattr(
        "ge_orchestrator.runner_image_activities.publication_authority",
        lambda _: request.authority,
    )
    monkeypatch.setattr(
        "ge_orchestrator.runner_image_activities.repo_root", lambda: Path.cwd()
    )
    monkeypatch.setattr(
        "ge_orchestrator.runner_image_activities.activity.info",
        lambda: SimpleNamespace(workflow_id=request.workflow_id),
    )
    monkeypatch.setattr(
        "ge_orchestrator.runner_image_activities.get_settings",
        lambda: SimpleNamespace(
            gcpbatch=SimpleNamespace(runner_image=request.repository + ":configured")
        ),
    )
    with pytest.raises(ApplicationError, match="expired"):
        await activities.prepare(request)
    activities._inspect.assert_not_awaited()

"""Worker admission checks real files without allocating credentials or jobs."""

from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from ge_core.bundle import bundle_path
from ge_core.harbor.batch_evidence import strict_tree_digest
from ge_core.harbor.custom_agents import (
    custom_agent_binding,
    custom_agent_source_sha256,
)
from ge_core.harbor.harness_registry import (
    HarnessRegistryView,
    discover_harness_registry,
)
from ge_core.harbor.native_admission import NATIVE_RECEIPT_KEY, freeze_native_agents
from ge_core.harbor.native_launch import (
    NativeLaunchEvidence,
    NativeLaunchProfile,
    NativeLaunchRecord,
    NativeLaunchRefused,
    NativeLaunchRegistry,
)
from ge_core.ports.gateway_route import GatewayProtocol
from ge_worker.native_launch import needs_native_validation, prepare_native_launch

MODEL = "openrouter/test-model"
DIGEST = "sha256:" + "a" * 64
IMAGE = "sha256:" + "b" * 64
NOW = datetime.now(UTC)


@pytest.fixture(scope="module")
def gateway():
    original = HarnessRegistryView.from_snapshot(discover_harness_registry())
    return replace(
        original,
        rows=tuple(
            replace(row, gateway_smoke_proven=True, gateway_smoke_model=MODEL)
            for row in original.rows
        ),
    )


@pytest.fixture
def launch(tmp_path, gateway):
    root = bundle_path(tmp_path, DIGEST)
    root.mkdir()
    (root / "task.toml").write_text(f'[environment]\ndocker_image = "{IMAGE}"\n')
    (root / "instruction.md").write_text("Do the task.")
    binding = custom_agent_binding("archipelago-loop")
    profile = NativeLaunchProfile(
        harness=binding.name,
        task_digest=DIGEST,
        task_tree_digest=strict_tree_digest(root),
        images=(("main", IMAGE),),
        adapter_sha256=custom_agent_source_sha256(binding),
        upstream_revision=binding.upstream_revision,
        model=MODEL,
        model_api_operation=binding.model_api_operation,
        environment="docker",
    )
    registry = NativeLaunchRegistry(
        records=(
            NativeLaunchRecord(
                profile=profile,
                evidence=NativeLaunchEvidence(
                    profile_id=profile.profile_id,
                    trial_id="fixture-only",
                    trial_result_digest="sha256:" + "c" * 64,
                    recorded_at=NOW - timedelta(minutes=1),
                    expires_at=NOW + timedelta(hours=1),
                ),
            ),
        )
    )
    config = freeze_native_agents(
        {
            "agents": [{"name": binding.name, "model_name": MODEL}],
            "tasks": [{"path": str(root)}],
        },
        (profile,),
    )
    return (
        root,
        config,
        dict(
            bundle_root=tmp_path,
            environment="docker",
            registry=registry,
            gateway_registry=gateway,
            gateway_model=MODEL,
            gateway_protocol=GatewayProtocol.OPENAI_COMPATIBLE.value,
            now=NOW,
        ),
    )


def test_valid_launch_strips_only_execution_copy_of_receipt(launch):
    _, config, kwargs = launch
    before = deepcopy(config)
    assert needs_native_validation(config)
    rendered = prepare_native_launch(config, **kwargs)
    assert config == before
    assert rendered == {k: v for k, v in config.items() if k != NATIVE_RECEIPT_KEY}


@pytest.mark.parametrize("changed", ["instruction.md", "task.toml", "new-file"])
def test_cached_directory_name_does_not_attest_unchanged_contents(launch, changed):
    root, config, kwargs = launch
    (root / changed).write_text("changed")
    with pytest.raises(NativeLaunchRefused, match="task tree"):
        prepare_native_launch(config, **kwargs)


@pytest.mark.parametrize(
    "change",
    [
        {"environment": "gcpbatch"},
        {"gateway_model": None},
        {"gateway_model": "openrouter/other"},
        {"gateway_protocol": "anthropic"},
        {"registry": NativeLaunchRegistry()},
        {"now": NOW + timedelta(days=1)},
    ],
)
def test_runtime_route_and_original_evidence_are_required(launch, change):
    _, config, kwargs = launch
    with pytest.raises(NativeLaunchRefused):
        prepare_native_launch(config, **(kwargs | change))


@pytest.mark.parametrize(
    "mutation", ["receipt", "extra-task", "datasets", "outside", "renamed"]
)
def test_config_cannot_escape_the_frozen_task_or_receipt(launch, mutation):
    root, config, kwargs = launch
    if mutation == "receipt":
        del config[NATIVE_RECEIPT_KEY]
    elif mutation == "extra-task":
        config["tasks"].append({"path": str(root)})
    elif mutation == "datasets":
        config["datasets"] = [{"path": str(root)}]
    elif mutation == "outside":
        config["tasks"][0]["path"] = str(root / "nested")
    else:
        del config[NATIVE_RECEIPT_KEY]
        config["agents"][0]["name"] = "nop"
    assert needs_native_validation(config)
    with pytest.raises(NativeLaunchRefused):
        prepare_native_launch(config, **kwargs)


def test_builtin_jobs_need_no_native_registry():
    assert not needs_native_validation({"agents": [{"name": "codex"}]})


def test_task_executable_mode_is_part_of_retained_tree(launch):
    root, config, kwargs = launch
    (root / "instruction.md").chmod(0o755)
    with pytest.raises(NativeLaunchRefused, match="task tree"):
        prepare_native_launch(config, **kwargs)


def test_task_symlink_is_not_followed(launch):
    root, config, kwargs = launch
    (root / "linked").symlink_to(root / "instruction.md")
    with pytest.raises(NativeLaunchRefused, match="regular file"):
        prepare_native_launch(config, **kwargs)


def test_environment_override_cannot_force_rebuilding_a_qualified_image(launch):
    _, config, kwargs = launch
    config["environment"] = {"force_build": True}
    with pytest.raises(NativeLaunchRefused, match="unchanged stored task"):
        prepare_native_launch(config, **kwargs)


@pytest.mark.anyio
async def test_worker_loads_operator_registry_and_strips_only_execution_receipt(
    launch, monkeypatch
):
    from types import SimpleNamespace

    from ge_worker import service as module
    from ge_worker.service import JobService
    from ge_worker.settings import WorkerSettings

    root, config, kwargs = launch
    directory = root.parent / "registry"
    directory.mkdir()
    (directory / "native-launches.json").write_text(
        kwargs["registry"].model_dump_json()
    )
    seen = []

    def refresh(path, **options):
        seen.append(path)
        return SimpleNamespace(view=lambda: kwargs["gateway_registry"])

    monkeypatch.setattr(module, "refresh_harness_registry", refresh)
    settings = SimpleNamespace(
        bundle_root=root.parent,
        data_dir=root.parent,
        registry=SimpleNamespace(smoke_proof_seed=None),
    )
    worker = JobService(
        None, SimpleNamespace(settings=settings, runners={}), WorkerSettings()
    )
    job = SimpleNamespace(
        harbor_job_config=config,
        environment="docker",
        environment_kwargs={},
        litellm_key=None,
        credentials=[],
        gateway_route=SimpleNamespace(
            model=MODEL, protocol=GatewayProtocol.OPENAI_COMPATIBLE.value
        ),
    )
    output = await worker._native_execution_config(job)
    assert output["agents"] == config["agents"]
    assert NATIVE_RECEIPT_KEY not in output
    assert NATIVE_RECEIPT_KEY in config
    assert seen == [directory / "harnesses.json"]


@pytest.mark.anyio
async def test_builtin_execution_does_not_load_or_rewrite_native_state():
    from types import SimpleNamespace

    from ge_worker.service import JobService
    from ge_worker.settings import WorkerSettings

    # No settings, gateway or credential attributes are needed on this path.
    worker = JobService(None, SimpleNamespace(runners={}), WorkerSettings())
    config = {"agents": [{"name": "codex"}]}
    assert (
        await worker._native_execution_config(SimpleNamespace(harbor_job_config=config))
        is config
    )


@pytest.mark.anyio
async def test_claim_refuses_unqualified_native_and_discards_grading_retry_wrapper(
    launch, monkeypatch
):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from uuid import uuid4

    from ge_core.models.credential import CredentialRole
    from ge_core.ports.runner import RunStatus
    from ge_worker import service as module
    from ge_worker.service import JobService
    from ge_worker.settings import WorkerSettings

    root, config, kwargs = launch
    job = SimpleNamespace(
        job_id=uuid4(),
        kind="harbor_run",
        environment="docker",
        cancel_requested_at=None,
        harbor_job_config=config,
        environment_kwargs={},
        gateway_route=None,
        credentials=[SimpleNamespace(role=CredentialRole.AGENT, credential_id=uuid4())],
        submitted_by="fixture-user",
        retry_of_trial_id=uuid4(),
        litellm_key=None,
        attempts=1,
        max_attempts=3,
        lease_token=uuid4(),
    )
    services = SimpleNamespace(
        settings=SimpleNamespace(
            bundle_root=root.parent,
            data_dir=root.parent,
        ),
        runners={},
        storage=object(),
        secrets=object(),
    )
    worker = JobService(None, services, WorkerSettings())
    wrapper = root.parent.parent / "regrade-sources" / str(job.job_id)
    wrapper.mkdir(parents=True)
    session = SimpleNamespace(
        scalar=AsyncMock(return_value=job),
        get=AsyncMock(return_value=SimpleNamespace(is_active=True)),
        refresh=AsyncMock(),
        flush=AsyncMock(),
    )
    monkeypatch.setattr(module, "prepare_task_job", AsyncMock())
    monkeypatch.setattr(module, "prepare_grading_retry", AsyncMock())
    credentials = AsyncMock(
        side_effect=AssertionError("credentials accessed before native admission")
    )
    monkeypatch.setattr(module, "resolve_job_credentials", credentials)
    nack = AsyncMock()
    monkeypatch.setattr(worker, "_nack", nack)
    gateway = AsyncMock(
        side_effect=AssertionError("gateway activated before native admission")
    )
    monkeypatch.setattr(worker, "_gateway_runtime", gateway)
    assert (
        await worker.claim_and_launch(session, claimed_job=job, check_ready=False)
        is job
    )
    credentials.assert_not_awaited()
    gateway.assert_not_awaited()
    nack.assert_not_awaited()
    assert job.status is RunStatus.FAILED
    assert job.failure_reason == "native_launch_invalid"
    assert job.failure_retryable is False
    assert job.attempts == 0
    assert job.lease_token is None
    assert not wrapper.exists()

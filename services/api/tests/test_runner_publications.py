"""Registry compatibility cannot substitute for a trusted build receipt."""

from dataclasses import asdict
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from runner_receipt_support import (
    raw_record_signal,
    receipt_client,
    retained_history,
    workerless_handle,
)
from temporalio.api.common.v1 import Payload
from temporalio.converter import DataConverter

from ge_api.services.temporal_control import TemporalDatasetWorkflowClient
from ge_core.config import Settings, TemporalSettings
from ge_core.runner_images import RunnerImagePublication, RunnerImageRequest
from ge_core.runner_publications import publication_authority, sign_publication


@pytest.mark.parametrize("remote", [False, True])
async def test_runner_requests_share_production_without_routing_local_jobs(
    signing_authority, monkeypatch, remote
):
    """Build requests, exact results and retained receipts use one selected server."""
    from temporalio.client import WorkflowExecutionStatus

    from ge_api.services import temporal_control

    settings = Settings(
        _env_file=None,
        runner_publication={
            "temporal": {"endpoint": "ge-temporal:7233", "namespace": "ge-dev"}
        }
        if remote
        else {},
    )
    request = RunnerImageRequest(
        "gcpbatch",
        "registry.test/ge/runner",
        "a" * 16,
        "b" * 40,
        publication_authority(signing_authority.public_key()),
    )
    digest = request.repository + "@sha256:" + "c" * 64
    receipt = asdict(sign_publication(request, digest, signing_authority))
    handle = workerless_handle(
        await retained_history(receipt),
        result=AsyncMock(return_value=receipt),
        describe=AsyncMock(
            return_value=SimpleNamespace(status=WorkflowExecutionStatus.COMPLETED)
        ),
        result_run_id="exact-run",
    )
    connections = []

    async def connect(selected, *, lazy):
        """Record the actual connection chosen by the lazy control client."""
        connections.append(selected)
        return SimpleNamespace(
            service_client=SimpleNamespace(check_health=AsyncMock(return_value=True)),
            start_workflow=AsyncMock(return_value=handle),
            get_workflow_handle=lambda *args, **kwargs: handle,
            data_converter=DataConverter.default,
        )

    monkeypatch.setattr(temporal_control, "_CLIENTS", {})
    monkeypatch.setattr("ge_api.temporal_client.connect_temporal", connect)
    runner = SimpleNamespace(publication_verifier=None)
    services = SimpleNamespace(settings=settings, runner=runner, runners={})
    temporal_control.configure_runner_publications(services)
    control = runner.publication_verifier.__self__
    started = await control.start_runner_image(request)
    assert started.run_id == "exact-run"
    assert (
        await control.runner_image_result(started.workflow_id, started.run_id) == digest
    )
    assert await runner.publication_verifier(
        request.provider, request.repository, request.contract, digest
    )
    expected = settings.runner_publication.temporal if remote else settings.temporal
    assert connections == [expected]
    local = temporal_control.dataset_workflow_client(settings.temporal)
    await local.start_images("fixture")
    assert connections[-1] == settings.temporal
    assert settings.temporal.endpoint == "localhost:7233"
    assert settings.temporal.namespace == "default"


@pytest.fixture(autouse=True)
def signing_authority(monkeypatch):
    """Runtime trusts a fixture authority unavailable to a namespace attacker."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    key = Ed25519PrivateKey.generate()
    for target in (
        "ge_api.services.temporal_control.public_key",
        "ge_api.temporal_client.public_key",
    ):
        monkeypatch.setattr(target, lambda: key.public_key())
    return key


@pytest.mark.parametrize(
    "change",
    [
        "none",
        "legacy",
        "provider",
        "contract",
        "repository",
        "digest",
        "source_commit",
        "authority",
        "signature",
        "version",
    ],
)
async def test_registry_adoption_requires_the_exact_trusted_receipt(
    change: str,
    signing_authority,
) -> None:
    """Even a genuine receipt cannot authenticate a different image or build scope."""
    request = RunnerImageRequest(
        "gcpbatch",
        "registry.test/ge/runner",
        "a" * 16,
        "b" * 40,
        publication_authority(signing_authority.public_key()),
    )
    digest = request.repository + "@sha256:" + "c" * 64
    receipt = asdict(sign_publication(request, digest, signing_authority))
    if change == "legacy":
        receipt = digest
    elif change == "digest":
        receipt["digest"] = request.repository + "@sha256:" + "d" * 64
    elif change == "signature":
        receipt["signature"] = ""
    elif change == "version":
        receipt["version"] = 1
    elif change != "none":
        receipt["request"][change] = {
            "provider": "awsbatch",
            "contract": "e" * 16,
            "repository": "other.test/ge/runner",
            "source_commit": "e" * 40,
            "authority": "f" * 64,
        }[change]
    handle = workerless_handle(await retained_history(receipt))
    called = []

    def get_handle(workflow_id: str):
        """Only the configured trusted publication workflow is consulted."""
        called.append(workflow_id)
        return handle

    client = receipt_client(get_handle)
    assert await client.trusted_runner_publication(
        request.provider, request.repository, request.contract, digest
    ) is (change == "none")
    assert called == [request.publication_workflow_id]
    handle.query.assert_not_awaited()


async def test_modified_recipe_receipt_is_refused_after_the_source_reverts(
    tmp_path, signing_authority, monkeypatch
):
    """A signed changed-recipe image cannot authorize adoption after a source revert."""
    from ge_core import runner_contract

    files = {
        "pyproject.toml": '[tool.uv.workspace]\nmembers = ["packages/*"]\n',
        "packages/ge-core/pyproject.toml": (
            '[project]\nname="ge-core"\nversion="0.1"\n'
            '[build-system]\nrequires=["hatchling==1.32.0"]\n'
            'build-backend="hatchling.build"\n'
            '[tool.hatch.build.hooks.custom]\npath="hatch_build.py"\n'
        ),
        "packages/ge-core/hatch_build.py": "HOOK = 'reviewed'\n",
        "images/batch-runner/Dockerfile": (
            "FROM runner-base AS gcpbatch\nRUN echo runner\n"
            "FROM catalog-base AS catalogsync\nRUN echo catalog\n"
        ),
        "scripts/build_batch_runner_image.py": (
            "from ge_core.runner_code import stage\nstage()\n"
        ),
        "packages/ge-core/src/ge_core/__init__.py": "REGISTRY = 'runner'\n",
        "packages/ge-core/src/ge_core/runner_code.py": (
            "from .recipe_helper import COMMAND\ndef stage():\n    return COMMAND\n"
        ),
        "packages/ge-core/src/ge_core/recipe_helper.py": "COMMAND = 'reviewed'\n",
    }
    for name, content in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    monkeypatch.setattr(runner_contract, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(runner_contract, "harbor_commit_ingredient", lambda: "a" * 40)
    monkeypatch.setattr(runner_contract, "requirements_ingredient", lambda: "b" * 16)
    monkeypatch.setattr(runner_contract, "bootstrap_ingredient", lambda: "c" * 16)
    recipe_source = tmp_path / "scripts/build_batch_runner_image.py"
    original = recipe_source.read_text(encoding="utf-8")
    clean_contract = runner_contract.runner_contract_digest()
    assert clean_contract is not None

    recipe_source.write_text(
        original + "\nALTERED_IMAGE_BUILD = True\n", encoding="utf-8"
    )
    modified_contract = runner_contract.runner_contract_digest()
    assert modified_contract is not None and modified_contract != clean_contract
    request = RunnerImageRequest(
        "gcpbatch",
        "registry.test/ge/runner",
        modified_contract,
        "d" * 40,
        publication_authority(signing_authority.public_key()),
    )
    digest = request.repository + "@sha256:" + "e" * 64
    receipt = asdict(sign_publication(request, digest, signing_authority))
    events = await retained_history(receipt)
    client = receipt_client(lambda _workflow_id: workerless_handle(events))
    assert await client.trusted_runner_publication(
        request.provider, request.repository, modified_contract, digest
    )

    recipe_source.write_text(original, encoding="utf-8")
    reverted_contract = runner_contract.runner_contract_digest()
    assert reverted_contract == clean_contract
    assert not await client.trusted_runner_publication(
        request.provider, request.repository, reverted_contract, digest
    )


async def test_a_receipt_reads_with_no_worker_on_its_queue(signing_authority):
    """A launch verifies from retained history, so a missing worker cannot hold it."""
    request = RunnerImageRequest(
        "gcpbatch",
        "registry.test/ge/runner",
        "a" * 16,
        "b" * 40,
        publication_authority(signing_authority.public_key()),
    )
    digest = request.repository + "@sha256:" + "c" * 64
    receipt = asdict(sign_publication(request, digest, signing_authority))
    handle = workerless_handle(await retained_history(receipt))
    client = receipt_client(lambda *args, **kwargs: handle)
    assert await client.trusted_runner_publication(
        request.provider, request.repository, request.contract, digest
    )


async def test_history_replays_record_signals_like_the_workflow(signing_authority):
    """The newest matching record wins; foreign or malformed ones change nothing."""
    authority = publication_authority(signing_authority.public_key())
    request = RunnerImageRequest(
        "gcpbatch", "registry.test/ge/runner", "a" * 16, "b" * 40, authority
    )
    foreign = RunnerImageRequest(
        "gcpbatch", "registry.test/ge/runner", "e" * 16, "b" * 40, authority
    )
    old = request.repository + "@sha256:" + "c" * 64
    new = request.repository + "@sha256:" + "d" * 64
    events = await retained_history(
        asdict(sign_publication(request, old, signing_authority)),
        asdict(sign_publication(request, new, signing_authority)),
        asdict(sign_publication(foreign, old, signing_authority)),
        "not a receipt",
    )
    client = receipt_client(lambda *args, **kwargs: workerless_handle(events))
    trusted = client.trusted_runner_publication
    assert await trusted(request.provider, request.repository, request.contract, new)
    assert not await trusted(
        request.provider, request.repository, request.contract, old
    )


@pytest.mark.parametrize(
    "payload",
    [
        Payload(metadata={"encoding": b"binary/weird"}, data=b"x"),
        Payload(metadata={"encoding": b"json/plain"}, data=b"{not json"),
        Payload(
            metadata={"encoding": b"json/plain"},
            data=b'{"request": 1, "digest": 2, "version": "x", "signature": 3}',
        ),
    ],
    ids=["unknown-encoding", "not-json", "wrong-field-types"],
)
async def test_a_signal_that_cannot_decode_leaves_the_receipt(
    signing_authority, payload
):
    """A malformed signal from a namespace client cannot stop a receipt read."""
    request = RunnerImageRequest(
        "gcpbatch",
        "registry.test/ge/runner",
        "a" * 16,
        "b" * 40,
        publication_authority(signing_authority.public_key()),
    )
    digest = request.repository + "@sha256:" + "c" * 64
    receipt = asdict(sign_publication(request, digest, signing_authority))
    events = [*await retained_history(receipt), raw_record_signal(payload)]
    client = receipt_client(lambda *args, **kwargs: workerless_handle(events))
    assert await client.trusted_runner_publication(
        request.provider, request.repository, request.contract, digest
    )


@pytest.mark.parametrize("path", ["history", "completed"])
async def test_unsigned_namespace_results_cannot_authenticate_publications(
    path, signing_authority
):
    """A namespace client can write receipt-shaped data but cannot sign it."""
    from temporalio.client import WorkflowExecutionStatus

    request = RunnerImageRequest(
        "gcpbatch",
        "registry.test/ge/runner",
        "a" * 16,
        "b" * 40,
        publication_authority(signing_authority.public_key()),
    )
    digest = request.repository + "@sha256:" + "c" * 64
    forged = asdict(RunnerImagePublication(request, digest))
    handle = workerless_handle(
        await retained_history(forged),
        result=AsyncMock(return_value=forged),
        describe=AsyncMock(
            return_value=SimpleNamespace(status=WorkflowExecutionStatus.COMPLETED)
        ),
    )
    client = receipt_client(lambda *args, **kwargs: handle)
    if path == "history":
        assert not await client.trusted_runner_publication(
            request.provider, request.repository, request.contract, digest
        )
    else:
        with pytest.raises(ValueError, match="authenticated|configuration"):
            await client.runner_image_result(request.workflow_id, "run")


@pytest.mark.parametrize(
    "change", ["none", "unsigned", "authority", "digest", "source_commit", "version"]
)
async def test_completed_workflow_results_need_a_valid_signature(
    signing_authority, change
):
    """Completed history cannot bypass the public trust used for queried receipts."""
    from temporalio.client import WorkflowExecutionStatus

    request = RunnerImageRequest(
        "gcpbatch",
        "registry.test/ge/runner",
        "a" * 16,
        "b" * 40,
        publication_authority(signing_authority.public_key()),
    )
    digest = request.repository + "@sha256:" + "c" * 64
    receipt = asdict(sign_publication(request, digest, signing_authority))
    if change == "unsigned":
        receipt["signature"] = ""
    elif change == "authority":
        receipt["request"]["authority"] = "f" * 64
    elif change == "digest":
        receipt["digest"] = request.repository + "@sha256:" + "d" * 64
    elif change == "source_commit":
        receipt["request"]["source_commit"] = "e" * 40
    elif change == "version":
        receipt["version"] = 1
    handle = SimpleNamespace(
        result=AsyncMock(return_value=receipt),
        describe=AsyncMock(
            return_value=SimpleNamespace(status=WorkflowExecutionStatus.COMPLETED)
        ),
    )
    client = TemporalDatasetWorkflowClient(
        TemporalSettings(),
        client=SimpleNamespace(get_workflow_handle=lambda *args, **kwargs: handle),
    )
    if change == "none":
        assert await client.runner_image_result(request.workflow_id, "run") == digest
    else:
        with pytest.raises(ValueError, match="authenticated"):
            await client.runner_image_result(request.workflow_id, "run")


@pytest.mark.parametrize("path", ["start", "running_result", "publication_history"])
async def test_missing_runtime_trust_refuses_before_temporal_wait(
    signing_authority, monkeypatch, path
):
    """A running workflow cannot hide missing verification configuration."""
    from ge_core.runner_publications import RunnerPublicationConfigurationError

    def missing_key():
        """Fail independently of whether the namespace happens to be available."""
        raise RunnerPublicationConfigurationError(
            "runner publication configuration: PUBLIC_KEY_FILE is unset"
        )

    for target in (
        "ge_api.services.temporal_control.public_key",
        "ge_api.temporal_client.public_key",
    ):
        monkeypatch.setattr(target, missing_key)
    temporal = SimpleNamespace(
        start_workflow=AsyncMock(), get_workflow_handle=AsyncMock()
    )
    client = TemporalDatasetWorkflowClient(TemporalSettings(), client=temporal)
    request = RunnerImageRequest(
        "gcpbatch",
        "registry.test/ge/runner",
        "a" * 16,
        "b" * 40,
        publication_authority(signing_authority.public_key()),
    )
    with pytest.raises(RunnerPublicationConfigurationError, match="PUBLIC_KEY_FILE"):
        if path == "start":
            await client.start_runner_image(request)
        elif path == "running_result":
            await client.runner_image_result(request.workflow_id, "run")
        else:
            await client.runner_publication(
                request.provider,
                request.repository,
                request.contract,
                request.repository + "@sha256:" + "c" * 64,
            )
    temporal.start_workflow.assert_not_awaited()
    temporal.get_workflow_handle.assert_not_called()


async def test_runner_build_routes_to_signing_queue_but_receipt_storage_stays_catalog(
    signing_authority,
):
    """Build execution and retained publication storage use separate worker roles."""
    temporal = SimpleNamespace(
        start_workflow=AsyncMock(return_value=SimpleNamespace(result_run_id="run"))
    )
    settings = TemporalSettings(
        dataset_task_queue="catalog", runner_image_task_queue="trusted-runners"
    )
    client = TemporalDatasetWorkflowClient(settings, client=temporal)
    request = RunnerImageRequest(
        "gcpbatch",
        "registry.test/ge/runner",
        "a" * 16,
        "b" * 40,
        publication_authority(signing_authority.public_key()),
    )
    await client.start_runner_image(request)
    assert temporal.start_workflow.await_args.kwargs["task_queue"] == "trusted-runners"
    receipt = sign_publication(
        request, request.repository + "@sha256:" + "c" * 64, signing_authority
    )
    await client.record_runner_publication(receipt)
    assert temporal.start_workflow.await_args.kwargs["task_queue"] == "catalog"

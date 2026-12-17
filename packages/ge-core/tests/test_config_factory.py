"""Config selects the adapter, and it is the only thing that does.

If these pass, the local-to-cloud move is a settings change; if the factory
ever grows a second way to pick a backend, they are the tests that should
start failing.
"""

from __future__ import annotations

import os
from pathlib import Path
from uuid import uuid4

import pytest

from ge_core.adapters import (
    DevHeaderIdentity,
    InMemoryQueue,
    LocalFileStorage,
    LocalHarborRunner,
    NoopCostMeter,
    build_services,
)
from ge_core.adapters.factory import (
    build_cost_meter,
    build_identity_provider,
    build_job_queue,
    build_job_runner,
)
from ge_core.adapters.litellm_route_lifecycle import LiteLlmRouteLifecycle
from ge_core.config import (
    IdentityBackend,
    MeterBackend,
    MeterSettings,
    QueueBackend,
    RetiredLiteLlmGatewaySettings,
    RunnerEnvironment,
    Settings,
    StorageBackend,
)
from ge_core.ports.identity import IdentityProvider
from ge_core.ports.meter import CostMeter
from ge_core.ports.queue import JobQueue
from ge_core.ports.runner import JobRunner, JobSpec


@pytest.fixture
def hermetic(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    # Hermetic on purpose: Settings loads `.env` from the CURRENT directory,
    # so a developer checkout whose .env configures real backends (GCS
    # storage landed in .env with 5cf85f4) silently flips "the defaults" this
    # fixture exists to pin. chdir into the tmp dir so only code defaults
    # and explicit kwargs apply; GE_* process env is scrubbed for the same
    # reason.
    monkeypatch.chdir(tmp_path)
    for name in [name for name in os.environ if name.startswith("GE_")]:
        monkeypatch.delenv(name)
    return tmp_path


@pytest.fixture
def local_settings(hermetic: Path) -> Settings:
    """Exercise ordinary defaults after an explicit local opt-in."""
    return Settings(data_dir=hermetic, environment_name="local")


def test_defaults_are_fully_local(local_settings: Settings) -> None:
    """An explicit local stack can use the ordinary local backends."""
    assert local_settings.is_local
    assert local_settings.storage.backend is StorageBackend.LOCAL
    assert local_settings.identity.backend is IdentityBackend.DEV_HEADER
    assert local_settings.runner.environment is RunnerEnvironment.DOCKER
    assert local_settings.queue.backend is QueueBackend.MEMORY
    assert local_settings.meter.backend is MeterBackend.NOOP


def test_nonlocal_environment_refuses_dev_header_identity(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="dev_header identity is local-only"):
        Settings(data_dir=tmp_path, environment_name="production")


def test_unset_environment_refuses_dev_header_identity(
    hermetic: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The logging default cannot authorize development header authentication."""
    for key in list(os.environ):
        if key.casefold() == "ge_environment_name":
            monkeypatch.delenv(key, raising=False)
    with pytest.raises(ValueError, match="explicit GE_ENVIRONMENT_NAME=local"):
        Settings(data_dir=hermetic, identity={"backend": "dev_header"})


def test_explicit_local_environment_allows_dev_header_identity(
    hermetic: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The opt-in works through the same environment source as real launches."""
    monkeypatch.setenv("GE_ENVIRONMENT_NAME", "LOCAL")
    settings = Settings(data_dir=hermetic, identity={"backend": "dev_header"})
    assert settings.identity.backend is IdentityBackend.DEV_HEADER


def test_dotenv_local_environment_allows_dev_header_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dotenv GE_ENVIRONMENT_NAME=local marks the opt-in explicitly."""
    monkeypatch.delenv("GE_ENVIRONMENT_NAME", raising=False)
    dotenv = tmp_path / ".env"
    dotenv.write_text("GE_ENVIRONMENT_NAME=local\nGE_IDENTITY__BACKEND=dev_header\n")
    settings = Settings(_env_file=dotenv)
    assert settings.identity.backend is IdentityBackend.DEV_HEADER


def test_oidc_does_not_require_the_dev_environment_opt_in(hermetic: Path) -> None:
    """An OIDC stack can keep the default logging and deployment label."""
    settings = Settings(data_dir=hermetic, identity={"backend": "oidc"})
    assert settings.identity.backend is IdentityBackend.OIDC
    assert settings.deployment == "local"


def test_local_environment_can_use_remote_infrastructure(tmp_path: Path) -> None:
    settings = Settings(
        data_dir=tmp_path,
        environment_name="local",
        runner={"environment": "gke"},
    )

    assert settings.identity.backend is IdentityBackend.DEV_HEADER
    assert not settings.is_local


def test_paths_follow_data_dir(tmp_path: Path) -> None:
    settings = Settings(data_dir=tmp_path / "elsewhere")

    assert settings.storage_root == tmp_path / "elsewhere" / "blobs"
    assert settings.runner_work_dir == tmp_path / "elsewhere" / "runs"


def test_cli_homes_live_under_the_secrets_root(tmp_path: Path) -> None:
    """Per-call CLI homes hold sign-in material, so they sit with the secrets,
    never in the OS temp directory."""
    settings = Settings(data_dir=tmp_path / "elsewhere")
    assert settings.cli_home_root == tmp_path / "elsewhere" / "secrets" / "cli-homes"

    moved = Settings(data_dir=tmp_path, secrets={"root": tmp_path / "vault"})
    assert moved.cli_home_root == tmp_path / "vault" / "cli-homes"


def test_temporal_defaults_name_shared_and_dataset_task_queues(
    local_settings: Settings,
) -> None:
    assert local_settings.temporal.endpoint == "localhost:7233"
    assert local_settings.temporal.namespace == "default"
    assert local_settings.temporal.run_task_queue == "ge-runs"
    assert local_settings.temporal.dataset_task_queue == "ge-dataset-publish"


def test_temporal_environment_is_nested(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GE_TEMPORAL__ENDPOINT", "127.0.0.1:7234")
    monkeypatch.setenv("GE_TEMPORAL__NAMESPACE", "general-environments")

    settings = Settings()

    assert settings.temporal.endpoint == "127.0.0.1:7234"
    assert settings.temporal.namespace == "general-environments"


def test_factory_builds_the_local_adapters(local_settings: Settings) -> None:
    services = build_services(local_settings)

    assert isinstance(services.storage, LocalFileStorage)
    assert isinstance(services.identity, DevHeaderIdentity)
    assert isinstance(services.runner, LocalHarborRunner)
    assert isinstance(services.queue, InMemoryQueue)
    assert isinstance(services.meter, NoopCostMeter)


@pytest.mark.parametrize(
    ("mirrors", "hosts"),
    [
        ({}, []),
        (
            {
                "docker.io": "us-east1-docker.pkg.dev/project/mirror",
                "ghcr.io": "us-east1-docker.pkg.dev/project/other/",
                "quay.io": "registry.example:5000/mirror",
            },
            ["registry.example:5000", "us-east1-docker.pkg.dev"],
        ),
    ],
)
def test_factory_grants_only_configured_mirror_credentials_to_source_builds(
    hermetic: Path, mirrors: dict[str, str], hosts: list[str]
) -> None:
    """Configured mirror hosts survive trusted source-build credential scoping."""
    runner = build_job_runner(
        Settings(
            data_dir=hermetic,
            environment_name="local",
            runner={"source_image_mirrors": mirrors},
        )
    )
    assert isinstance(runner, LocalHarborRunner)
    config = runner._render_config(
        JobSpec(
            job_id=uuid4(),
            environment_kwargs={"source_build_images": {}},
            harbor_job_config={
                "environment": {
                    "kwargs": {"source_build_registry_hosts": ["untrusted.test"]}
                }
            },
        )
    )

    assert config["environment"]["kwargs"]["source_build_registry_hosts"] == hosts


def test_retired_litellm_gateways_keep_their_own_admin_keys(tmp_path: Path) -> None:
    services = build_services(
        Settings(
            data_dir=tmp_path,
            meter=MeterSettings(
                litellm_base_url="https://current-gateway.test",
                litellm_master_key="current-master",
                litellm_retired_gateways=[
                    RetiredLiteLlmGatewaySettings(
                        base_url="https://retired-gateway.test",
                        master_key="retired-master",
                        runtime_base_url="https://retired-runtime.test",
                    )
                ],
            ),
        )
    )

    lifecycle = services.gateway_route_lifecycle
    assert isinstance(lifecycle, LiteLlmRouteLifecycle)
    assert lifecycle._proxies["https://current-gateway.test"]._master_key == (
        "current-master"
    )
    assert lifecycle._proxies["https://retired-gateway.test"]._master_key == (
        "retired-master"
    )
    assert (
        lifecycle._proxies["https://retired-gateway.test"]
        .runtime("sk-retired")
        .base_url
        == "https://retired-runtime.test"
    )
    assert (
        lifecycle._proxies["https://retired-gateway.test"]._identity_token_provider
        is None
    )


def test_factory_adds_cloud_run_identity_to_configured_gateways(
    tmp_path: Path,
) -> None:
    services = build_services(
        Settings(
            data_dir=tmp_path,
            meter=MeterSettings(
                litellm_base_url="https://current-gateway.test",
                litellm_master_key="current-master",
                litellm_identity_token_audience="https://current-gateway.test",
                litellm_retired_gateways=[
                    RetiredLiteLlmGatewaySettings(
                        base_url="https://retired-gateway.test",
                        master_key="retired-master",
                        identity_token_audience="https://retired-gateway.test",
                    )
                ],
            ),
        )
    )

    lifecycle = services.gateway_route_lifecycle
    assert isinstance(lifecycle, LiteLlmRouteLifecycle)
    current = lifecycle._proxies["https://current-gateway.test"]
    retired = lifecycle._proxies["https://retired-gateway.test"]
    assert current._identity_token_provider is not None
    assert retired._identity_token_provider is not None


def test_retired_litellm_gateway_defaults_runtime_to_management_origin(
    tmp_path: Path,
) -> None:
    services = build_services(
        Settings(
            data_dir=tmp_path,
            meter=MeterSettings(
                litellm_base_url="https://current-gateway.test",
                litellm_master_key="current-master",
                litellm_retired_gateways=[
                    RetiredLiteLlmGatewaySettings(
                        base_url="https://retired-gateway.test",
                        master_key="retired-master",
                    )
                ],
            ),
        )
    )

    lifecycle = services.gateway_route_lifecycle
    assert isinstance(lifecycle, LiteLlmRouteLifecycle)
    assert (
        lifecycle._proxies["https://retired-gateway.test"]
        .runtime("sk-retired")
        .base_url
        == "https://retired-gateway.test"
    )


def test_factory_does_not_require_optional_harbor_at_startup(tmp_path: Path) -> None:
    settings = Settings(
        data_dir=tmp_path,
        runner={"harbor_bin": str(tmp_path / "not-installed" / "harbor")},
    )

    services = build_services(settings)

    assert isinstance(services.runner, LocalHarborRunner)


def test_every_adapter_satisfies_its_port(local_settings: Settings) -> None:
    services = build_services(local_settings)

    assert isinstance(services.identity, IdentityProvider)
    assert isinstance(services.runner, JobRunner)
    assert isinstance(services.queue, JobQueue)
    assert isinstance(services.meter, CostMeter)


def test_cloud_backends_fail_loudly(tmp_path: Path) -> None:
    """A selected-but-unbuilt backend must raise, never silently fall back.

    Falling back would write production data to a local disk and lose it on
    the next deploy -- the failure mode this check exists to prevent.
    """
    cases = [
        (
            Settings(data_dir=tmp_path, queue={"backend": "cloud_tasks"}),
            build_job_queue,
        ),
        (Settings(data_dir=tmp_path, meter={"backend": "litellm"}), build_cost_meter),
    ]
    for settings, build in cases:
        with pytest.raises(NotImplementedError):
            build(settings)


def test_oidc_requires_a_durable_repository(tmp_path: Path) -> None:
    settings = Settings(data_dir=tmp_path, identity={"backend": "oidc"})
    with pytest.raises(ValueError, match="durable principal repository"):
        build_identity_provider(settings)


class _FakeRepository:
    async def resolve(self, provider, subject, *, email=None):
        return None

    async def principal_for(self, user_id):
        return None


class _FakeApiKeys:
    async def authenticate(self, key):
        return None


def test_oidc_wraps_with_api_key_auth_when_a_key_authenticator_is_supplied(
    tmp_path: Path,
) -> None:
    """402: durable keys layer onto OIDC without a second provider class."""
    from ge_core.adapters.api_key_identity import ApiKeyIdentity
    from ge_core.adapters.oidc_identity import OidcIdentity

    settings = Settings(
        data_dir=tmp_path,
        identity={
            "backend": "oidc",
            "oidc_issuer": "https://example.workos.com",
            "workos_client_id": "client_123",
        },
    )
    bare = build_identity_provider(settings, _FakeRepository())
    assert isinstance(bare, OidcIdentity)

    wrapped = build_identity_provider(settings, _FakeRepository(), _FakeApiKeys())
    assert isinstance(wrapped, ApiKeyIdentity)


def test_dev_header_ignores_a_key_authenticator(tmp_path: Path) -> None:
    """402: the dev backend keeps its own guessable local scheme untouched."""
    settings = Settings(data_dir=tmp_path)
    provider = build_identity_provider(settings, api_keys=_FakeApiKeys())
    assert isinstance(provider, DevHeaderIdentity)


def test_runner_environment_switches_the_harbor_flag(tmp_path: Path) -> None:
    """D12's claim, asserted: GCP is a flag, not a second implementation."""
    docker = build_services(Settings(data_dir=tmp_path)).runner
    gke = build_services(
        Settings(data_dir=tmp_path, runner={"environment": "gke"})
    ).runner

    assert isinstance(docker, LocalHarborRunner)
    assert isinstance(gke, LocalHarborRunner)
    assert docker._environment == "docker"
    assert gke._environment == "gke"


def test_env_vars_drive_the_switch(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setenv("GE_STORAGE__BACKEND", "gcs")
    monkeypatch.setenv("GE_STORAGE__BUCKET", "ticket-119-cas")
    monkeypatch.setenv("GE_STORAGE__PROJECT", "ticket-119-project")
    monkeypatch.setenv(
        "GE_STORAGE__SIGNING_SERVICE_ACCOUNT",
        "storage-signer@example.iam.gserviceaccount.com",
    )
    monkeypatch.setenv("GE_RUNNER__ENVIRONMENT", "gke")
    monkeypatch.setenv("GE_METER__DEFAULT_MAX_JOB_USD", "12.5")
    monkeypatch.setenv("GE_DATA_DIR", str(tmp_path))

    settings = Settings()

    assert settings.storage.backend is StorageBackend.GCS
    assert settings.storage.bucket == "ticket-119-cas"
    assert settings.storage.project == "ticket-119-project"
    assert (
        settings.storage.signing_service_account
        == "storage-signer@example.iam.gserviceaccount.com"
    )
    assert settings.runner.environment is RunnerEnvironment.GKE
    assert settings.meter.default_max_job_usd == 12.5
    assert not settings.is_local


@pytest.mark.parametrize(
    "endpoint",
    ["localhost:7233", "127.0.0.1:7234", "[::1]:7233", "temporal.localhost:7233"],
)
def test_a_local_stack_accepts_a_loopback_temporal(
    hermetic: Path, endpoint: str
) -> None:
    settings = Settings(
        data_dir=hermetic, environment_name="local", temporal={"endpoint": endpoint}
    )

    assert settings.temporal.endpoint == endpoint


@pytest.mark.parametrize("endpoint", ["ge-temporal:7233", "10.122.0.2:7233"])
def test_a_local_stack_refuses_the_hosted_temporal(
    hermetic: Path, endpoint: str
) -> None:
    """D6: shared and isolated local stacks alike use the local dev server."""
    with pytest.raises(ValueError, match="GE_TEMPORAL__ENDPOINT") as refused:
        Settings(
            data_dir=hermetic, environment_name="local", temporal={"endpoint": endpoint}
        )

    assert "mise run temporal" in str(refused.value)


def test_a_deployed_stack_reaches_the_hosted_temporal(hermetic: Path) -> None:
    settings = Settings(
        data_dir=hermetic,
        environment_name="prod",
        identity={"backend": "oidc", "workos_client_id": "client_x"},
        temporal={"endpoint": "ge-temporal:7233"},
    )

    assert settings.temporal.endpoint == "ge-temporal:7233"


async def test_a_default_settings_vault_file_lands_under_tmp_not_the_checkout() -> None:
    """Ignore checkout overrides so the file vault uses the isolated data dir."""
    from ge_core.adapters.factory import build_secret_store

    settings = Settings(_env_file=None)
    ref = await build_secret_store(settings).put("sk-test-hermetic-data-dir-0123456789")
    written = settings.secrets_root / ref.split(":", 1)[1]

    assert written.is_file()
    assert (Path.cwd() / ".ge-data").resolve() not in written.resolve().parents


async def test_supplied_oidc_still_checks_durable_keys_first(
    local_settings: Settings,
) -> None:
    """The wrapped delegate sees session tokens but cannot accept a refused key."""
    from unittest.mock import AsyncMock

    delegate = AsyncMock(spec=IdentityProvider)
    local = build_services(local_settings, oidc_provider=delegate)
    assert isinstance(local.identity, DevHeaderIdentity)
    local_settings.identity.backend = IdentityBackend.OIDC
    service = build_services(
        local_settings, oidc_provider=delegate, api_key_authenticator=_FakeApiKeys()
    )
    key = local_settings.identity.api_key_prefix + "unknown"
    assert (
        await service.identity.authenticate({"authorization": f"Bearer {key}"}) is None
    )
    delegate.authenticate.assert_not_awaited()
    token = {"authorization": "Bearer session"}
    await service.identity.authenticate(token)
    delegate.authenticate.assert_awaited_once_with(token)

"""The capability report: what is off in this deployment and why (R10)."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest
from pydantic import SecretStr

import ge_api.main as main_module
import ge_api.services.capabilities as capabilities
from ge_api import testing as api_testing
from ge_api.main import create_app, lifespan
from ge_api.services.capabilities import (
    catalog_capabilities,
    lane_capabilities,
    static_capabilities,
)
from ge_api.services.run_group_lanes import EXECUTION_LANES, LaneStatus
from ge_api.settings import ApiSettings
from ge_api.testing import as_user
from ge_core.config import (
    IdentityBackend,
    IdentitySettings,
    RunnerEnvironment,
    RunnerSettings,
    Settings,
    get_settings,
)
from ge_core.harbor.pin import harbor_pin
from ge_core.models.credential import CredentialProvider
from ge_core.ports.model_gateway import (
    CatalogFreshness,
    CatalogUnavailableReason,
    ModelCatalog,
)

LOGGER = "ge_api.services.capabilities"


@pytest.fixture(autouse=True)
def _a_named_database(monkeypatch) -> None:
    """Lifespan refuses to start without a database URL."""
    monkeypatch.setenv("GE_API_DATABASE_URL", api_testing.test_database_url())


@pytest.fixture
def quiet_lifespan(monkeypatch, tmp_path: Path):
    """Start the app with no listener, no engine and no live report, so only the
    static capability lines reach the log."""

    class Listener:
        """Stands in for the Postgres LISTEN connection."""

        connected = False

        def __init__(self, *_args, **_kwargs) -> None:
            """Accept and ignore the DSN and Cloud SQL instance."""

        async def start(self) -> None:
            """Nothing to start."""

        async def close(self) -> None:
            """Nothing to close."""

    async def dispose_engine() -> None:
        """No engine was opened."""

    monkeypatch.setenv("GE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(main_module, "TaskShareAuthorizationListener", Listener)
    monkeypatch.setattr(main_module, "dispose_engine", dispose_engine)
    monkeypatch.setattr(main_module, "schedule_live_report", lambda *_a, **_k: [])
    monkeypatch.setattr(main_module.SiteCountsPublisher, "start", lambda *_: None)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def off_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    """The capability-off lines the report logged."""
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == LOGGER and record.levelno == logging.WARNING
    ]


async def start(caplog: pytest.LogCaptureFixture) -> list[str]:
    """Run the lifespan once and return its capability-off lines."""
    caplog.set_level(logging.WARNING, logger=LOGGER)
    async with lifespan(create_app(ApiSettings())):
        pass
    return off_lines(caplog)


async def test_startup_logs_the_version_picker_off(
    quiet_lifespan, monkeypatch, caplog
) -> None:
    """Harness versions off logs one line naming the switch and the picker."""
    monkeypatch.setenv("GE_HARNESS_VERSIONS_ENABLED", "false")
    lines = [line for line in await start(caplog) if "Version picker" in line]
    assert len(lines) == 1
    assert "GE_HARNESS_VERSIONS_ENABLED" in lines[0]

    caplog.clear()
    monkeypatch.setenv("GE_HARNESS_VERSIONS_ENABLED", "true")
    get_settings.cache_clear()
    assert [line for line in await start(caplog) if "Version picker" in line] == []


async def test_startup_needs_no_vendor_cli_on_path(
    quiet_lifespan, monkeypatch, caplog, tmp_path: Path
) -> None:
    """Plan U9: the API lists no model itself, so an empty PATH is not a gap."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    monkeypatch.setenv("PATH", str(bin_dir))

    assert [line for line in await start(caplog) if "cli:" in line] == []


async def test_startup_logs_an_unproven_harbor_identity(
    quiet_lifespan, monkeypatch, caplog
) -> None:
    """A Harbor install that cannot prove the pin logs why proofs are refused."""
    monkeypatch.setattr(capabilities, "installed_harbor_commit", lambda: None)
    lines = [line for line in await start(caplog) if "harbor-identity" in line]
    assert len(lines) == 1
    assert "smoke proofs are not admitted" in lines[0]

    caplog.clear()
    pinned = harbor_pin().commit
    monkeypatch.setattr(capabilities, "installed_harbor_commit", lambda: pinned)
    assert [line for line in await start(caplog) if "harbor-identity" in line] == []


def hosted(*lanes: str) -> Settings:
    """A hosted-shaped configuration that launches only on `lanes`."""
    return Settings(
        _env_file=None,  # type: ignore[call-arg]
        environment_name="prod",
        identity=IdentitySettings(backend=IdentityBackend.OIDC),
        runner=RunnerSettings(allowed_lanes=frozenset(map(RunnerEnvironment, lanes))),
    )


def statuses(core: Settings) -> list[LaneStatus]:
    """Each lane refused by the allowlist as `lane_readiness` says; else ready."""
    return [
        LaneStatus(lane, [r] if (r := core.runner.lane_refusal(lane.provider)) else [])
        for lane in EXECUTION_LANES
    ]


@pytest.mark.parametrize("enabled", [None, False, True])
def test_zero_sync_is_optional_until_explicitly_enabled(
    enabled: bool | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Optional sync reports its default refusal and an explicitly enabled pilot."""
    monkeypatch.delenv("GE_API_ZERO_ENABLED", raising=False)
    key = SecretStr("s" * 32)
    api = (
        ApiSettings(zero_signing_secret=key)
        if enabled is None
        else ApiSettings(zero_enabled=enabled, zero_signing_secret=key)
    )
    assert api.zero_enabled is bool(enabled)
    by_name = {
        item.name: item
        for item in capabilities.switch_capabilities(hosted("gcpbatch"), api)
    }
    item = by_name["GE_API_ZERO_ENABLED"]
    assert item.state == ("on" if enabled else "off_by_design")
    assert item.reason == (
        None
        if enabled
        else "optional prepared-read synchronization; REST remains available "
        "without activation"
    )


@pytest.mark.parametrize("secret", [None, "s" * 31, "é" * 15])
def test_enabled_zero_sync_reports_an_unusable_signing_key(secret: str | None) -> None:
    """An enabled pilot cannot report ready when its token signer refuses the key."""
    api = ApiSettings(
        zero_enabled=True,
        zero_signing_secret=SecretStr(secret) if secret is not None else None,
    )
    by_name = {
        item.name: item
        for item in capabilities.switch_capabilities(hosted("gcpbatch"), api)
    }
    item = by_name["GE_API_ZERO_ENABLED"]
    assert item.state == "off"
    assert item.reason == (
        "replicated reads are not enabled"
        if secret is None
        else "replicated read signing key is not configured"
    )


def test_a_lane_the_prod_allowlist_excludes_is_off_by_design() -> None:
    """Docker is off by design on the VM; the retired AWS lane is no row at all."""
    core = hosted("gcpbatch")
    by_name = {item.name: item for item in lane_capabilities(core, statuses(core))}

    assert by_name["lane:docker"].state == "off_by_design"
    assert by_name["lane:gcpbatch"].state == "on"
    assert "lane:awsbatch" not in by_name


class FailingCatalogs:
    """A catalog service whose one platform-keyed catalog fails validation."""

    def platform_keyed_provider_ids(self) -> tuple[str, ...]:
        """OpenRouter's public catalog, as the real service lists it."""
        return ("openrouter",)

    async def catalog(self, provider_id: str) -> ModelCatalog:
        """The shape the gateway returns for a rejected body."""
        return ModelCatalog(
            provider=CredentialProvider.OPENROUTER,
            credential_id=None,
            endpoint="https://openrouter.ai/api/v1/models",
            freshness=CatalogFreshness.UNAVAILABLE,
            models=(),
            observed_at=None,
            fresh_until=None,
            stale_until=None,
            reason=CatalogUnavailableReason.INVALID_RESPONSE,
        )


async def test_a_failing_platform_catalog_is_reported() -> None:
    """An unavailable platform catalog is reported with its reason."""
    items = await catalog_capabilities(FailingCatalogs())  # type: ignore[arg-type]

    assert [(item.name, item.state, item.reason) for item in items] == [
        ("catalog:openrouter", "off", "catalog unavailable (invalid_response)")
    ]


@pytest.mark.parametrize(
    ("stored", "state", "reason"),
    [
        (True, "on", None),
        (False, "off", "catalog unavailable (provider_unavailable)"),
    ],
)
async def test_the_boot_report_reads_a_stored_list_and_asks_no_provider(
    stored: bool, state: str, reason: str | None
) -> None:
    """PR 2552: the start-up report reads a platform key's catalog from its stored row,
    on with a row and off without one, and never calls the provider."""
    from typing import cast

    import httpx

    from ge_core.adapters.model_catalogs import ModelCatalogService
    from ge_core.adapters.provider_http_catalogs import OpenAIModelsCatalog
    from ge_core.models.model_providers import MODEL_PROVIDERS
    from ge_core.ports.secrets import SecretStore

    asked: list[str] = []

    def refuse(request: httpx.Request) -> httpx.Response:
        """A provider that is down, noting each ask."""
        asked.append(str(request.url))
        return httpx.Response(500)

    class _NoSecrets:
        """A secret store a platform-key read never opens."""

        async def get(self, ref: str) -> str:
            """Refuse: the adapter holds a platform key."""
            raise AssertionError(f"platform reads need no stored secret: {ref}")

    class _Row:
        """The stored row as production reads it: a fresh catalog, or nothing."""

        async def read(self) -> ModelCatalog | None:
            """The stored list, when a sync has filled it."""
            if not stored:
                return None
            return ModelCatalog(
                provider=CredentialProvider.OPENAI,
                credential_id=None,
                endpoint="https://api.openai.com/v1/models",
                freshness=CatalogFreshness.FRESH,
                models=(),
                observed_at=None,
                fresh_until=None,
                stale_until=None,
            )

    source = OpenAIModelsCatalog(
        MODEL_PROVIDERS["openai"],
        cast(SecretStore, _NoSecrets()),
        transport=httpx.AsyncClient(transport=httpx.MockTransport(refuse)),
        platform_key="sk-operator",
        stored=_Row(),
    )
    service = ModelCatalogService({"openai": source}, MODEL_PROVIDERS)

    items = await catalog_capabilities(service)

    assert [(item.name, item.state, item.reason) for item in items] == [
        ("catalog:openai", state, reason)
    ]
    assert asked == []


async def test_capabilities_read_is_admin_only(api_app, client, users, monkeypatch):
    """A contributor is refused; an admin reads the same list startup logs."""

    async def ready() -> None:
        """A reachable Docker daemon, without spawning one."""

    monkeypatch.setattr("ge_api.services.run_group_lanes.require_local_docker", ready)

    refused = await client.get(
        "/health/capabilities", headers=as_user("dev-contributor")
    )
    assert refused.status_code == 403

    response = await client.get("/health/capabilities", headers=as_user("dev-admin"))
    assert response.status_code == 200, response.text
    body = response.json()
    names = {item["name"] for item in body["capabilities"]}
    core = api_app.state.services.settings
    expected = {item.name for item in static_capabilities(core, ApiSettings())}
    assert expected <= names
    assert {f"lane:{lane.provider}" for lane in EXECUTION_LANES} <= names
    assert "harness-registry" in names
    assert body["environment"] == core.environment_name
    assert body["deployment"] == core.deployment


async def test_capabilities_read_refuses_a_visitor(api_app, client, users) -> None:
    """A request with no principal is refused before any check runs."""
    from dataclasses import replace

    from ge_core.adapters.dev_identity import DevHeaderIdentity

    api_app.state.services = replace(
        api_app.state.services,
        identity=DevHeaderIdentity(IdentitySettings(dev_default_user_id=None)),
    )

    assert (await client.get("/health/capabilities")).status_code == 401


async def test_ready_keeps_its_generic_shape(client) -> None:
    """The public readiness body stays generic (guard: green before and after)."""
    body = (await client.get("/health/ready")).json()

    assert set(body) == {"status", "version", "database", "object_storage"}


async def test_startup_binds_runner_trust_before_capability_probe(
    quiet_lifespan, monkeypatch
) -> None:
    """Startup probes see the same publication verifier as API requests."""
    from dataclasses import replace
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    build = main_module.build_services
    runners = []

    def build_with_runners(*args, **kwargs):
        """Include a lane runner needing publication trust."""
        services = build(*args, **kwargs)
        runner = SimpleNamespace(publication_verifier=None, aclose=AsyncMock())
        runners_by_environment = dict(services.runners)
        runners_by_environment["gcpbatch"] = runner
        runners.append(runner)
        return replace(services, runners=runners_by_environment)

    def report(services, *_args):
        """Inspect trust before any request dependency has executed."""
        assert len(runners) == 1
        assert callable(runners[0].publication_verifier)
        return []

    monkeypatch.setattr(main_module, "build_services", build_with_runners)
    monkeypatch.setattr(main_module, "schedule_live_report", report)
    async with lifespan(create_app(ApiSettings())):
        pass

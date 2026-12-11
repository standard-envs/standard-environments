"""The capability report: what is off in this deployment and why (R10)."""

from __future__ import annotations

import pytest
from pydantic import SecretStr

import ge_api.services.capabilities as capabilities
from ge_api.services.capabilities import (
    catalog_capabilities,
    lane_capabilities,
)
from ge_api.services.run_group_lanes import EXECUTION_LANES, LaneStatus
from ge_api.settings import ApiSettings
from ge_core.config import (
    IdentityBackend,
    IdentitySettings,
    RunnerEnvironment,
    RunnerSettings,
    Settings,
)
from ge_core.models.credential import CredentialProvider
from ge_core.ports.model_gateway import (
    CatalogFreshness,
    CatalogUnavailableReason,
    ModelCatalog,
)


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

    from ge_cli_core.models.model_providers import MODEL_PROVIDERS
    from ge_core.adapters.model_catalogs import ModelCatalogService
    from ge_core.adapters.provider_http_catalogs import OpenAIModelsCatalog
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

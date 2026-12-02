"""37: a public provider list is a stored row; a read takes it and a sync writes it."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import cast

import pytest

from ge_api.services import platform_catalogs
from ge_api.services.platform_catalogs import (
    stored_platform_catalogs,
)
from ge_core.adapters.litellm_proxy import LiteLlmProxyClient
from ge_core.adapters.model_catalogs import (
    build_model_catalog_service,
)
from ge_core.models.credential import (
    CredentialProvider,
)
from ge_core.models.model_providers import MODEL_PROVIDERS
from ge_core.models.platform_gateway_providers import PLATFORM_GATEWAY_PROVIDERS
from ge_core.ports.model_gateway import (
    CatalogFreshness,
    CatalogModel,
    FreshnessRequirement,
    ModelCatalog,
    ModelPrice,
)

_T0 = datetime(2026, 11, 19, 9, tzinfo=UTC)
_ENDPOINT = "https://openrouter.ai/api/v1"
_GATEWAY_ID = "http://127.0.0.1:4000"


def _catalog(at: datetime, *ids: str, price: str = "0.000002") -> ModelCatalog:
    """A live OpenRouter snapshot as the gateway builds it: every price stamped *at*."""
    models = tuple(
        CatalogModel(
            provider_model_id=model_id,
            harbor_model_name=f"openrouter/{model_id}",
            display_name=model_id,
            context_length=8192,
            input_modalities=("text",),
            output_modalities=("text",),
            supported_parameters=("tools",),
            price=ModelPrice(
                input_usd_per_token=Decimal(price),
                output_usd_per_token=Decimal(price),
                input_cache_read_usd_per_token=Decimal("0.0000002"),
                observed_at=at,
            ),
            provider="openrouter",
        )
        for model_id in ids
    )
    return ModelCatalog(
        provider=CredentialProvider.OPENROUTER,
        credential_id=None,
        endpoint=_ENDPOINT,
        freshness=CatalogFreshness.FRESH,
        models=models,
        observed_at=at,
        fresh_until=at + timedelta(minutes=5),
        stale_until=at + timedelta(minutes=30),
        provider_total=len(models),
    )


class _Gateway:
    """The live side: answers *catalog* to a keyless read, and counts the asks."""

    def __init__(self, catalog: ModelCatalog | None = None) -> None:
        """Hold the catalog to answer with, and start with no ask seen."""
        self.catalog = catalog
        self.asked: list[FreshnessRequirement] = []

    async def list_models(self, credential, freshness):
        """Answer the held catalog, recording how fresh the read asked to be."""
        self.asked.append(freshness)
        if self.catalog is None:
            raise AssertionError("this read must not reach OpenRouter")
        return self.catalog


def _service(sessions, gateway: _Gateway):
    """The catalog service the API and worker build, with the stored row beside it."""
    return build_model_catalog_service(
        gateway,
        http_adapters={},
        stored=stored_platform_catalogs(sessions),
    )


def test_a_row_with_a_public_list_is_left_out_of_the_gateway_providers(
    monkeypatch,
) -> None:
    """The gateway listing skips each provider whose row says its list is public."""
    public = {"cheaperinference"}
    rows = {
        pid: replace(row, catalog_public=pid in public)
        for pid, row in MODEL_PROVIDERS.items()
        if pid in PLATFORM_GATEWAY_PROVIDERS
    }
    monkeypatch.setattr(
        platform_catalogs, "MODEL_PROVIDERS", {**MODEL_PROVIDERS, **rows}
    )

    assert platform_catalogs.gateway_providers() == ("openrouter", "deepseek")


@pytest.fixture
def wakes(monkeypatch) -> list[str]:
    """Each `platform_models` notice the store sends, in order."""
    sent: list[str] = []

    async def notify(session) -> None:
        """Record one notice instead of sending it."""
        del session
        sent.append("platform_models")

    monkeypatch.setattr(platform_catalogs, "notify_platform_model_pages", notify)
    return sent


def _client(proxy: object) -> LiteLlmProxyClient:
    """*proxy* as the sync's LiteLLM client; it answers the one read the sync makes."""
    return cast(LiteLlmProxyClient, proxy)


class _NoSecrets:
    """A secret store a platform-key read never opens."""

    async def get(self, ref: str) -> str:
        """Refuse: the adapter holds a platform key, so no read opens the store."""
        raise AssertionError(f"platform reads need no stored secret: {ref}")


def _openai_row(*ids: str) -> ModelCatalog:
    """A stored OpenAI snapshot of *ids*, as a sync writes it."""
    return replace(
        _catalog(_T0, *ids),
        provider=CredentialProvider.OPENAI,
        endpoint="https://api.openai.com/v1/models",
    )

"""37: a public provider list is a stored row; a read takes it and a sync writes it."""

from __future__ import annotations

import asyncio
import functools
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import cast
from uuid import uuid4

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker

from ge_api.db.tables import PlatformCatalog, UserCredential
from ge_api.services import platform_catalogs
from ge_api.services.jobs import (
    JobSubmissionRefused,
    validate_models_for_selected_credential,
)
from ge_api.services.platform_catalogs import (
    PlatformCatalogUnavailable,
    StoredPlatformCatalog,
    refresh_platform_catalogs,
    store_gateway_catalog,
    store_platform_catalog,
    stored_platform_catalogs,
)
from ge_api.testing import worker_sessions
from ge_core.adapters.litellm_proxy import LiteLlmProxyClient
from ge_core.adapters.model_catalogs import (
    build_model_catalog_service,
    unavailable_catalog,
)
from ge_core.adapters.provider_http_catalogs import OpenAIModelsCatalog
from ge_core.models.credential import (
    CredentialKind,
    CredentialProvider,
    CredentialRole,
)
from ge_core.models.model_providers import MODEL_PROVIDERS
from ge_core.models.platform_gateway_providers import PLATFORM_GATEWAY_PROVIDERS
from ge_core.ports.model_gateway import (
    CatalogFreshness,
    CatalogModel,
    CatalogUnavailableReason,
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


class _SlowGateway(_Gateway):
    """A live side that says it was asked, then holds its answer until released."""

    def __init__(self, catalog: ModelCatalog) -> None:
        """Hold *catalog* to answer with, and the two events a test waits on."""
        super().__init__(catalog)
        self.asked_now = asyncio.Event()
        self.release = asyncio.Event()

    async def list_models(self, credential, freshness):
        """Say the ask went out, then answer once released."""
        self.asked_now.set()
        await self.release.wait()
        return await super().list_models(credential, freshness)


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








































_PRICED = datetime.now(UTC) - timedelta(hours=1)


def _gateway_models(provider: str, *names: str) -> tuple[CatalogModel, ...]:
    """*provider*'s gateway listing, each price stamped when the sync priced it."""
    return tuple(
        CatalogModel(
            provider_model_id=f"{provider}/{name}",
            harbor_model_name=f"openai/{provider}/{name}",
            provider=provider,
            display_name=name,
            price=ModelPrice(
                input_usd_per_token=Decimal("0.000001"),
                output_usd_per_token=Decimal("0.000002"),
                observed_at=_PRICED,
            ),
        )
        for name in names
    )


class _GatewayProxy:
    """The LiteLLM listing: each provider's models, or the error its read raises."""

    def __init__(self, listed: dict[str, tuple[CatalogModel, ...] | Exception]) -> None:
        """Hold each provider's answer, and note which providers are asked."""
        self.base_url = _GATEWAY_ID
        self.listed = listed
        self.asked: list[str] = []

    async def platform_models(self, provider):
        """Answer one provider's listing as the gateway does, noting the ask."""
        self.asked.append(provider.id)
        answer = self.listed[provider.id]
        if isinstance(answer, Exception):
            raise answer
        return answer


def _client(proxy: object) -> LiteLlmProxyClient:
    """*proxy* as the sync's LiteLLM client; it answers the one read the sync makes."""
    return cast(LiteLlmProxyClient, proxy)














class _SlowFirstProxy:
    """A gateway whose first read waits to be released, as a slow fetch does."""

    def __init__(self, slow: tuple[CatalogModel, ...], later: tuple[CatalogModel, ...]):
        """Hold the slow first answer, the later one and the events that order them."""
        self.base_url = _GATEWAY_ID
        self.slow, self.later = slow, later
        self.calls = 0
        self.sent = asyncio.Event()
        self.release = asyncio.Event()

    async def platform_models(self, provider):
        """Hold the first read until released; answer every later one at once."""
        del provider
        self.calls += 1
        if self.calls > 1:
            return self.later
        self.sent.set()
        await self.release.wait()
        return self.slow




class _BehindClock(datetime):
    """A `datetime` whose `now` is a process clock stuck at `_T0`, behind the row."""

    @classmethod
    def now(cls, tz=None):
        """The stuck reading a reader running behind would take."""
        del tz
        return _T0












class _NoSecrets:
    """A secret store a platform-key read never opens."""

    async def get(self, ref: str) -> str:
        """Refuse: the adapter holds a platform key, so no read opens the store."""
        raise AssertionError(f"platform reads need no stored secret: {ref}")


def _openai_service(sessions, asked: list[str], *, listed: str):
    """The real OpenAI adapter with a platform key and a stored row, over a fake
    provider that lists *listed* and records each ask."""

    def respond(request: httpx.Request) -> httpx.Response:
        """Record the ask and list the one model."""
        asked.append(str(request.url))
        body = {"object": "list", "data": [{"id": listed}]}
        return httpx.Response(200, json=body)

    adapter = functools.partial(
        OpenAIModelsCatalog,
        transport=httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    )
    return build_model_catalog_service(
        _Gateway(),
        secret_store=_NoSecrets(),
        http_adapters={"openai": adapter},
        catalog_keys={CredentialProvider.OPENAI: "sk-platform-key"},
        stored=stored_platform_catalogs(sessions),
    )


def _openai_row(*ids: str) -> ModelCatalog:
    """A stored OpenAI snapshot of *ids*, as a sync writes it."""
    return replace(
        _catalog(_T0, *ids),
        provider=CredentialProvider.OPENAI,
        endpoint="https://api.openai.com/v1/models",
    )







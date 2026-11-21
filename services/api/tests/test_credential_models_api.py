"""Per-credential BYOK model listing with prices (ticket 424).

The roster deliberately embeds only `choices` for a BYOK route to avoid
repeating price objects per agent; this endpoint is the picker's own fetch
for the priced rows, once per credential.
"""

from __future__ import annotations

import asyncio
import dataclasses
import functools
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest

from ge_api.deps import get_model_catalogs
from ge_api.testing import as_user, seed_cli_listing
from ge_core.adapters.model_catalogs import ModelCatalogService
from ge_core.adapters.provider_http_catalogs import (
    CheaperInferenceModelsCatalog,
    OpenAICompatibleModelsCatalog,
    OpenAIModelsCatalog,
)
from ge_core.models.model_providers import MODEL_PROVIDERS

# A trimmed, field-exact copy of a live `/v1/models` response (recorded
# 2026-09-16): six usable chat models plus two non-chat rows the normalizer
# must drop (video and image endpoints), matching the real 66-in/60-out shape.
_RECORDED_CATALOG = {
    "object": "list",
    "data": [
        {
            "id": "claude-fable-5.1",
            "context_length": 1000000,
            "max_output_tokens": 128000,
            "object": "model",
            "owned_by": "Anthropic",
            "provider": "Anthropic",
            "type": "text",
            "endpoint": "/v1/chat/completions",
            "capabilities": {
                "vision": True,
                "video": False,
                "reasoning": True,
                "streaming": True,
                "image_generation": False,
                "image_edit": False,
            },
            "is_free": False,
            "available_until": None,
            "pricing": {
                "currency": "USD",
                "input_per_million": "7.000000",
                "cache_read_input_per_million": "0.175000",
                "cache_write_input_per_million": "8.500000",
                "output_per_million": "35.000000",
                "source": "catalog",
                "list_input_per_million": "10.000000",
                "list_output_per_million": "50.000000",
                "zero_data_retention": False,
            },
        },
        {
            "id": "claude-opus-5",
            "context_length": 1000000,
            "max_output_tokens": 128000,
            "object": "model",
            "owned_by": "Anthropic",
            "provider": "Anthropic",
            "type": "text",
            "endpoint": "/v1/chat/completions",
            "capabilities": {
                "vision": False,
                "video": False,
                "reasoning": True,
                "streaming": True,
                "image_generation": False,
                "image_edit": False,
            },
            "is_free": False,
            "available_until": None,
            "pricing": {
                "currency": "USD",
                "input_per_million": "3.500000",
                "cache_read_input_per_million": "0.350000",
                "cache_write_input_per_million": "4.250000",
                "output_per_million": "17.500000",
                "source": "catalog",
                "list_input_per_million": "5.000000",
                "list_output_per_million": "25.000000",
                "zero_data_retention": False,
            },
        },
        {
            "id": "deepseek-v4.1-flash",
            "context_length": 1048576,
            "max_output_tokens": 384000,
            "object": "model",
            "owned_by": "DeepSeek",
            "provider": "DeepSeek",
            "type": "text",
            "endpoint": "/v1/chat/completions",
            "capabilities": {
                "vision": True,
                "video": False,
                "reasoning": True,
                "streaming": True,
                "image_generation": False,
                "image_edit": False,
            },
            "is_free": False,
            "available_until": None,
            "pricing": {
                "currency": "USD",
                "input_per_million": "0.105000",
                "cache_read_input_per_million": "0.002100",
                "cache_write_input_per_million": "0.105000",
                "output_per_million": "0.420000",
                "source": "catalog",
                "list_input_per_million": "0.150000",
                "list_output_per_million": "0.600000",
                "zero_data_retention": False,
            },
        },
        {
            "id": "glm-5.3",
            "context_length": 1000000,
            "max_output_tokens": 131072,
            "object": "model",
            "owned_by": "Z.ai",
            "provider": "Z.ai",
            "type": "text",
            "endpoint": "/v1/chat/completions",
            "capabilities": {
                "vision": False,
                "video": False,
                "reasoning": True,
                "streaming": True,
                "image_generation": False,
                "image_edit": False,
            },
            "is_free": False,
            "available_until": None,
            "pricing": {
                "currency": "USD",
                "input_per_million": "0.770000",
                "cache_read_input_per_million": "0.119000",
                "cache_write_input_per_million": "0.770000",
                "output_per_million": "2.420000",
                "source": "catalog",
                "list_input_per_million": "1.400000",
                "list_output_per_million": "4.400000",
                "zero_data_retention": False,
            },
        },
        {
            "id": "glm-5.3-flash",
            "context_length": 1048576,
            "max_output_tokens": 131072,
            "object": "model",
            "owned_by": "Z.ai",
            "provider": "Z.ai",
            "type": "text",
            "endpoint": "/v1/chat/completions",
            "capabilities": {
                "vision": True,
                "video": True,
                "reasoning": True,
                "streaming": True,
                "image_generation": False,
                "image_edit": False,
            },
            "is_free": False,
            "available_until": None,
            "pricing": {
                "currency": "USD",
                "input_per_million": "0.056398",
                "cache_read_input_per_million": "0.011280",
                "cache_write_input_per_million": "0.056398",
                "output_per_million": "0.187966",
                "source": "catalog",
                "list_input_per_million": "0.150000",
                "list_output_per_million": "0.500000",
                "zero_data_retention": False,
            },
        },
        {
            "id": "gpt-6-astra",
            "context_length": 1050000,
            "max_output_tokens": 128000,
            "object": "model",
            "owned_by": "OpenAI",
            "provider": "OpenAI",
            "type": "text",
            "endpoint": "/v1/chat/completions",
            "capabilities": {
                "vision": True,
                "video": False,
                "reasoning": True,
                "streaming": True,
                "image_generation": False,
                "image_edit": False,
            },
            "is_free": False,
            "available_until": None,
            "pricing": {
                "currency": "USD",
                "input_per_million": "7.000000",
                "cache_read_input_per_million": "0.700000",
                "cache_write_input_per_million": "8.500000",
                "output_per_million": "35.000000",
                "source": "catalog",
                "list_input_per_million": "10.000000",
                "list_output_per_million": "50.000000",
                "zero_data_retention": False,
            },
        },
        # Dropped: not a chat endpoint (video generation).
        {
            "id": "seedance-2.0",
            "context_length": None,
            "max_output_tokens": None,
            "object": "model",
            "owned_by": "Bytedance",
            "provider": "Bytedance",
            "type": "video",
            "endpoint": "/v1/videos/generations",
            "capabilities": {
                "vision": False,
                "video": True,
                "reasoning": False,
                "streaming": True,
                "image_generation": True,
                "image_edit": False,
            },
            "is_free": False,
            "available_until": None,
            "pricing": {
                "currency": "USD",
                "input_per_million": "0.000000",
                "output_per_million": "0.000000",
                "media_unit_price": "0.128520",
                "media_unit": "second",
                "source": "catalog",
                "list_input_per_million": "0.000000",
                "list_output_per_million": "0.000000",
                "zero_data_retention": False,
            },
        },
        # Dropped: not a streaming chat model (image generation).
        {
            "id": "nano-banana",
            "context_length": None,
            "max_output_tokens": None,
            "object": "model",
            "owned_by": "Google",
            "provider": "Google",
            "type": "image",
            "endpoint": "/v1/images/generations",
            "capabilities": {
                "vision": False,
                "video": False,
                "reasoning": False,
                "streaming": False,
                "image_generation": True,
                "image_edit": False,
            },
            "is_free": False,
            "available_until": None,
            "pricing": {
                "currency": "USD",
                "input_per_million": "0.210000",
                "output_per_million": "1.750000",
                "media_unit_price": "0.031200",
                "media_unit": "image",
                "source": "catalog",
                "list_input_per_million": "0.300000",
                "list_output_per_million": "2.500000",
                "zero_data_retention": False,
            },
        },
    ],
    "pricing_version": "sha256:7f81ceebfee9f05a5ed36931",
    "pricing_checked_at": "2026-09-16T23:00:43.253Z",
    "pricing_updated_at": "2026-08-05T00:00:00.000Z",
}


def _recorded_catalog_now() -> dict[str, Any]:
    """The recorded page with its prices checked now: the adapter admits a
    price for 24 h, so a fresh-expecting test cannot pin the recorded clock."""
    return {**_RECORDED_CATALOG, "pricing_checked_at": datetime.now(UTC).isoformat()}


async def _store_listing(
    session, credential_id: UUID, service: ModelCatalogService, provider_id: str
) -> None:
    """Store the credential's list as registration does: *service* lists it live
    once with the user's key and the group's `user_cli_models` row keeps it."""
    from ge_api.db.tables import UserCredential
    from ge_api.services.credentials import _store_or_request_listings
    from ge_api.services.model_catalogs import credential_ref
    from ge_core.ports.model_gateway import FreshnessRequirement

    credential = await session.get(UserCredential, credential_id)
    listed = await service.account_catalog(
        provider_id,
        credential=credential_ref(credential),
        freshness=FreshnessRequirement.ADMISSION_FRESH,
    )
    await _store_or_request_listings(session, credential=credential, listed=listed)
    await session.flush()


class _FakeSecretStore:
    async def put(self, secret: str) -> str:
        del secret
        return "fake-ref"

    async def get(self, ref: str) -> str:
        del ref
        return "ci-test-secret"

    async def delete(self, ref: str) -> None:
        del ref


def _service_with_real_cheaperinference(respond) -> ModelCatalogService:
    """The real adapter and normalizer, over a mocked transport -- proves the
    route drives production parsing, not a test double's shortcut."""
    provider = MODEL_PROVIDERS["cheaperinference"]
    transport = httpx.MockTransport(respond)
    source = CheaperInferenceModelsCatalog(
        provider, _FakeSecretStore(), transport=httpx.AsyncClient(transport=transport)
    )
    return ModelCatalogService({"cheaperinference": source}, MODEL_PROVIDERS)


async def _register_cheaperinference_credential(
    client: httpx.AsyncClient,
    users: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    api_app,
    *,
    user_key: str = "contributor",
    secret: str = "ci-private-key-A9x_Kd3Qw8Ex2mQw8Ex2m",
    provider: str = "cheaperinference",
) -> UUID:
    async def accept(*args, **kwargs):
        return None

    monkeypatch.setattr("ge_api.routers.settings.validate_credential_material", accept)
    api_app.state.services = dataclasses.replace(
        api_app.state.services,
        settings=api_app.state.services.settings.model_copy(
            update={"cheaperinference_byok_enabled": True}
        ),
    )
    response = await client.post(
        "/settings/credentials",
        json={
            "provider": provider,
            "kind": "api_key",
            "label": f"my_{provider}",
            "secret": secret,
        },
        headers=as_user(users[user_key]),
    )
    assert response.status_code == 201, response.text
    return UUID(response.json()["credential_id"])


async def test_credential_models_returns_priced_rows_shaped_like_the_recorded_catalog(
    client: httpx.AsyncClient,
    api_app,
    session,
    monkeypatch: pytest.MonkeyPatch,
    users: dict[str, str],
) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer ci-test-secret"
        return httpx.Response(200, json=_recorded_catalog_now())

    credential_id = await _register_cheaperinference_credential(
        client, users, monkeypatch, api_app
    )
    service = _service_with_real_cheaperinference(respond)
    await _store_listing(session, credential_id, service, "cheaperinference")
    api_app.dependency_overrides[get_model_catalogs] = lambda: service
    try:
        response = await client.get(
            f"/settings/credentials/{credential_id}/models",
            headers=as_user(users["contributor"]),
        )
    finally:
        api_app.dependency_overrides.pop(get_model_catalogs)

    assert response.status_code == 200, response.text
    body = response.json()
    # 8 in the recorded page, 6 usable chat models -- the video and image
    # rows are dropped by the normalizer's shape filter, same as production.
    assert len(_RECORDED_CATALOG["data"]) == 8
    assert body["total"] == 6
    assert [item["provider_model_id"] for item in body["items"]] == [
        "claude-fable-5.1",
        "claude-opus-5",
        "deepseek-v4.1-flash",
        "glm-5.3",
        "glm-5.3-flash",
        "gpt-6-astra",
    ]
    fable = next(
        item
        for item in body["items"]
        if item["provider_model_id"] == "claude-fable-5.1"
    )
    assert Decimal(str(fable["price"]["input_usd_per_token"])) == Decimal(
        "7.000000"
    ) / Decimal(1_000_000)
    assert Decimal(str(fable["price"]["output_usd_per_token"])) == Decimal(
        "35.000000"
    ) / Decimal(1_000_000)
    assert body["freshness"] == "fresh"
    assert body["reason"] is None
    # The prices are current, not the recorded clock (Codex r9: the suite
    # would go red 24 h after the recording otherwise).
    priced_at = datetime.fromisoformat(
        fable["price"]["observed_at"].replace("Z", "+00:00")
    )
    assert datetime.now(UTC) - priced_at < timedelta(minutes=5)


DEEPSEEK_MODELS_BODY = (
    Path(__file__).resolve().parents[3]
    / "packages/ge-core/tests/fixtures/deepseek-models-2026-09-22.json"
).read_bytes()


async def test_a_deepseek_credential_lists_its_models_at_the_rows_prices(
    client: httpx.AsyncClient,
    api_app,
    session,
    monkeypatch: pytest.MonkeyPatch,
    users: dict[str, str],
) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://api.deepseek.com/models"
        assert request.headers["authorization"] == "Bearer ci-test-secret"
        return httpx.Response(200, content=DEEPSEEK_MODELS_BODY)

    credential_id = await _register_cheaperinference_credential(
        client, users, monkeypatch, api_app, provider="deepseek"
    )
    source = OpenAICompatibleModelsCatalog(
        MODEL_PROVIDERS["deepseek"],
        _FakeSecretStore(),
        transport=httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    )
    service = ModelCatalogService({"deepseek": source}, MODEL_PROVIDERS)
    await _store_listing(session, credential_id, service, "deepseek")
    api_app.dependency_overrides[get_model_catalogs] = lambda: service
    try:
        response = await client.get(
            f"/settings/credentials/{credential_id}/models",
            headers=as_user(users["contributor"]),
        )
    finally:
        api_app.dependency_overrides.pop(get_model_catalogs)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["freshness"] == "fresh"
    assert [
        (item["provider_model_id"], item["display_name"]) for item in body["items"]
    ] == [
        ("deepseek-flash", "DeepSeek-V4.1-Flash"),
        ("deepseek-v4-pro", "DeepSeek-V4-Pro"),
    ]
    flash = body["items"][0]["price"]
    assert Decimal(str(flash["input_usd_per_token"])) == Decimal("0.30") / 1_000_000
    assert Decimal(str(flash["output_usd_per_token"])) == Decimal("1.20") / 1_000_000


async def test_credential_models_refuses_a_foreign_credential(
    client: httpx.AsyncClient,
    api_app,
    monkeypatch: pytest.MonkeyPatch,
    users: dict[str, str],
) -> None:
    credential_id = await _register_cheaperinference_credential(
        client, users, monkeypatch, api_app, user_key="contributor"
    )

    response = await client.get(
        f"/settings/credentials/{credential_id}/models",
        headers=as_user(users["reviewer"]),
    )

    assert response.status_code == 403, response.text


async def test_an_openrouter_key_lists_its_own_catalog(
    client: httpx.AsyncClient, api_app, users: dict[str, str]
) -> None:
    """488: the openrouter row now names API keys as its catalog kind, so the
    listing is served from the key's own catalog instead of `provider_unavailable`."""
    from ge_core.adapters.direct_openrouter_gateway import (
        DirectOpenRouterGateway,
        HttpResponse,
    )

    body = (
        Path(__file__).resolve().parents[3]
        / "packages/ge-core/tests/fixtures/openrouter-v1-models-2026-09-08.json"
    ).read_bytes()

    class _Transport:
        async def get(self, url, **kwargs):
            del url, kwargs
            return HttpResponse(status_code=200, headers={}, body=body)

    class _Resolver:
        async def resolve(self, host: str) -> tuple[str, ...]:
            del host
            return ("93.184.216.34",)

    created = await client.post(
        "/settings/credentials",
        json={
            "provider": "openrouter",
            "kind": "api_key",
            "label": "openrouter_key",
            "secret": "sk-or-v1-production-shaped-A9x_Kd3Qw8Ex2m",
        },
        headers=as_user(users["contributor"]),
    )
    assert created.status_code == 201, created.text
    credential_id = created.json()["credential_id"]
    gateway = DirectOpenRouterGateway(
        secret_store=_FakeSecretStore(),
        transport=_Transport(),
        resolver=_Resolver(),
        base_url="https://openrouter.example/api/v1",
    )
    from ge_core.adapters.model_catalogs import GatewayCatalogSource

    source = GatewayCatalogSource(MODEL_PROVIDERS["openrouter"], gateway)
    api_app.dependency_overrides[get_model_catalogs] = lambda: ModelCatalogService(
        {"openrouter": source}, MODEL_PROVIDERS
    )
    try:
        response = await client.get(
            f"/settings/credentials/{credential_id}/models",
            headers=as_user(users["contributor"]),
        )
    finally:
        api_app.dependency_overrides.pop(get_model_catalogs)
    assert response.status_code == 200, response.text
    body_json = response.json()
    assert body_json["freshness"] == "fresh", body_json
    assert body_json["reason"] is None
    assert "inclusionai/ling-3.0-flash-sante:free" in {
        item["provider_model_id"] for item in body_json["items"]
    }


def test_a_credential_whose_row_cannot_list_reports_listing_unsupported() -> None:
    """488: a row with no catalog kind for the credential is not a provider
    outage, so the launcher can tell the two apart."""
    from types import SimpleNamespace

    from ge_api.services.model_catalogs import credential_models_catalog
    from ge_core.models.credential import CredentialKind, CredentialProvider
    from ge_core.ports.model_gateway import CatalogUnavailableReason

    # No row lists a Google subscription itself (gemini-cli has no catalog kind).
    credential = SimpleNamespace(
        provider=CredentialProvider.GOOGLE,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        credential_id=uuid4(),
    )
    service = ModelCatalogService({}, MODEL_PROVIDERS)

    catalog = asyncio.run(
        credential_models_catalog(None, service, credential)  # type: ignore[arg-type]
    )

    assert catalog.reason is CatalogUnavailableReason.LISTING_UNSUPPORTED


async def test_credential_models_does_not_call_the_provider_for_a_revoked_credential(
    client: httpx.AsyncClient, users: dict[str, str], monkeypatch, api_app
) -> None:
    """Controller review, PR 424: an unusable credential is refused before its
    key is sent anywhere, not after."""
    calls: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(200, json=_recorded_catalog_now())

    credential_id = await _register_cheaperinference_credential(
        client, users, monkeypatch, api_app
    )
    revoked = await client.delete(
        f"/settings/credentials/{credential_id}", headers=as_user(users["contributor"])
    )
    assert revoked.status_code in (200, 204), revoked.text
    api_app.dependency_overrides[get_model_catalogs] = lambda: (
        _service_with_real_cheaperinference(respond)
    )
    try:
        response = await client.get(
            f"/settings/credentials/{credential_id}/models",
            headers=as_user(users["contributor"]),
        )
    finally:
        api_app.dependency_overrides.pop(get_model_catalogs)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["items"] == []
    assert body["reason"] == "credential_unusable"
    assert calls == []


async def test_an_admission_read_lists_live_and_reads_old_prices_stale(
    client: httpx.AsyncClient,
    api_app,
    session,
    monkeypatch: pytest.MonkeyPatch,
    users: dict[str, str],
) -> None:
    """Codex r1 P1 (PR 423): an admission read never serves a week-old CheaperInference
    listing as fresh; the picker takes the stored list, so this asks the service."""
    from ge_api.db.tables import UserCredential
    from ge_api.services.model_catalogs import credential_ref
    from ge_core.ports.model_gateway import CatalogFreshness, FreshnessRequirement

    stale_prices = {
        **_RECORDED_CATALOG,
        "pricing_checked_at": (datetime.now(UTC) - timedelta(hours=25)).isoformat(),
    }
    calls: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(200, json=stale_prices)

    credential_id = await _register_cheaperinference_credential(
        client, users, monkeypatch, api_app
    )
    service = _service_with_real_cheaperinference(respond)
    credential = await session.get(UserCredential, credential_id)
    assert credential is not None
    for _ in range(2):
        catalog = await service.account_catalog(
            "cheaperinference",
            credential=credential_ref(credential),
            freshness=FreshnessRequirement.ADMISSION_FRESH,
        )
        # Codex r3: prices the provider itself last checked 25 h ago read
        # stale, never fresh.
        assert catalog.freshness is CatalogFreshness.STALE
        assert catalog.reason == "cache_expired"

    assert len(calls) == 2


def test_an_openai_api_key_resolves_to_the_direct_openai_row_not_codex() -> None:
    """Codex r1 P2 (PR 423): both rows share `CredentialProvider.OPENAI` and
    accept API keys; the endpoint promises the direct HTTP catalog. Red
    before: first-match iteration returned `codex`."""
    from types import SimpleNamespace

    from ge_api.services.model_catalogs import provider_for_credential
    from ge_core.models.credential import CredentialKind, CredentialProvider

    service = ModelCatalogService({}, MODEL_PROVIDERS)
    credential = SimpleNamespace(
        provider=CredentialProvider.OPENAI, kind=CredentialKind.API_KEY
    )

    provider = provider_for_credential(service, credential)  # type: ignore[arg-type]

    assert provider is not None
    assert provider.id == "openai"


def test_an_openrouter_api_key_resolves_to_the_openrouter_row() -> None:
    """Ticket 488: the row declared no catalog credential kinds, so every
    OpenRouter key's listing answered `provider_unavailable`."""
    from types import SimpleNamespace

    from ge_api.services.model_catalogs import provider_for_credential
    from ge_core.models.credential import CredentialKind, CredentialProvider

    service = ModelCatalogService({}, MODEL_PROVIDERS)
    credential = SimpleNamespace(
        provider=CredentialProvider.OPENROUTER, kind=CredentialKind.API_KEY
    )

    provider = provider_for_credential(service, credential)  # type: ignore[arg-type]

    assert provider is not None
    assert provider.id == "openrouter"


class _NoPlatformRow:
    """A platform row a per-credential read must never take."""

    async def read(self):
        """Fail: the user's own list is the one a credential's picker shows."""
        raise AssertionError("the picker read the platform's row")


async def test_credential_models_uses_the_users_key_not_the_platform_key(
    client: httpx.AsyncClient,
    api_app,
    session,
    monkeypatch: pytest.MonkeyPatch,
    users: dict[str, str],
) -> None:
    """Codex r2 P2 (PR 423): with `GE_API_CATALOG_KEYS__OPENAI` set, the
    per-credential endpoint must still show the user's own account, listed with
    their key once and read from their stored list, never the platform's row."""
    from ge_core.adapters.provider_http_catalogs import OpenAIModelsCatalog

    seen: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["authorization"])
        return httpx.Response(
            200, json={"object": "list", "data": [{"id": "gpt-5.4", "object": "model"}]}
        )

    credential_id = await _register_cheaperinference_credential(
        client,
        users,
        monkeypatch,
        api_app,
        provider="openai",
        secret="sk-user-key-1234567890",
    )
    source = OpenAIModelsCatalog(
        MODEL_PROVIDERS["openai"],
        _FakeSecretStore(),
        transport=httpx.AsyncClient(transport=httpx.MockTransport(respond)),
        platform_key="sk-platform-key",
        stored=_NoPlatformRow(),
    )
    service = ModelCatalogService({"openai": source}, MODEL_PROVIDERS)
    await _store_listing(session, credential_id, service, "openai")
    api_app.dependency_overrides[get_model_catalogs] = lambda: service
    try:
        response = await client.get(
            f"/settings/credentials/{credential_id}/models",
            headers=as_user(users["contributor"]),
        )
    finally:
        api_app.dependency_overrides.pop(get_model_catalogs)

    assert response.status_code == 200, response.text
    assert seen == ["Bearer ci-test-secret"]
    items = response.json()["items"]
    assert [item["provider_model_id"] for item in items] == ["gpt-5.4"]


async def test_credential_models_queues_before_touching_the_database(
    client: httpx.AsyncClient,
    api_app,
    monkeypatch: pytest.MonkeyPatch,
    users: dict[str, str],
) -> None:
    """Codex security (PR 423 r6): a request parked behind the principal's slot
    has read nothing yet, so it holds no pool connection while it waits. Red
    before: read_credential ran, and checked a connection out, before the wait."""
    import asyncio

    from ge_api.routers import settings as settings_router

    class _ParkingSlot(asyncio.Semaphore):
        def __init__(self) -> None:
            super().__init__(1)
            self.parked = asyncio.Event()

        async def acquire(self) -> bool:
            self.parked.set()
            return await super().acquire()

    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_recorded_catalog_now())

    credential_id = await _register_cheaperinference_credential(
        client, users, monkeypatch, api_app
    )
    reads: list[UUID] = []
    real_read = settings_router.read_credential

    async def counting_read(session, *, credential_id, user_id):
        reads.append(credential_id)
        return await real_read(session, credential_id=credential_id, user_id=user_id)

    monkeypatch.setattr(settings_router, "read_credential", counting_read)
    slot = _ParkingSlot()
    await slot.acquire()  # the test holds the principal's one slot
    slot.parked.clear()  # only the request's own wait counts
    settings_router._LISTING_TENANT_SLOTS[users["contributor"]] = slot
    api_app.dependency_overrides[get_model_catalogs] = lambda: (
        _service_with_real_cheaperinference(respond)
    )
    try:
        request = asyncio.create_task(
            client.get(
                f"/settings/credentials/{credential_id}/models",
                headers=as_user(users["contributor"]),
            )
        )
        await asyncio.wait_for(slot.parked.wait(), timeout=5)
        await asyncio.sleep(0)
        assert reads == [], "parked behind the slot with a credential read already done"
        slot.release()
        response = await asyncio.wait_for(request, timeout=10)
    finally:
        api_app.dependency_overrides.pop(get_model_catalogs)
        settings_router._LISTING_TENANT_SLOTS.pop(users["contributor"], None)

    assert response.status_code == 200, response.text
    assert reads == [credential_id]


async def test_credential_models_answers_31_listings_in_a_minute(
    client: httpx.AsyncClient,
    api_app,
    monkeypatch: pytest.MonkeyPatch,
    users: dict[str, str],
) -> None:
    """41: no per-process window counts listings (Code rules 12, 13); one in flight per
    principal bounds them. Red before: the 31st in a minute was a 429."""

    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_recorded_catalog_now())

    credential_id = await _register_cheaperinference_credential(
        client, users, monkeypatch, api_app
    )
    api_app.dependency_overrides[get_model_catalogs] = lambda: (
        _service_with_real_cheaperinference(respond)
    )
    try:
        statuses = [
            (
                await client.get(
                    f"/settings/credentials/{credential_id}/models",
                    headers=as_user(users["contributor"]),
                )
            ).status_code
            for _ in range(31)
        ]
    finally:
        api_app.dependency_overrides.pop(get_model_catalogs)

    assert statuses == [200] * 31


class _EditDuringFetch:
    """A session whose first refresh finds an in-place edit committed while the
    provider was being listed: same id and health, a new key."""

    def __init__(self, new_ref: str) -> None:
        self._new_ref = new_ref
        self.refreshes = 0

    async def refresh(self, credential: Any) -> None:
        self.refreshes += 1
        if self.refreshes == 1:
            credential.secret_ref = self._new_ref


def _edited_credential() -> Any:
    from types import SimpleNamespace

    from ge_core.models.credential import CredentialKind, CredentialProvider

    return SimpleNamespace(
        credential_id=uuid4(),
        user_id="dev-contributor",
        provider=CredentialProvider.CHEAPERINFERENCE,
        kind=CredentialKind.API_KEY,
        secret_ref="vault:old-key",
    )


def test_a_credential_listing_follows_a_key_edited_mid_fetch(monkeypatch) -> None:
    import ge_api.services.model_catalogs as catalogs
    from ge_core.models.credential import CredentialHealth

    monkeypatch.setattr(
        catalogs, "credential_health", lambda *_a, **_k: CredentialHealth.VALID
    )
    monkeypatch.setattr(
        catalogs,
        "provider_for_credential",
        lambda *_a: MODEL_PROVIDERS["cheaperinference"],
    )

    class _Service:
        """An own-key listing that names the key it was read with."""

        providers = MODEL_PROVIDERS

        def reading(self, _stored_account):
            """This service: the fake lists no stored account."""
            return self

        def reads_stored_account(self, _provider_id):
            """No source of this fake reads a stored account list."""
            return False

        async def own_key_catalog(self, provider_id, *, credential, freshness):
            """The listing for the key the caller passed."""
            return f"listing for {credential.secret_ref}"

    credential = _edited_credential()
    session = _EditDuringFetch("vault:new-key")

    listed = asyncio.run(
        catalogs.credential_models_catalog(session, _Service(), credential)  # type: ignore[arg-type]
    )

    assert listed == "listing for vault:new-key"


async def _two_cheaperinference_keys(
    client: httpx.AsyncClient,
    api_app,
    session,
    monkeypatch: pytest.MonkeyPatch,
    users: dict[str, str],
) -> tuple[dict[str, UUID], list[str], ModelCatalogService]:
    """Register and store two keys' distinct lists; return ids, call log and service."""

    async def accept(*args, **kwargs):
        """Admit every registration, as the real check is not under test."""
        return None

    monkeypatch.setattr("ge_api.routers.settings.validate_credential_material", accept)
    api_app.state.services = dataclasses.replace(
        api_app.state.services,
        settings=api_app.state.services.settings.model_copy(
            update={"cheaperinference_byok_enabled": True}
        ),
    )
    secrets = {
        "first": "ci-private-key-A9x_Kd3Qw8Ex2mQw8Ex2m",
        "second": "ci-backup-key-B8y_Le4Rx9Fy3nRx9Fy3n",
    }
    models = {"first": "claude-opus-5", "second": "glm-5.3"}
    ids: dict[str, UUID] = {}
    for name, secret in secrets.items():
        created = await client.post(
            "/settings/credentials",
            json={
                "provider": "cheaperinference",
                "kind": "api_key",
                "label": f"{name}_cheaperinference",
                "secret": secret,
            },
            headers=as_user(users["contributor"]),
        )
        assert created.status_code == 201, created.text
        ids[name] = UUID(created.json()["credential_id"])
    asked: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """Each key's own account list, noting which key asked."""
        key = request.headers["authorization"].removeprefix("Bearer ")
        name = next(n for n, secret in secrets.items() if secret == key)
        asked.append(name)
        body = _recorded_catalog_now()
        body["data"] = [m for m in body["data"] if m["id"] == models[name]]
        return httpx.Response(200, json=body)

    source = CheaperInferenceModelsCatalog(
        MODEL_PROVIDERS["cheaperinference"],
        api_app.state.services.secrets,
        transport=httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    )
    service = ModelCatalogService({"cheaperinference": source}, MODEL_PROVIDERS)
    # Registration lists each key once and stores its own list.
    for name in ("first", "second"):
        await _store_listing(session, ids[name], service, "cheaperinference")
    asked.clear()
    return ids, asked, service


async def test_two_keys_of_one_provider_each_read_their_own_models(
    client: httpx.AsyncClient,
    api_app,
    session,
    monkeypatch: pytest.MonkeyPatch,
    users: dict[str, str],
) -> None:
    """Each key reads its own stored models without a live provider call."""

    ids, asked, service = await _two_cheaperinference_keys(
        client, api_app, session, monkeypatch, users
    )
    api_app.dependency_overrides[get_model_catalogs] = lambda: service
    try:
        listed = {
            name: await client.get(
                f"/settings/credentials/{ids[name]}/models",
                headers=as_user(users["contributor"]),
            )
            for name in ("first", "second")
        }
    finally:
        api_app.dependency_overrides.pop(get_model_catalogs)

    assert {n: r.status_code for n, r in listed.items()} == {
        "first": 200,
        "second": 200,
    }
    assert {
        name: [item["provider_model_id"] for item in response.json()["items"]]
        for name, response in listed.items()
    } == {"first": ["claude-opus-5"], "second": ["glm-5.3"]}
    assert asked == []


async def test_a_stored_account_read_answers_from_one_snapshot_of_its_group(
    client: httpx.AsyncClient,
    api_app,
    session,
    monkeypatch: pytest.MonkeyPatch,
    users: dict[str, str],
) -> None:
    """PR 2552: the other key re-listing the group after the owner was judged must not
    put its models on the key judged, so the owner and the list come from one read."""
    import ge_api.services.model_catalogs as catalogs
    from ge_api.db.tables import UserCredential

    ids, _asked, service = await _two_cheaperinference_keys(
        client, api_app, session, monkeypatch, users
    )
    real_read = catalogs.read_listing
    reads = 0

    async def relisted_on_second_read(read_session, **kwargs):
        """The group's row as stored, after the first key lists it again on read two."""
        nonlocal reads
        reads += 1
        if reads == 2:
            await _store_listing(session, ids["first"], service, "cheaperinference")
        return await real_read(read_session, **kwargs)

    monkeypatch.setattr(catalogs, "read_listing", relisted_on_second_read)
    credential = await session.get(UserCredential, ids["second"])
    provider = catalogs.provider_for_credential(service, credential)
    assert provider is not None

    stored = await catalogs.StoredAccountCatalogs(session).read(
        provider, catalogs.credential_ref(credential)
    )

    assert stored is not None
    assert reads == 1
    assert [model.provider_model_id for model in stored.models] == ["glm-5.3"]


@pytest.mark.parametrize("missing", [False, True])
async def test_a_failed_key_listing_does_not_hide_another_keys_stored_models(
    missing,
    client: httpx.AsyncClient,
    api_app,
    session,
    monkeypatch: pytest.MonkeyPatch,
    users: dict[str, str],
) -> None:
    """One key's failed listing cannot hide or replace the other key's stored list."""
    import sqlalchemy as sa

    from ge_api.db.tables import UserCliModels, UserCredential
    from ge_api.services.user_cli_models import ListingGroup, record_listing
    from ge_core.cli_listing import listing_provider_id
    from ge_core.models.credential import CredentialKind

    ids, asked, service = await _two_cheaperinference_keys(
        client, api_app, session, monkeypatch, users
    )
    user_id = (await session.get(UserCredential, ids["first"])).user_id
    await session.execute(sa.delete(UserCliModels))
    await record_listing(
        session,
        group=ListingGroup(
            user_id=user_id,
            harness=listing_provider_id(MODEL_PROVIDERS["cheaperinference"]),
            kind=CredentialKind.API_KEY,
        ),
        version="*",
        models=[],
        reason="provider_unavailable",
        reported_version=None,
    )
    await _store_listing(session, ids["second"], service, "cheaperinference")
    asked.clear()
    if not missing:
        await record_listing(
            session,
            group=ListingGroup(
                user_id=user_id,
                harness=listing_provider_id(MODEL_PROVIDERS["cheaperinference"]),
                kind=CredentialKind.API_KEY,
                sign_in=ids["first"],
            ),
            version="*",
            models=[],
            reason="provider_unavailable",
            reported_version=None,
        )
    await session.flush()
    api_app.dependency_overrides[get_model_catalogs] = lambda: service
    try:
        listed = {
            name: await client.get(
                f"/settings/credentials/{ids[name]}/models",
                headers=as_user(users["contributor"]),
            )
            for name in ("first", "second")
        }
    finally:
        api_app.dependency_overrides.pop(get_model_catalogs)

    assert {name: response.status_code for name, response in listed.items()} == {
        "first": 200,
        "second": 200,
    }
    assert {
        name: [item["provider_model_id"] for item in response.json()["items"]]
        for name, response in listed.items()
    } == {"first": [], "second": ["glm-5.3"]}
    assert listed["first"].json()["reason"] == (
        "listing" if missing else "provider_unavailable"
    )
    assert listed["second"].json()["reason"] is None
    assert asked == []


async def test_a_refused_key_reads_its_refusal_though_another_key_owns_the_list(
    client: httpx.AsyncClient,
    api_app,
    session,
    monkeypatch: pytest.MonkeyPatch,
    users: dict[str, str],
) -> None:
    """A refused key reads its refusal; the other key retains its own good list."""
    from ge_api.db.tables import UserCredential
    from ge_api.services.user_cli_models import ListingGroup, record_listing
    from ge_core.cli_listing import listing_provider_id
    from ge_core.models.credential import CredentialKind

    ids, asked, service = await _two_cheaperinference_keys(
        client, api_app, session, monkeypatch, users
    )
    user_id = (await session.get(UserCredential, ids["first"])).user_id
    await record_listing(
        session,
        group=ListingGroup(
            user_id=user_id,
            harness=listing_provider_id(MODEL_PROVIDERS["cheaperinference"]),
            kind=CredentialKind.API_KEY,
            sign_in=ids["first"],
        ),
        version="*",
        models=[],
        reason="credential_unusable",
        reported_version=None,
        refused=[ids["first"]],
    )
    await session.flush()
    api_app.dependency_overrides[get_model_catalogs] = lambda: service
    try:
        refused = await client.get(
            f"/settings/credentials/{ids['first']}/models",
            headers=as_user(users["contributor"]),
        )
        other = await client.get(
            f"/settings/credentials/{ids['second']}/models",
            headers=as_user(users["contributor"]),
        )
    finally:
        api_app.dependency_overrides.pop(get_model_catalogs)

    assert refused.status_code == 200, refused.text
    assert refused.json()["items"] == []
    assert refused.json()["reason"] == "credential_unusable"
    assert other.status_code == 200, other.text
    assert [item["provider_model_id"] for item in other.json()["items"]] == ["glm-5.3"]
    assert asked == []


@pytest.mark.parametrize(
    ("reads_stored", "expected"),
    [(True, "display_allow_stale"), (False, "admission_fresh")],
)
def test_a_credential_page_reads_a_stored_list_only_where_its_source_has_one(
    monkeypatch, reads_stored: bool, expected: str
) -> None:
    """PR 2552: OpenRouter's gateway source keeps its own cache and reads no stored
    account list, so it keeps the live read; only a stored-list source reads stale."""
    from types import SimpleNamespace

    import ge_api.services.model_catalogs as catalogs
    from ge_core.models.credential import (
        CredentialHealth,
        CredentialKind,
        CredentialProvider,
    )
    from ge_core.ports.model_gateway import (
        CatalogUnavailableReason,
        FreshnessRequirement,
    )

    monkeypatch.setattr(
        catalogs, "credential_health", lambda *_a, **_k: CredentialHealth.VALID
    )
    asked: list[FreshnessRequirement] = []

    class _Source:
        """A source that records how fresh each account read had to be."""

        has_stored_account = reads_stored

        def reading(self, _stored_account):
            """This source: it binds no stored account."""
            return self

        async def list_account_models(self, credential, freshness):
            """Record the freshness asked and list nothing."""
            asked.append(freshness)
            return catalogs.unavailable_catalog(
                MODEL_PROVIDERS["openrouter"],
                "openrouter",
                CatalogUnavailableReason.PROVIDER_UNAVAILABLE,
            )

    class _Session:
        """A session whose refresh leaves the credential as it was."""

        async def refresh(self, credential: Any) -> None:
            """No edit lands while the provider is listed."""

    credential = SimpleNamespace(
        credential_id=uuid4(),
        user_id="dev-contributor",
        provider=CredentialProvider.OPENROUTER,
        kind=CredentialKind.API_KEY,
        secret_ref="vault:key",
    )
    service = ModelCatalogService({"openrouter": _Source()}, MODEL_PROVIDERS)

    asyncio.run(
        catalogs.credential_models_catalog(_Session(), service, credential)  # type: ignore[arg-type]
    )

    assert [f.value for f in asked] == [expected]


def test_a_provider_listing_follows_a_key_edited_mid_fetch(monkeypatch) -> None:
    from types import SimpleNamespace

    import ge_api.services.model_catalogs as catalogs
    from ge_core.models.credential import CredentialHealth

    monkeypatch.setattr(
        catalogs, "credential_health", lambda *_a, **_k: CredentialHealth.VALID
    )
    credential = _edited_credential()

    async def listed_credentials(*_a, **_k):
        return [credential]

    monkeypatch.setattr(catalogs, "list_credentials", listed_credentials)
    monkeypatch.setattr(
        catalogs,
        "credential_scope",
        lambda *_a: SimpleNamespace(
            refs={"cheaperinference": catalogs.credential_ref(credential)},
            held={"cheaperinference": credential},
        ),
    )

    class _Service:
        providers = MODEL_PROVIDERS

        def reading(self, _stored_account):
            """This service: the fake lists no stored account."""
            return self

        def has_platform_key(self, _provider_id):
            return False

        async def catalog(self, provider_id, *, credential, freshness):
            return f"listing for {credential.secret_ref}"

    session = _EditDuringFetch("vault:new-key")

    listed = asyncio.run(
        catalogs.single_provider_catalog(
            session,  # type: ignore[arg-type]
            _Service(),  # type: ignore[arg-type]
            "cheaperinference",
            user_id="dev-contributor",
        )
    )

    assert listed == "listing for vault:new-key"


async def test_an_antigravity_credential_lists_its_own_account(
    client: httpx.AsyncClient, api_app, session, users: dict[str, str]
) -> None:
    """The agy row lists the subscription itself (2026-09-30): the per-credential
    listing reads the list the main VM recorded for that very sign-in."""
    import json

    # agy's token-file shape, stored verbatim by the vault; values are fake.
    token = {
        "token": {
            "access_token": "fake-access",
            "token_type": "Bearer",
            "refresh_token": "fake-refresh",
            "expiry": "2026-09-30T20:00:00Z",
        },
        "auth_method": "fake",
        "id_token": "fake.id.token",
    }
    created = await client.post(
        "/settings/credentials",
        json={
            "provider": "antigravity",
            "kind": "oauth_subscription",
            "label": "antigravity_subscription",
            "secret": json.dumps(token),
        },
        headers=as_user(users["contributor"]),
    )
    assert created.status_code == 201, created.text
    credential_id = created.json()["credential_id"]
    await seed_cli_listing(
        session,
        credential_id,
        harness="antigravity-cli",
        version="1.2.14",
        slugs=["gemini-3.8-flash-high"],
    )

    response = await client.get(
        f"/settings/credentials/{credential_id}/models",
        headers=as_user(users["contributor"]),
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["freshness"] == "fresh", body
    assert [item["provider_model_id"] for item in body["items"]] == [
        "gemini-3.8-flash-high"
    ]


async def test_a_new_stored_list_reaches_the_picker_with_no_provider_call(
    client, api_app, session, monkeypatch, users
) -> None:
    """The picker reads the group's stored list, so a sweep's new list shows at once
    and a page read never asks the provider."""
    from ge_api import deps

    asked: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """The provider's list: only the model it listed before the sweep."""
        asked.append(str(request.url))
        body = {"object": "list", "data": [{"id": "gpt-5.4"}]}
        return httpx.Response(200, json=body)

    adapter = functools.partial(
        OpenAIModelsCatalog,
        transport=httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    )
    build = deps.build_model_catalog_service
    # The app's own wiring, with the provider's transport swapped for the mock.
    monkeypatch.setattr(
        "ge_api.deps.build_model_catalog_service",
        lambda *args, **kwargs: build(
            *args, **{**kwargs, "http_adapters": {"openai": adapter}}
        ),
    )
    credential_id = await _register_cheaperinference_credential(
        client,
        users,
        monkeypatch,
        api_app,
        provider="openai",
        secret="sk-user-key-1234567890",
    )
    headers = as_user(users["contributor"])
    await seed_cli_listing(
        session, credential_id, harness="openai", version="*", slugs=["gpt-5.4"]
    )

    async def picker() -> list[str]:
        """The model ids the credential picker lists now."""
        response = await client.get(
            f"/settings/credentials/{credential_id}/models", headers=headers
        )
        assert response.status_code == 200, response.text
        return [item["provider_model_id"] for item in response.json()["items"]]

    before = await picker()
    refreshed = await client.post(
        f"/settings/credentials/{credential_id}/models/refresh", headers=headers
    )
    assert refreshed.status_code == 200, refreshed.text
    await seed_cli_listing(
        session, credential_id, harness="openai", version="*", slugs=["gpt-5.5"]
    )
    after = await picker()

    assert (before, after, asked) == (["gpt-5.4"], ["gpt-5.5"], [])


async def test_a_refused_key_with_a_queued_refresh_does_not_list_live(
    client, api_app, session, monkeypatch, users
):
    """A refused key stays pending until its queued refresh actually runs."""
    from ge_api.db.tables import UserCredential
    from ge_api.services.user_cli_models import (
        ListingGroup,
        record_listing,
        request_listing,
    )
    from ge_core.models.credential import CredentialKind

    ids, asked, service = await _two_cheaperinference_keys(
        client, api_app, session, monkeypatch, users
    )
    key = await session.get(UserCredential, ids["first"])
    await record_listing(
        session,
        group=ListingGroup(
            user_id=key.user_id,
            harness="cheaperinference",
            kind=CredentialKind.API_KEY,
            sign_in=key.credential_id,
        ),
        version="*",
        models=[],
        reason="credential_unusable",
        reported_version=None,
        refused=[key.credential_id],
    )
    await request_listing(
        session,
        user_id=key.user_id,
        harness="cheaperinference",
        kind=CredentialKind.API_KEY,
        version="*",
        asked=key.credential_id,
        sign_in=key.credential_id,
    )
    api_app.dependency_overrides[get_model_catalogs] = lambda: service
    try:
        response = await client.get(
            f"/settings/credentials/{ids['first']}/models",
            headers=as_user(users["contributor"]),
        )
    finally:
        api_app.dependency_overrides.pop(get_model_catalogs)
    assert response.status_code == 200
    assert response.json()["items"] == []
    assert response.json()["reason"] == "listing"
    assert asked == []

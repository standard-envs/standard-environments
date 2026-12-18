"""Gradiated's listing: the models a key can call, priced from Gradiated's catalog."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import httpx

from ge_cli_core.models.model_providers import MODEL_PROVIDERS, own_key_judge_model
from ge_cli_core.models.model_shapes import is_gradiated_model_id
from ge_core.adapters.provider_http_catalogs import (
    GRADIATED_PRICED_CATALOG,
    HTTP_CATALOG_ADAPTERS,
    GradiatedModelsCatalog,
)
from ge_core.models.credential import (
    CredentialHealth,
    CredentialKind,
    CredentialProvider,
)
from ge_core.models.market import CredentialSource
from ge_core.ports.model_gateway import (
    CatalogFreshness,
    CatalogUnavailableReason,
    FreshnessRequirement,
    ModelCredentialRef,
)

#: Three entries of the live priced catalog, recorded 2026-12-18: a serving chat
#: model, a decision model and a training-only base.
PRICED_BODY = (
    Path(__file__).parent / "fixtures" / "gradiated-priced-models-2026-12-18.json"
).read_bytes()
KEY = "grad_test_key"


class _SecretStore:
    """Hands back the one test key."""

    async def get(self, ref: str) -> str:
        """The stored key for *ref*."""
        assert ref == "vault/ref"
        return KEY


def _credential() -> ModelCredentialRef:
    """A saved Gradiated API key."""
    return ModelCredentialRef(
        credential_id=uuid4(),
        owner_id="dev-contributor",
        provider=CredentialProvider.GRADIATED,
        kind=CredentialKind.API_KEY,
        secret_ref="vault/ref",
        health=CredentialHealth.VALID,
        source=CredentialSource.BYO_API_KEY,
    )


def _key_listing(*ids: str) -> bytes:
    """`/v1/models` in the OpenAI list shape its API reference documents."""
    return json.dumps(
        {"object": "list", "data": [{"id": i, "object": "model"} for i in ids]}
    ).encode()


async def _list(handler) -> tuple:
    """List through *handler* and return the catalog and the requests it saw."""
    seen: list[httpx.Request] = []

    def record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    catalog = GradiatedModelsCatalog(
        MODEL_PROVIDERS["gradiated"],
        _SecretStore(),
        transport=httpx.AsyncClient(transport=httpx.MockTransport(record)),
    )
    result = await catalog.list_models(
        _credential(), FreshnessRequirement.DISPLAY_ALLOW_STALE
    )
    return result, seen


async def test_a_key_lists_its_chat_models_priced_from_the_catalog() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == GRADIATED_PRICED_CATALOG:
            return httpx.Response(200, content=PRICED_BODY)
        return httpx.Response(
            200,
            content=_key_listing(
                "Qwen/Qwen3.8-27B", "gradiated/linden-1", "Qwen/Qwen3-0.6B"
            ),
        )

    result, seen = await _list(handler)

    key_read = next(r for r in seen if str(r.url) != GRADIATED_PRICED_CATALOG)
    assert str(key_read.url) == "https://api.gradiated.com/v1/models"
    assert key_read.headers["authorization"] == f"Bearer {KEY}"
    priced_read = next(r for r in seen if str(r.url) == GRADIATED_PRICED_CATALOG)
    assert "authorization" not in priced_read.headers
    assert result.freshness is CatalogFreshness.FRESH
    # The decision model and the training-only base serve no chat call.
    [model] = result.models
    assert model.harbor_model_name == "gradiated/Qwen/Qwen3.8-27B"
    assert model.context_length == 32768
    assert model.efforts == ("none", "low", "medium", "xhigh")
    assert model.price is not None
    # The catalog lists 40, 2300 and 20: USD per billion tokens.
    assert model.price.input_usd_per_token == Decimal("0.00000004")
    assert model.price.output_usd_per_token == Decimal("0.0000023")
    assert model.price.input_cache_read_usd_per_token == Decimal("0.00000002")


async def test_a_model_only_the_key_lists_stays_selectable_unpriced() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == GRADIATED_PRICED_CATALOG:
            return httpx.Response(200, content=PRICED_BODY)
        return httpx.Response(200, content=_key_listing("my-org/qwen-team-sft"))

    result, _ = await _list(handler)

    [model] = result.models
    assert model.harbor_model_name == "gradiated/my-org/qwen-team-sft"
    assert model.price is None


async def test_a_refused_key_is_credential_unusable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == GRADIATED_PRICED_CATALOG:
            return httpx.Response(200, content=PRICED_BODY)
        return httpx.Response(401, json={"error": {"code": "invalid_api_key"}})

    result, _ = await _list(handler)

    assert result.freshness is CatalogFreshness.UNAVAILABLE
    assert result.reason is CatalogUnavailableReason.CREDENTIAL_UNUSABLE


async def test_a_repeated_catalog_cursor_is_an_invalid_response() -> None:
    looping = json.dumps({"data": [], "next_cursor": "same"}).encode()

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url).startswith(GRADIATED_PRICED_CATALOG):
            return httpx.Response(200, content=looping)
        return httpx.Response(200, content=_key_listing("Qwen/Qwen3.8-27B"))

    result, _ = await _list(handler)

    assert result.reason is CatalogUnavailableReason.INVALID_RESPONSE


def test_the_row_routes_a_saved_key_through_the_gateway() -> None:
    row = MODEL_PROVIDERS["gradiated"]
    assert HTTP_CATALOG_ADAPTERS["gradiated"] is GradiatedModelsCatalog
    assert row.upstream is not None
    assert row.upstream.api_base == "https://api.gradiated.com/v1"
    assert row.upstream.litellm_provider == "openai"
    assert is_gradiated_model_id("Qwen/Qwen3.8-27B")
    assert not is_gradiated_model_id("grad_live_key")
    assert not is_gradiated_model_id("/leading-slash")
    # An author-namespaced id keeps its second slash through the judge route.
    assert own_key_judge_model("openai/byok/gradiated/Qwen/Qwen3.8-27B") == (
        "Qwen/Qwen3.8-27B"
    )

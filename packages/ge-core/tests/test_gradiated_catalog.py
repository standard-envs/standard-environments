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
        """Keep *request*, then answer it through *handler*."""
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
    """Only serving chat models are listed, each priced per token from the catalog."""

    def handler(request: httpx.Request) -> httpx.Response:
        """Answer the catalog and key reads."""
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
    """A deployed fine-tune missing from the catalog is still listed, unpriced."""

    def handler(request: httpx.Request) -> httpx.Response:
        """Answer the catalog and key reads."""
        if str(request.url) == GRADIATED_PRICED_CATALOG:
            return httpx.Response(200, content=PRICED_BODY)
        return httpx.Response(200, content=_key_listing("my-org/qwen-team-sft"))

    result, _ = await _list(handler)

    [model] = result.models
    assert model.harbor_model_name == "gradiated/my-org/qwen-team-sft"
    assert model.price is None


async def test_a_refused_key_is_credential_unusable() -> None:
    """A 401 on the key's own listing marks the key unusable."""

    def handler(request: httpx.Request) -> httpx.Response:
        """Answer the catalog and key reads."""
        if str(request.url) == GRADIATED_PRICED_CATALOG:
            return httpx.Response(200, content=PRICED_BODY)
        return httpx.Response(401, json={"error": {"code": "invalid_api_key"}})

    result, _ = await _list(handler)

    assert result.freshness is CatalogFreshness.UNAVAILABLE
    assert result.reason is CatalogUnavailableReason.CREDENTIAL_UNUSABLE


async def test_a_repeated_catalog_cursor_stops_and_lists_unpriced() -> None:
    """A catalog repeating its cursor is not followed again; the key's models stay."""
    looping = json.dumps({"data": [], "next_cursor": "same"}).encode()

    def handler(request: httpx.Request) -> httpx.Response:
        """Answer the catalog and key reads."""
        if str(request.url).startswith(GRADIATED_PRICED_CATALOG):
            return httpx.Response(200, content=looping)
        return httpx.Response(200, content=_key_listing("Qwen/Qwen3.8-27B"))

    result, seen = await _list(handler)

    assert sum(str(r.url).startswith(GRADIATED_PRICED_CATALOG) for r in seen) == 2
    [model] = result.models
    assert model.price is None


def test_the_row_routes_a_saved_key_through_the_gateway() -> None:
    """The row reaches Gradiated through the gateway's OpenAI entry."""
    row = MODEL_PROVIDERS["gradiated"]
    assert HTTP_CATALOG_ADAPTERS["gradiated"] is GradiatedModelsCatalog
    assert row.upstream is not None
    assert row.upstream.api_base == "https://api.gradiated.com/v1"
    assert row.upstream.litellm_provider == "openai"
    assert is_gradiated_model_id("Qwen/Qwen3.8-27B")
    assert not is_gradiated_model_id("grad_AbCdEf0123456789xyz")
    assert not is_gradiated_model_id("/leading-slash")
    # An author-namespaced id keeps its second slash through the judge route.
    assert own_key_judge_model("openai/byok/gradiated/Qwen/Qwen3.8-27B") == (
        "Qwen/Qwen3.8-27B"
    )


def _priced(entries: list[dict]) -> bytes:
    """A one-page priced catalog holding *entries*."""
    return json.dumps({"data": entries, "next_cursor": None}).encode()


def _chat_entry(model_id: str, **overrides) -> dict:
    """A serving chat entry shaped as the live catalog writes it."""
    entry = json.loads(PRICED_BODY)["data"]
    base = next(e for e in entry if e["id"] == "Qwen/Qwen3.8-27B")
    return {**base, "id": model_id, **overrides}


async def test_a_failing_public_catalog_lists_the_key_models_unpriced() -> None:
    """A 403 on the keyless catalog never marks a working key unusable."""

    def handler(request: httpx.Request) -> httpx.Response:
        """Refuse the catalog, answer the key's listing."""
        if str(request.url) == GRADIATED_PRICED_CATALOG:
            return httpx.Response(403)
        return httpx.Response(200, content=_key_listing("Qwen/Qwen3.8-27B"))

    result, _ = await _list(handler)

    assert result.freshness is CatalogFreshness.FRESH
    [model] = result.models
    assert model.provider_model_id == "Qwen/Qwen3.8-27B"
    assert model.price is None


async def test_an_unreachable_public_catalog_lists_the_key_models_unpriced() -> None:
    """A connection error on the keyless catalog keeps the key's models listed."""

    def handler(request: httpx.Request) -> httpx.Response:
        """Drop the catalog connection, answer the key's listing."""
        if str(request.url) == GRADIATED_PRICED_CATALOG:
            raise httpx.ConnectError("unreachable", request=request)
        return httpx.Response(200, content=_key_listing("Qwen/Qwen3.8-27B"))

    result, _ = await _list(handler)

    assert result.freshness is CatalogFreshness.FRESH
    [model] = result.models
    assert model.provider_model_id == "Qwen/Qwen3.8-27B"
    assert model.price is None


async def test_a_boolean_or_infinite_cost_leaves_the_model_unpriced() -> None:
    """A `true` or `Infinity` cost is no price, and never aborts the listing."""
    flagged = _chat_entry("Qwen/Qwen3.8-27B")
    flagged["properties"]["input_modalities"][0]["pricing"][0]["cost"] = True
    endless = _chat_entry("Qwen/Qwen3-0.6B")
    endless["properties"]["output_modalities"][0]["pricing"][0]["cost"] = float("inf")
    unset = _chat_entry("Qwen/Qwen3-8B")
    unset["properties"]["input_modalities"][0]["pricing"][0]["cost"] = float("nan")
    ids = ("Qwen/Qwen3.8-27B", "Qwen/Qwen3-0.6B", "Qwen/Qwen3-8B")

    def handler(request: httpx.Request) -> httpx.Response:
        """Serve the malformed catalog and the key's listing."""
        if str(request.url) == GRADIATED_PRICED_CATALOG:
            return httpx.Response(200, content=_priced([flagged, endless, unset]))
        return httpx.Response(200, content=_key_listing(*ids))

    result, _ = await _list(handler)

    assert result.freshness is CatalogFreshness.FRESH
    assert [m.price for m in result.models] == [None, None, None]


async def test_an_out_of_range_cost_lists_the_model_unpriced() -> None:
    """A cost past float range or ModelPrice's bound leaves the model unpriced."""
    entry = _chat_entry("Qwen/Qwen3.8-27B")
    entry["properties"]["input_modalities"][0]["pricing"][0]["cost"] = 10**400

    def handler(request: httpx.Request) -> httpx.Response:
        """Serve the oversized cost and the key's listing."""
        if str(request.url) == GRADIATED_PRICED_CATALOG:
            return httpx.Response(200, content=_priced([entry]))
        return httpx.Response(200, content=_key_listing("Qwen/Qwen3.8-27B"))

    result, _ = await _list(handler)

    assert result.freshness is CatalogFreshness.FRESH
    [model] = result.models
    assert model.provider_model_id == "Qwen/Qwen3.8-27B"
    assert model.price is None


async def test_a_long_fractional_cost_rounds_up_instead_of_failing() -> None:
    """A float-noise cost is rounded up to the stored scale, never a crash."""
    entry = _chat_entry("Qwen/Qwen3.8-27B")
    entry["properties"]["input_modalities"][0]["pricing"][0]["cost"] = (
        0.30000000000000004
    )

    def handler(request: httpx.Request) -> httpx.Response:
        """Serve the noisy catalog and the key's listing."""
        if str(request.url) == GRADIATED_PRICED_CATALOG:
            return httpx.Response(200, content=_priced([entry]))
        return httpx.Response(200, content=_key_listing("Qwen/Qwen3.8-27B"))

    result, _ = await _list(handler)

    [model] = result.models
    assert model.price is not None
    assert model.price.input_usd_per_token == Decimal("0.000000000300000001")


async def test_an_unavailable_serving_model_is_not_listed() -> None:
    """A serving chat model the catalog marks unavailable is left out."""
    entry = _chat_entry("z-ai/glm-5.4", status="unavailable")

    def handler(request: httpx.Request) -> httpx.Response:
        """Serve one unavailable model in both listings."""
        if str(request.url) == GRADIATED_PRICED_CATALOG:
            return httpx.Response(200, content=_priced([entry]))
        return httpx.Response(200, content=_key_listing("z-ai/glm-5.4"))

    result, _ = await _list(handler)

    assert result.models == ()


def test_a_grad_underscore_inside_a_name_is_not_a_key() -> None:
    """Only a key-shaped `grad_` token is refused, so ordinary names stay."""
    assert is_gradiated_model_id("my-org/undergrad_math-sft")
    assert is_gradiated_model_id("lab/grad_v2")
    assert not is_gradiated_model_id("my-org/grad_AbCdEf0123456789xyz")

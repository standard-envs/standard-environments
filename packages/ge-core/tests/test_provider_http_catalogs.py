"""191: Anthropic, OpenAI, and Google direct-API-key model catalogs.

Every behaviour here is net new (the module did not exist before this ticket),
so each test fails with a `ModuleNotFoundError`/`ImportError` before the
change and passes after it.
"""

from __future__ import annotations

import json
from uuid import uuid4

import httpx

from ge_core.adapters.provider_http_catalogs import (
    AnthropicModelsCatalog,
    GoogleModelsCatalog,
    OpenAIModelsCatalog,
)
from ge_core.models.credential import (
    CredentialHealth,
    CredentialKind,
    CredentialProvider,
)
from ge_core.models.market import CredentialSource
from ge_core.models.model_providers import MODEL_PROVIDERS
from ge_core.ports.model_gateway import (
    CatalogFreshness,
    CatalogUnavailableReason,
    FreshnessRequirement,
    ModelCredentialRef,
)


class _SecretStore:
    def __init__(self, secret: str = "the-stored-key") -> None:
        self._secret = secret

    async def get(self, ref: str) -> str:
        assert ref == "vault/ref"
        return self._secret

    async def put(self, secret: str) -> str:  # pragma: no cover - unused
        raise NotImplementedError

    async def delete(self, ref: str) -> None:  # pragma: no cover - unused
        raise NotImplementedError


def _credential(provider: CredentialProvider) -> ModelCredentialRef:
    return ModelCredentialRef(
        credential_id=uuid4(),
        owner_id="dev-contributor",
        provider=provider,
        kind=CredentialKind.API_KEY,
        secret_ref="vault/ref",
        health=CredentialHealth.VALID,
        source=CredentialSource.BYO_API_KEY,
    )


def _client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


# --- Anthropic: fixture shape cited from the lane-191 brief (a recorded
# `GET https://api.anthropic.com/v1/models` response body). ------------------


def _anthropic_page(models: list[str], *, has_more: bool, last_id: str | None) -> bytes:
    return json.dumps(
        {
            "data": [
                {
                    "id": model,
                    "display_name": model.replace("-", " ").title(),
                    "created_at": "2026-01-01T00:00:00Z",
                    "type": "model",
                }
                for model in models
            ],
            "has_more": has_more,
            "first_id": models[0] if models else None,
            "last_id": last_id,
        }
    ).encode()


async def test_anthropic_catalog_requires_x_api_key_header() -> None:
    seen_headers: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.update(request.headers)
        return httpx.Response(
            200,
            content=_anthropic_page(["claude-sonnet-5"], has_more=False, last_id=None),
        )

    provider = MODEL_PROVIDERS["claude-code"]
    catalog = AnthropicModelsCatalog(
        provider, _SecretStore("sk-ant-live"), transport=_client(handler)
    )
    result = await catalog.list_models(
        _credential(CredentialProvider.ANTHROPIC),
        FreshnessRequirement.DISPLAY_ALLOW_STALE,
    )

    assert seen_headers["x-api-key"] == "sk-ant-live"
    assert seen_headers["anthropic-version"]
    assert result.freshness is CatalogFreshness.FRESH
    assert [m.provider_model_id for m in result.models] == ["claude-sonnet-5"]
    assert result.models[0].harbor_model_name == "anthropic/claude-sonnet-5"
    assert result.observed_at is not None


async def test_anthropic_catalog_paginates_by_has_more_and_after_id() -> None:
    calls: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        after_id = request.url.params.get("after_id")
        calls.append(after_id)
        if after_id is None:
            return httpx.Response(
                200,
                content=_anthropic_page(
                    ["claude-sonnet-5"], has_more=True, last_id="claude-sonnet-5"
                ),
            )
        assert after_id == "claude-sonnet-5"
        return httpx.Response(
            200,
            content=_anthropic_page(["claude-opus-5"], has_more=False, last_id=None),
        )

    provider = MODEL_PROVIDERS["claude-code"]
    catalog = AnthropicModelsCatalog(
        provider, _SecretStore(), transport=_client(handler)
    )
    result = await catalog.list_models(
        _credential(CredentialProvider.ANTHROPIC),
        FreshnessRequirement.DISPLAY_ALLOW_STALE,
    )

    assert calls == [None, "claude-sonnet-5"]
    assert sorted(m.provider_model_id for m in result.models) == [
        "claude-opus-5",
        "claude-sonnet-5",
    ]


async def test_anthropic_catalog_401_is_credential_unusable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, content=b"{}")

    provider = MODEL_PROVIDERS["claude-code"]
    catalog = AnthropicModelsCatalog(
        provider, _SecretStore(), transport=_client(handler)
    )
    result = await catalog.list_models(
        _credential(CredentialProvider.ANTHROPIC),
        FreshnessRequirement.DISPLAY_ALLOW_STALE,
    )

    assert result.freshness is CatalogFreshness.UNAVAILABLE
    assert result.reason is CatalogUnavailableReason.CREDENTIAL_UNUSABLE
    assert result.models == ()


async def test_no_platform_key_and_no_credential_lists_nothing_and_says_why() -> None:
    """191 acceptance: "with no key, it lists nothing and says why"; round-1
    finding 1 distinguishes this from the caller's own credential failing."""
    provider = MODEL_PROVIDERS["claude-code"]
    catalog = AnthropicModelsCatalog(provider, _SecretStore())
    result = await catalog.list_models(None, FreshnessRequirement.DISPLAY_ALLOW_STALE)

    assert result.models == ()
    assert result.reason is CatalogUnavailableReason.PLATFORM_KEY_MISSING


async def test_platform_key_serves_even_a_credential_less_caller() -> None:
    """191 scope ruling: the operator's key enumerates once for everyone."""
    seen: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("x-api-key"))
        return httpx.Response(
            200,
            content=_anthropic_page(["claude-sonnet-5"], has_more=False, last_id=None),
        )

    provider = MODEL_PROVIDERS["claude-code"]
    catalog = AnthropicModelsCatalog(
        provider,
        _SecretStore(),
        transport=_client(handler),
        platform_key="sk-ant-operator",
    )
    result = await catalog.list_models(None, FreshnessRequirement.DISPLAY_ALLOW_STALE)

    assert seen == ["sk-ant-operator"]
    assert result.credential_id is None
    assert [m.provider_model_id for m in result.models] == ["claude-sonnet-5"]


async def test_platform_key_is_cached_once_regardless_of_caller() -> None:
    """191: two different users' reads trigger exactly one HTTP fetch."""
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            200,
            content=_anthropic_page(["claude-sonnet-5"], has_more=False, last_id=None),
        )

    provider = MODEL_PROVIDERS["claude-code"]
    catalog = AnthropicModelsCatalog(
        provider,
        _SecretStore(),
        transport=_client(handler),
        platform_key="sk-ant-operator",
    )
    first_user = _credential(CredentialProvider.ANTHROPIC)
    second_user = _credential(CredentialProvider.ANTHROPIC)

    await catalog.list_models(first_user, FreshnessRequirement.DISPLAY_ALLOW_STALE)
    await catalog.list_models(second_user, FreshnessRequirement.DISPLAY_ALLOW_STALE)

    assert calls == 1


async def test_anthropic_catalog_caches_until_ttl_and_refresh_now_clears_it() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            200,
            content=_anthropic_page(["claude-sonnet-5"], has_more=False, last_id=None),
        )

    provider = MODEL_PROVIDERS["claude-code"]
    catalog = AnthropicModelsCatalog(
        provider, _SecretStore(), transport=_client(handler), refresh_seconds=3600
    )
    credential = _credential(CredentialProvider.ANTHROPIC)

    await catalog.list_models(credential, FreshnessRequirement.DISPLAY_ALLOW_STALE)
    await catalog.list_models(credential, FreshnessRequirement.DISPLAY_ALLOW_STALE)
    assert calls == 1

    catalog.clear_cache()
    await catalog.list_models(credential, FreshnessRequirement.DISPLAY_ALLOW_STALE)
    assert calls == 2


# --- OpenAI: fixture shape cited from the lane-191 brief. --------------------


async def test_openai_catalog_filters_to_chat_capable_ids() -> None:
    body = json.dumps(
        {
            "object": "list",
            "data": [
                {"id": "gpt-5.4", "object": "model"},
                {"id": "text-embedding-3-small", "object": "model"},
                {"id": "whisper-1", "object": "model"},
                {"id": "dall-e-3", "object": "model"},
            ],
        }
    ).encode()
    seen_auth: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen_auth.update(request.headers)
        return httpx.Response(200, content=body)

    provider = MODEL_PROVIDERS["openai"]
    catalog = OpenAIModelsCatalog(
        provider, _SecretStore("sk-oai-live"), transport=_client(handler)
    )
    result = await catalog.list_models(
        _credential(CredentialProvider.OPENAI), FreshnessRequirement.DISPLAY_ALLOW_STALE
    )

    assert seen_auth["authorization"] == "Bearer sk-oai-live"
    assert [m.provider_model_id for m in result.models] == ["gpt-5.4"]
    assert result.models[0].harbor_model_name == "openai/gpt-5.4"


# --- Google: fixture shape cited from the lane-191 brief. --------------------


async def test_google_catalog_filters_to_generate_content_and_strips_prefix() -> None:
    body = json.dumps(
        {
            "models": [
                {
                    "name": "models/gemini-3.1-pro",
                    "displayName": "Gemini 3.1 Pro",
                    "supportedGenerationMethods": ["generateContent"],
                },
                {
                    "name": "models/embedding-001",
                    "displayName": "Embedding 001",
                    "supportedGenerationMethods": ["embedContent"],
                },
            ]
        }
    ).encode()
    seen_params: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen_params.update(dict(request.url.params))
        return httpx.Response(200, content=body)

    provider = MODEL_PROVIDERS["google"]
    catalog = GoogleModelsCatalog(
        provider, _SecretStore("goog-live-key"), transport=_client(handler)
    )
    result = await catalog.list_models(
        _credential(CredentialProvider.GOOGLE), FreshnessRequirement.DISPLAY_ALLOW_STALE
    )

    assert seen_params["key"] == "goog-live-key"
    assert [m.provider_model_id for m in result.models] == ["gemini-3.1-pro"]
    assert result.models[0].harbor_model_name == "google/gemini-3.1-pro"

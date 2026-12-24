"""191: Anthropic, OpenAI, and Google direct-API-key model catalogs.

Every behaviour here is net new (the module did not exist before this ticket),
so each test fails with a `ModuleNotFoundError`/`ImportError` before the
change and passes after it.
"""

from __future__ import annotations

import dataclasses
import json
from datetime import UTC, datetime, timedelta, tzinfo
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Self
from uuid import uuid4

import httpx
import pytest

from ge_cli_core.models.model_providers import MODEL_PROVIDERS, DeliveryMode
from ge_core.adapters.model_catalogs import GatewayCatalogSource, ModelCatalogService
from ge_core.adapters.provider_http_catalogs import (
    HTTP_CATALOG_ADAPTERS,
    AnthropicModelsCatalog,
    CheaperInferenceModelsCatalog,
    GoogleModelsCatalog,
    GrokModelsCatalog,
    OpenAICompatibleModelsCatalog,
    OpenAIModelsCatalog,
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


def _credential(
    provider: CredentialProvider, *, kind: CredentialKind = CredentialKind.API_KEY
) -> ModelCredentialRef:
    return ModelCredentialRef(
        credential_id=uuid4(),
        owner_id="dev-contributor",
        provider=provider,
        kind=kind,
        secret_ref="vault/ref",
        health=CredentialHealth.VALID,
        source=(
            CredentialSource.BYO_OAUTH
            if kind is CredentialKind.OAUTH_SUBSCRIPTION
            else CredentialSource.BYO_API_KEY
        ),
    )


def _client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _cheaperinference_body(
    model_ids: list[str], *, pricing_checked_at: datetime | None = None
) -> bytes:
    return json.dumps(
        {
            "pricing_version": "2026-09-11",
            "pricing_checked_at": (
                pricing_checked_at or datetime(2026, 9, 11, 12, tzinfo=UTC)
            ).isoformat(),
            "data": [
                {
                    "id": model_id,
                    "type": "text",
                    "endpoint": "/v1/chat/completions",
                    "context_length": 128_000,
                    "capabilities": {"streaming": True},
                    "pricing": {
                        "currency": "USD",
                        "input_per_million": "0.085",
                        "output_per_million": "0.34",
                    },
                }
                for model_id in model_ids
            ],
        }
    ).encode()


#: 192: a real recorded `GET /v1/models` response, obtained with the Claude
#: Code OAuth token (ticket 192 fixture) -- 11 models, extra fields ignored.
_ANTHROPIC_OAUTH_FIXTURE = (
    Path(__file__).resolve().parents[3]
    / "packages/ge-core/tests/fixtures/anthropic-v1-models-oauth-2026-09-08.json"
)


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


@pytest.mark.parametrize("platform_key", ["sk-ant-operator", None])
async def test_a_read_lists_live_each_time_and_keeps_no_copy(
    platform_key: str | None,
) -> None:
    """A platform-key or credential read asks the provider every
    time, so a list the provider changed shows on the next read with no clear step."""
    served = ["claude-sonnet-5"]

    def handler(request: httpx.Request) -> httpx.Response:
        """The provider's list as it stands now."""
        return httpx.Response(
            200, content=_anthropic_page(served, has_more=False, last_id=None)
        )

    catalog = AnthropicModelsCatalog(
        MODEL_PROVIDERS["claude-code"],
        _SecretStore(),
        transport=_client(handler),
        platform_key=platform_key,
    )
    credential = _credential(CredentialProvider.ANTHROPIC)

    async def listed() -> list[str]:
        """The model ids this adapter lists now."""
        result = await catalog.list_models(
            credential, FreshnessRequirement.DISPLAY_ALLOW_STALE
        )
        return [model.provider_model_id for model in result.models]

    before = await listed()
    served[:] = ["claude-sonnet-5.1"]
    after = await listed()

    assert (before, after) == (["claude-sonnet-5"], ["claude-sonnet-5.1"])


@pytest.mark.parametrize(
    ("adapter", "provider_id"),
    [
        (AnthropicModelsCatalog, "claude-code"),
        (OpenAIModelsCatalog, "openai"),
        (GoogleModelsCatalog, "google"),
    ],
)
async def test_a_page_read_before_the_first_sync_asks_no_provider(
    adapter: type[AnthropicModelsCatalog | OpenAIModelsCatalog | GoogleModelsCatalog],
    provider_id: str,
) -> None:
    """PR 2552 review: with a platform key and no stored row yet, a page read answers
    provider_unavailable and sends no request, so each view cannot spend quota."""

    class _NoRow:
        """A platform catalog before the first sync wrote its row."""

        async def read(self) -> None:
            """No stored snapshot."""
            return None

    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Note the request; a page read must send none."""
        sent.append(request)
        return httpx.Response(200, content=b"{}")

    catalog = adapter(
        MODEL_PROVIDERS[provider_id],
        _SecretStore("sk-operator"),
        transport=_client(handler),
        platform_key="sk-operator",
        stored=_NoRow(),
    )
    result = await catalog.list_models(None, FreshnessRequirement.DISPLAY_ALLOW_STALE)

    assert (result.reason, result.models, sent) == (
        CatalogUnavailableReason.PROVIDER_UNAVAILABLE,
        (),
        [],
    )


async def test_only_a_source_that_binds_a_stored_account_reads_one() -> None:
    """PR 2552: a credential page read takes a stored list only where its source can
    bind one, so a gateway source with its own cache keeps its live read."""

    class _Stored:
        """A stored account reader that finds nothing."""

        async def read(self, provider, credential):
            """No stored list."""
            return None

    class _Gateway:
        """A source that keeps its own cache and has no `reading` to bind."""

    service = ModelCatalogService(
        {
            "claude-code": AnthropicModelsCatalog(
                MODEL_PROVIDERS["claude-code"],
                _SecretStore(),
                transport=_client(lambda request: httpx.Response(500)),
            ),
            "openrouter": _Gateway(),
        },
        MODEL_PROVIDERS,
    )
    bound = service.reading(_Stored())

    assert [
        (
            view.reads_stored_account("claude-code"),
            view.reads_stored_account("openrouter"),
        )
        for view in (service, bound)
    ] == [(False, False), (True, False)]
    assert bound.reads_stored_account("not-a-provider") is False


async def test_only_a_stored_public_list_changes_its_reader() -> None:
    """STA-1547: a request reads each stored public list its own way; a source without
    one keeps its live read, and the app's own service keeps its reader."""

    class _Row:
        """A stored list read one way, which counts its reads."""

        def __init__(self) -> None:
            """No read yet."""
            self.reads = 0

        async def read(self) -> None:
            """No stored snapshot."""
            self.reads += 1

    def direct(provider_id: str, stored: _Row | None) -> AnthropicModelsCatalog:
        """*provider_id*'s adapter with the platform's key, over *stored*."""
        return AnthropicModelsCatalog(
            MODEL_PROVIDERS[provider_id],
            _SecretStore("sk-operator"),
            transport=_client(lambda request: httpx.Response(500)),
            platform_key="sk-operator",
            stored=stored,
        )

    app, request, asked = _Row(), _Row(), []
    live = direct("codex", None)
    service = ModelCatalogService(
        {
            "claude-code": direct("claude-code", app),
            "openrouter": GatewayCatalogSource(
                MODEL_PROVIDERS["openrouter"], SimpleNamespace(), app
            ),
            "codex": live,
        },
        MODEL_PROVIDERS,
    )
    bound = service.reading_public(
        lambda provider: asked.append(provider.id) or request
    )

    assert sorted(asked) == ["claude-code", "openrouter"]
    assert bound._sources["codex"] is live
    for provider_id in asked:
        await bound.catalog(provider_id)
    assert (app.reads, request.reads) == (0, 2)
    for provider_id in asked:
        await service.catalog(provider_id)
    assert (app.reads, request.reads) == (2, 2)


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


# --- DeepSeek (460): the recorded live `GET /models` body, 2026-09-22. ------

DEEPSEEK_MODELS_BODY = (
    Path(__file__).parent / "fixtures" / "deepseek-models-2026-09-22.json"
).read_bytes()


async def test_deepseek_catalog_reads_the_recorded_models_body() -> None:
    seen_requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append(request)
        return httpx.Response(200, content=DEEPSEEK_MODELS_BODY)

    catalog = OpenAICompatibleModelsCatalog(
        MODEL_PROVIDERS["deepseek"],
        _SecretStore("sk-deepseek-live"),
        transport=_client(handler),
    )
    result = await catalog.list_models(
        _credential(CredentialProvider.DEEPSEEK),
        FreshnessRequirement.DISPLAY_ALLOW_STALE,
    )

    assert str(seen_requests[0].url) == "https://api.deepseek.com/models"
    assert seen_requests[0].headers["authorization"] == "Bearer sk-deepseek-live"
    assert result.freshness is CatalogFreshness.FRESH
    assert [
        (m.provider_model_id, m.harbor_model_name, m.display_name)
        for m in result.models
    ] == [
        ("deepseek-flash", "deepseek/deepseek-flash", "DeepSeek-V4.1-Flash"),
        ("deepseek-v4-pro", "deepseek/deepseek-v4-pro", "DeepSeek-V4-Pro"),
    ]
    assert all(m.efforts == ("low", "high", "max") for m in result.models)
    assert all(m.default_effort == "high" for m in result.models)
    # The page offers a gateway route's tiers only to a row naming its provider.
    assert {m.provider for m in result.models} == {"deepseek"}
    # Peak cache-hit rates from DeepSeek's pricing page, read 2026-10-18.
    assert [m.price.input_cache_read_usd_per_token for m in result.models] == [
        Decimal("0.006") / 1_000_000,
        Decimal("0.044") / 1_000_000,
    ]


async def test_deepseek_catalog_rejects_secret_reflection() -> None:
    """PR 476 round 5 (Codex): a 200 that echoes the key must not reach the
    roster, as the CheaperInference normalizer already refuses."""
    secret = "sk-deepseek-reflected-key"
    document = json.loads(DEEPSEEK_MODELS_BODY)
    document["data"][0]["name"] = secret

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=document)

    catalog = OpenAICompatibleModelsCatalog(
        MODEL_PROVIDERS["deepseek"], _SecretStore(secret), transport=_client(handler)
    )
    result = await catalog.list_models(
        _credential(CredentialProvider.DEEPSEEK),
        FreshnessRequirement.DISPLAY_ALLOW_STALE,
    )

    assert result.models == ()
    assert result.reason is CatalogUnavailableReason.INVALID_RESPONSE
    assert secret not in repr(result)


async def test_deepseek_catalog_prices_each_model_from_the_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both prices count as current on 2026-12-23: the rows were re-read by then."""
    from ge_core.adapters import provider_http_catalogs

    row = MODEL_PROVIDERS["deepseek"]
    #: The day after the row's re-read, and never before the 2026-12-23 one.
    fixed_now = max(
        row.static_prices[0].verified_at + timedelta(days=1),
        datetime(2026, 12, 23, tzinfo=UTC),
    )

    class FixedDateTime(datetime):
        """Hold the catalog clock inside the row's verification window."""

        @classmethod
        def now(cls, tz: tzinfo | None = None) -> Self:
            """Return the fixed instant."""
            assert tz is not None
            return cls.fromtimestamp(fixed_now.timestamp(), tz)

    monkeypatch.setattr(provider_http_catalogs, "datetime", FixedDateTime)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=DEEPSEEK_MODELS_BODY)

    catalog = OpenAICompatibleModelsCatalog(
        row, _SecretStore(), transport=_client(handler)
    )
    result = await catalog.list_models(
        _credential(CredentialProvider.DEEPSEEK),
        FreshnessRequirement.ADMISSION_FRESH,
    )

    prices = {
        m.provider_model_id: (
            m.price.input_usd_per_token,
            m.price.output_usd_per_token,
            m.price.observed_at,
        )
        for m in result.models
        if m.price is not None
    }
    assert result.observed_at == fixed_now
    assert prices == {
        "deepseek-flash": (
            Decimal("0.30") / 1_000_000,
            Decimal("1.20") / 1_000_000,
            fixed_now,
        ),
        "deepseek-v4-pro": (
            Decimal("1.32") / 1_000_000,
            Decimal("3.96") / 1_000_000,
            fixed_now,
        ),
    }


async def test_an_unpriced_listed_model_remains_available() -> None:
    """A BYOK launch needs an available model even when no rate is known."""
    document = json.loads(DEEPSEEK_MODELS_BODY)
    document["data"].append({**document["data"][0], "id": "deepseek-v5-next"})
    body = json.dumps(document).encode()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=body)

    catalog = OpenAICompatibleModelsCatalog(
        MODEL_PROVIDERS["deepseek"], _SecretStore(), transport=_client(handler)
    )
    result = await catalog.list_models(
        _credential(CredentialProvider.DEEPSEEK),
        FreshnessRequirement.DISPLAY_ALLOW_STALE,
    )

    models = {model.provider_model_id: model for model in result.models}
    assert models["deepseek-v5-next"].available
    assert models["deepseek-v5-next"].price is None
    assert models["deepseek-v4-pro"].price is not None


async def test_deepseek_catalog_refuses_a_shape_the_row_does_not_admit() -> None:
    document = json.loads(DEEPSEEK_MODELS_BODY)
    document["data"][0]["id"] = "DeepSeek-Flash"
    body = json.dumps(document).encode()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=body)

    catalog = OpenAICompatibleModelsCatalog(
        MODEL_PROVIDERS["deepseek"], _SecretStore(), transport=_client(handler)
    )
    result = await catalog.list_models(
        _credential(CredentialProvider.DEEPSEEK),
        FreshnessRequirement.DISPLAY_ALLOW_STALE,
    )

    assert [m.provider_model_id for m in result.models] == ["deepseek-v4-pro"]


def test_every_litellm_byok_row_has_an_http_catalog_adapter() -> None:
    byok = {
        provider.id
        for provider in MODEL_PROVIDERS.values()
        if provider.delivery is DeliveryMode.LITELLM_BYOK
    }
    assert byok <= set(HTTP_CATALOG_ADAPTERS)
    assert HTTP_CATALOG_ADAPTERS["deepseek"] is OpenAICompatibleModelsCatalog


def test_a_byok_row_without_a_catalog_path_gets_no_listing_adapter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An upstream row with no listing path gives its own-key row no listing adapter."""
    import dataclasses

    from ge_cli_core.models import provider_upstreams
    from ge_core.adapters.provider_http_catalogs import http_catalog_adapter

    row = MODEL_PROVIDERS["deepseek"]
    assert http_catalog_adapter(row) is OpenAICompatibleModelsCatalog
    upstream = provider_upstreams.PROVIDER_UPSTREAMS[row.credential_provider]
    monkeypatch.setattr(
        provider_upstreams,
        "PROVIDER_UPSTREAMS",
        {row.credential_provider: dataclasses.replace(upstream, catalog_path=None)},
    )
    assert http_catalog_adapter(row) is None


# --- Google: fixture shape cited from the lane-191 brief. --------------------


@pytest.mark.parametrize("reflects_secret", [False, True])
async def test_google_catalog_scans_deep_metadata_without_recursion(
    reflects_secret: bool,
) -> None:
    """Deep but valid metadata is scanned for credentials without crashing."""
    secret = "goog-test-sensitive-key-123456789"
    leaf = secret if reflects_secret else "ordinary metadata"
    body = (
        b'{"models":[{"name":"models/gemini-3.1-pro",'
        b'"supportedGenerationMethods":["generateContent"]}],"metadata":'
        + b"[" * 600
        + json.dumps(leaf).encode()
        + b"]" * 600
        + b"}"
    )
    catalog = GoogleModelsCatalog(
        MODEL_PROVIDERS["google"],
        _SecretStore(secret),
        transport=_client(lambda request: httpx.Response(200, content=body)),
    )
    result = await catalog.list_with_secret(
        secret, CredentialKind.API_KEY, credential_id=uuid4()
    )
    if reflects_secret:
        assert result.reason is CatalogUnavailableReason.INVALID_RESPONSE
        assert result.models == ()
    else:
        assert result.freshness is CatalogFreshness.FRESH
        assert [model.provider_model_id for model in result.models] == [
            "gemini-3.1-pro"
        ]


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
    seen_headers: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen_params.update(dict(request.url.params))
        seen_headers.update(request.headers)
        return httpx.Response(200, content=body)

    provider = MODEL_PROVIDERS["google"]
    catalog = GoogleModelsCatalog(
        provider, _SecretStore("goog-live-key"), transport=_client(handler)
    )
    result = await catalog.list_models(
        _credential(CredentialProvider.GOOGLE), FreshnessRequirement.DISPLAY_ALLOW_STALE
    )

    assert "key" not in seen_params
    assert seen_headers["x-goog-api-key"] == "goog-live-key"
    assert [m.provider_model_id for m in result.models] == ["gemini-3.1-pro"]
    assert result.models[0].harbor_model_name == "google/gemini-3.1-pro"


@pytest.mark.parametrize("provider", ["google", "claude-code", "grok"])
async def test_catalog_rejects_a_response_reflecting_its_credential(
    provider: str,
) -> None:
    """A provider response cannot turn its credential into a stored model name."""
    token = "sensitive-provider-token"
    if provider == "google":
        adapter, secret, kind = GoogleModelsCatalog, token, CredentialKind.API_KEY
        body = {
            "models": [
                {
                    "name": "models/gemini-3.1-pro",
                    "displayName": token,
                    "supportedGenerationMethods": ["generateContent"],
                }
            ]
        }
    elif provider == "claude-code":
        adapter, secret, kind = AnthropicModelsCatalog, token, CredentialKind.API_KEY
        body = {"data": [{"id": "claude-sonnet-5", "display_name": token}]}
    else:
        adapter, secret, kind = (
            GrokModelsCatalog,
            _grok_session(token),
            CredentialKind.OAUTH_SUBSCRIPTION,
        )
        body = {"data": [{"id": "grok-4.7", "name": token}]}
    catalog = adapter(
        MODEL_PROVIDERS[provider],
        _SecretStore(secret),
        transport=_client(lambda request: httpx.Response(200, json=body)),
    )
    result = await catalog.list_with_secret(secret, kind, credential_id=uuid4())
    assert result.freshness is CatalogFreshness.UNAVAILABLE
    assert result.reason is CatalogUnavailableReason.INVALID_RESPONSE
    assert result.models == ()


# --- PR 262 review findings (controller round). ------------------------------


async def test_anthropic_has_more_without_last_id_is_invalid_response() -> None:
    """CodeRabbit: a truncated page sequence must not be cached FRESH."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=_anthropic_page(["claude-sonnet-5"], has_more=True, last_id=None),
        )

    provider = MODEL_PROVIDERS["claude-code"]
    catalog = AnthropicModelsCatalog(
        provider, _SecretStore(), transport=_client(handler)
    )
    result = await catalog.list_models(
        _credential(CredentialProvider.ANTHROPIC),
        FreshnessRequirement.DISPLAY_ALLOW_STALE,
    )
    assert result.freshness is CatalogFreshness.UNAVAILABLE
    assert result.reason is CatalogUnavailableReason.INVALID_RESPONSE


async def test_openai_catalog_excludes_non_chat_families() -> None:
    """Devin: `/v1/models` has no capability field; non-chat families are named."""
    body = json.dumps(
        {
            "object": "list",
            "data": [
                {"id": ident, "object": "model"}
                for ident in [
                    "gpt-5.4",
                    "gpt-5.4-mini",
                    "o3",
                    "gpt-image-1",
                    "sora-2",
                    "gpt-4o-mini-search-preview",
                    "gpt-4o-realtime-preview",
                    "gpt-4o-transcribe",
                    "gpt-3.5-turbo-instruct",
                    "computer-use-preview",
                    "omni-moderation-latest",
                    "codex-mini-latest",
                ]
            ],
        }
    ).encode()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=body)

    provider = MODEL_PROVIDERS["openai"]
    catalog = OpenAIModelsCatalog(provider, _SecretStore(), transport=_client(handler))
    result = await catalog.list_models(
        _credential(CredentialProvider.OPENAI), FreshnessRequirement.DISPLAY_ALLOW_STALE
    )
    assert [m.provider_model_id for m in result.models] == [
        "gpt-5.4",
        "gpt-5.4-mini",
        "o3",
    ]


async def test_google_catalog_follows_next_page_token() -> None:
    """Devin + CodeRabbit: `models.list` pages at 50; follow `nextPageToken`."""
    pages = {
        None: {
            "models": [
                {
                    "name": "models/gemini-3.1-pro",
                    "supportedGenerationMethods": ["generateContent"],
                }
            ],
            "nextPageToken": "page-2",
        },
        "page-2": {
            "models": [
                {
                    "name": "models/gemini-3.1-flash",
                    "supportedGenerationMethods": ["generateContent"],
                }
            ]
        },
    }
    tokens: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        token = request.url.params.get("pageToken")
        tokens.append(token)
        return httpx.Response(200, content=json.dumps(pages[token]).encode())

    provider = MODEL_PROVIDERS["google"]
    catalog = GoogleModelsCatalog(provider, _SecretStore(), transport=_client(handler))
    result = await catalog.list_models(
        _credential(CredentialProvider.GOOGLE), FreshnessRequirement.DISPLAY_ALLOW_STALE
    )
    assert tokens == [None, "page-2"]
    assert [m.provider_model_id for m in result.models] == [
        "gemini-3.1-pro",
        "gemini-3.1-flash",
    ]


async def test_cheaperinference_lists_a_live_sized_catalog_whole() -> None:
    """2026-10-31: 2.7 MiB and 332 usable models came back `response_too_large`."""
    document = json.loads(
        _cheaperinference_body([f"model-{index}" for index in range(332)])
    )
    for row in document["data"]:
        row["pricing"]["reference_resolution_prices"] = {"1024x1024": "0.04" * 2000}
    body = json.dumps(document).encode()
    assert len(body) > 2 * 1024 * 1024

    catalog = CheaperInferenceModelsCatalog(
        MODEL_PROVIDERS["cheaperinference"],
        _SecretStore(),
        transport=_client(lambda request: httpx.Response(200, content=body)),
    )
    result = await catalog.list_models(
        _credential(CredentialProvider.CHEAPERINFERENCE),
        FreshnessRequirement.DISPLAY_ALLOW_STALE,
    )

    assert result.reason is None
    assert len(result.models) == 332


async def test_rejected_platform_key_is_attributed_to_the_operator() -> None:
    """Codex: a 401 on the operator's key is not the caller's problem to fix."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, content=b"{}")

    provider = MODEL_PROVIDERS["claude-code"]
    catalog = AnthropicModelsCatalog(
        provider, _SecretStore(), transport=_client(handler), platform_key="sk-bad"
    )
    result = await catalog.list_models(None, FreshnessRequirement.DISPLAY_ALLOW_STALE)
    assert result.reason is CatalogUnavailableReason.PLATFORM_KEY_UNUSABLE

    own = AnthropicModelsCatalog(provider, _SecretStore(), transport=_client(handler))
    result = await own.list_models(
        _credential(CredentialProvider.ANTHROPIC),
        FreshnessRequirement.DISPLAY_ALLOW_STALE,
    )
    assert result.reason is CatalogUnavailableReason.CREDENTIAL_UNUSABLE


async def test_a_dribbling_provider_hits_the_total_deadline(monkeypatch) -> None:
    """Codex: httpx's timeout is per-chunk inactivity; a slow drip never trips it."""
    import asyncio

    from ge_core.adapters import provider_http_catalogs as module

    monkeypatch.setattr(module, "_DEADLINE_SECONDS", 0.2)

    def handler(request: httpx.Request) -> httpx.Response:
        async def drip():
            while True:
                await asyncio.sleep(0.02)
                yield b" "

        return httpx.Response(200, content=drip())

    provider = MODEL_PROVIDERS["openai"]
    catalog = OpenAIModelsCatalog(provider, _SecretStore(), transport=_client(handler))
    result = await asyncio.wait_for(
        catalog.list_models(
            _credential(CredentialProvider.OPENAI),
            FreshnessRequirement.DISPLAY_ALLOW_STALE,
        ),
        timeout=5,
    )
    assert result.reason is CatalogUnavailableReason.PROVIDER_TIMEOUT


async def test_google_models_without_a_methods_list_are_not_offered() -> None:
    """Devin: no `supportedGenerationMethods` is unproven, not chat-capable."""
    body = json.dumps(
        {
            "models": [
                {
                    "name": "models/gemini-3.1-pro",
                    "supportedGenerationMethods": ["generateContent"],
                },
                {"name": "models/mystery-model"},
                {
                    "name": "models/odd-model",
                    "supportedGenerationMethods": "generateContent",
                },
            ]
        }
    ).encode()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=body)

    provider = MODEL_PROVIDERS["google"]
    catalog = GoogleModelsCatalog(provider, _SecretStore(), transport=_client(handler))
    result = await catalog.list_models(
        _credential(CredentialProvider.GOOGLE), FreshnessRequirement.DISPLAY_ALLOW_STALE
    )
    assert [m.provider_model_id for m in result.models] == ["gemini-3.1-pro"]


async def test_anthropic_oauth_credential_never_travels_as_x_api_key() -> None:
    """Codex P1 (191), still true after 192: an OAuth blob must never be sent
    as x-api-key -- it authenticates as a Bearer token instead (below)."""
    seen_headers: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.update(request.headers)
        return httpx.Response(200, content=_ANTHROPIC_OAUTH_FIXTURE.read_bytes())

    provider = MODEL_PROVIDERS["claude-code"]
    catalog = AnthropicModelsCatalog(
        provider, _SecretStore("sk-ant-oat01-live"), transport=_client(handler)
    )
    oauth = _credential(
        CredentialProvider.ANTHROPIC, kind=CredentialKind.OAUTH_SUBSCRIPTION
    )
    result = await catalog.list_models(oauth, FreshnessRequirement.DISPLAY_ALLOW_STALE)

    assert "x-api-key" not in seen_headers
    assert result.reason is None


async def test_anthropic_oauth_credential_enumerates_with_bearer_and_beta_header() -> (
    None
):
    """192: an OAuth subscription credential authenticates with a Bearer token
    plus the OAuth beta header; models parsed from the recorded live fixture."""
    seen_headers: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.update(request.headers)
        return httpx.Response(200, content=_ANTHROPIC_OAUTH_FIXTURE.read_bytes())

    provider = MODEL_PROVIDERS["claude-code"]
    catalog = AnthropicModelsCatalog(
        provider, _SecretStore("sk-ant-oat01-live"), transport=_client(handler)
    )
    oauth = _credential(
        CredentialProvider.ANTHROPIC, kind=CredentialKind.OAUTH_SUBSCRIPTION
    )
    result = await catalog.list_models(oauth, FreshnessRequirement.DISPLAY_ALLOW_STALE)

    assert seen_headers["authorization"] == "Bearer sk-ant-oat01-live"
    assert seen_headers["anthropic-beta"] == "oauth-2025-04-20"
    assert seen_headers["anthropic-version"]
    assert result.freshness is CatalogFreshness.FRESH
    fixture = json.loads(_ANTHROPIC_OAUTH_FIXTURE.read_bytes())
    recorded = [item["id"] for item in fixture["data"]]
    assert len(recorded) == 11
    assert recorded[-1] == "claude-sonnet-4-5-20250929"
    assert [m.provider_model_id for m in result.models] == recorded[:-1]
    assert result.provider_total == len(result.models) == 10


async def test_anthropic_api_key_credential_still_uses_x_api_key_not_bearer() -> None:
    """192: an API-key credential keeps the pre-192 header shape unchanged."""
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
    assert "authorization" not in seen_headers
    assert "anthropic-beta" not in seen_headers
    assert [m.provider_model_id for m in result.models] == ["claude-sonnet-5"]


async def test_openai_adapter_still_refuses_an_oauth_credential() -> None:
    """192 scope: only a row whose `catalog_credential_kinds` includes OAuth accepts an
    OAuth credential; OpenAI has not reviewed the header shape and refuses."""
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(401, content=b"{}")

    provider = MODEL_PROVIDERS["openai"]
    catalog = OpenAIModelsCatalog(provider, _SecretStore(), transport=_client(handler))
    oauth = _credential(
        CredentialProvider.OPENAI, kind=CredentialKind.OAUTH_SUBSCRIPTION
    )
    result = await catalog.list_models(oauth, FreshnessRequirement.DISPLAY_ALLOW_STALE)

    assert result.reason is CatalogUnavailableReason.PLATFORM_KEY_MISSING
    assert calls == 0


async def test_cheaperinference_catalog_lists_with_each_credentials_own_key() -> None:
    """Each credential's read lists live with its own key, so two keys of one provider
    each see their own models and neither read answers from the other's."""

    class PerCredentialSecrets(_SecretStore):
        """A vault holding one key per secret ref."""

        async def get(self, ref: str) -> str:
            """The key stored under *ref*."""
            return {"vault/a": "ci-key-a", "vault/b": "ci-key-b"}[ref]

    requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """List one model named for the key that asked, noting the key."""
        key = request.headers["authorization"].removeprefix("Bearer ")
        requests.append(key)
        suffix = "a" if key == "ci-key-a" else "b"
        return httpx.Response(200, content=_cheaperinference_body([f"model-{suffix}"]))

    provider = MODEL_PROVIDERS["cheaperinference"]
    catalog = CheaperInferenceModelsCatalog(
        provider, PerCredentialSecrets(), transport=_client(handler)
    )
    credential_a = ModelCredentialRef(
        credential_id=uuid4(),
        owner_id="user-a",
        provider=CredentialProvider.CHEAPERINFERENCE,
        kind=CredentialKind.API_KEY,
        secret_ref="vault/a",
        health=CredentialHealth.VALID,
        source=CredentialSource.BYO_API_KEY,
    )
    credential_b = ModelCredentialRef(
        credential_id=uuid4(),
        owner_id="user-b",
        provider=CredentialProvider.CHEAPERINFERENCE,
        kind=CredentialKind.API_KEY,
        secret_ref="vault/b",
        health=CredentialHealth.VALID,
        source=CredentialSource.BYO_API_KEY,
    )

    first = await catalog.list_models(
        credential_a, FreshnessRequirement.DISPLAY_ALLOW_STALE
    )
    second = await catalog.list_models(
        credential_b, FreshnessRequirement.DISPLAY_ALLOW_STALE
    )

    assert requests == ["ci-key-a", "ci-key-b"]
    assert first.credential_id == credential_a.credential_id
    assert second.credential_id == credential_b.credential_id
    assert [model.provider_model_id for model in first.models] == ["model-a"]
    assert [model.provider_model_id for model in second.models] == ["model-b"]


async def test_cheaperinference_admission_asks_the_provider_on_every_read() -> None:
    """Admission keeps no copy, so each read prices from the
    provider's answer of that moment."""
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        """The provider's list, priced as of this call."""
        nonlocal calls
        calls += 1
        observed_at = datetime.now(UTC) - (
            timedelta(hours=25) if calls == 1 else timedelta(minutes=1)
        )
        return httpx.Response(
            200,
            content=_cheaperinference_body(["model-a"], pricing_checked_at=observed_at),
        )

    catalog = CheaperInferenceModelsCatalog(
        MODEL_PROVIDERS["cheaperinference"],
        _SecretStore(),
        transport=_client(handler),
    )
    credential = _credential(CredentialProvider.CHEAPERINFERENCE)

    first = await catalog.list_models(credential, FreshnessRequirement.ADMISSION_FRESH)
    second = await catalog.list_models(credential, FreshnessRequirement.ADMISSION_FRESH)

    assert calls == 2
    assert first.models[0].price is not None
    assert second.models[0].price is not None
    assert first.models[0].price.observed_at < second.models[0].price.observed_at


async def test_cheaperinference_failure_is_asked_again_on_the_next_read() -> None:
    """A failed listing is held nowhere, so the next read asks the provider."""
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        """The provider is down."""
        nonlocal calls
        calls += 1
        return httpx.Response(503)

    catalog = CheaperInferenceModelsCatalog(
        MODEL_PROVIDERS["cheaperinference"],
        _SecretStore(),
        transport=_client(handler),
    )
    credential = _credential(CredentialProvider.CHEAPERINFERENCE)

    first = await catalog.list_models(credential, FreshnessRequirement.ADMISSION_FRESH)
    second = await catalog.list_models(credential, FreshnessRequirement.ADMISSION_FRESH)

    assert calls == 2
    assert first.freshness is second.freshness is CatalogFreshness.UNAVAILABLE


async def test_cheaperinference_catalog_prefers_supplied_key_over_platform_key() -> (
    None
):
    requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        key = request.headers["authorization"].removeprefix("Bearer ")
        requests.append(key)
        model_id = "user-model" if key == "user-key" else "platform-model"
        return httpx.Response(200, content=_cheaperinference_body([model_id]))

    catalog = CheaperInferenceModelsCatalog(
        MODEL_PROVIDERS["cheaperinference"],
        _SecretStore("user-key"),
        transport=_client(handler),
        platform_key="platform-key",
    )
    credential = _credential(CredentialProvider.CHEAPERINFERENCE)

    user_result = await catalog.list_models(
        credential, FreshnessRequirement.DISPLAY_ALLOW_STALE
    )
    platform_result = await catalog.list_models(
        None, FreshnessRequirement.DISPLAY_ALLOW_STALE
    )

    assert requests == ["user-key", "platform-key"]
    assert user_result.credential_id == credential.credential_id
    assert [model.provider_model_id for model in user_result.models] == ["user-model"]
    assert platform_result.credential_id is None
    assert [model.provider_model_id for model in platform_result.models] == [
        "platform-model"
    ]


async def test_different_cheaperinference_credentials_fetch_concurrently() -> None:
    import asyncio

    class PerCredentialSecrets(_SecretStore):
        async def get(self, ref: str) -> str:
            return {"vault/a": "ci-key-a", "vault/b": "ci-key-b"}[ref]

    entered = {"ci-key-a": asyncio.Event(), "ci-key-b": asyncio.Event()}
    release = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        key = request.headers["authorization"].removeprefix("Bearer ")
        entered[key].set()
        await release.wait()
        return httpx.Response(200, content=_cheaperinference_body([f"model-{key[-1]}"]))

    catalog = CheaperInferenceModelsCatalog(
        MODEL_PROVIDERS["cheaperinference"],
        PerCredentialSecrets(),
        transport=_client(handler),
    )

    def credential(ref: str, owner: str) -> ModelCredentialRef:
        return ModelCredentialRef(
            credential_id=uuid4(),
            owner_id=owner,
            provider=CredentialProvider.CHEAPERINFERENCE,
            kind=CredentialKind.API_KEY,
            secret_ref=ref,
            health=CredentialHealth.VALID,
            source=CredentialSource.BYO_API_KEY,
        )

    credential_a = credential("vault/a", "user-a")
    credential_b = credential("vault/b", "user-b")
    first = asyncio.create_task(
        catalog.list_models(
            credential_a,
            FreshnessRequirement.DISPLAY_ALLOW_STALE,
        )
    )
    second = asyncio.create_task(
        catalog.list_models(
            credential_b,
            FreshnessRequirement.DISPLAY_ALLOW_STALE,
        )
    )
    await asyncio.wait_for(
        asyncio.gather(entered["ci-key-a"].wait(), entered["ci-key-b"].wait()),
        timeout=1,
    )
    release.set()
    results = await asyncio.gather(first, second)

    assert [result.credential_id for result in results] == [
        credential_a.credential_id,
        credential_b.credential_id,
    ]


def test_cheaperinference_prices_padded_past_the_column_scale_are_bounded() -> None:
    """481: the live catalog now pads prices to 24 fractional digits, which the
    per-million division pushed past the 18 the route columns hold."""
    from ge_core.adapters.cheaperinference_catalog import (
        normalize_cheaperinference_catalog,
    )

    payload = json.loads(_cheaperinference_body(["claude-fable-5.1"]))
    payload["data"][0]["pricing"] = {
        "currency": "USD",
        "input_per_million": "7.000000000000000000000000",
        "output_per_million": "35.000000000000000000000000",
        "cache_read_input_per_million": "0.175000000000000000000000",
        "cache_write_input_per_million": "0.0000000000012345678901234",
    }

    catalog = normalize_cheaperinference_catalog(payload, secret="ci-key")

    price = catalog.models[0].price
    assert price is not None
    assert price.input_usd_per_token == Decimal("0.000007")
    assert price.output_usd_per_token == Decimal("0.000035")
    assert price.input_cache_read_usd_per_token == Decimal("1.75E-7")
    # Rounded up, never down: a quoted rate is a floor on what we are charged.
    assert price.input_cache_write_usd_per_token == Decimal("2E-18")
    assert all(
        -value.as_tuple().exponent <= 18
        for value in (
            price.input_usd_per_token,
            price.output_usd_per_token,
            price.input_cache_read_usd_per_token,
            price.input_cache_write_usd_per_token,
        )
    )


async def test_one_unreadable_cheaperinference_row_leaves_the_key_its_list() -> None:
    """A saved key keeps its other models, one with no price included, where one bad
    row used to end the whole list as `invalid_response`."""
    document = json.loads(_cheaperinference_body(["good", "unpriced", "bad"]))
    document["data"][1]["pricing"] = None
    document["data"][2]["context_length"] = 200_000.0

    catalog = CheaperInferenceModelsCatalog(
        MODEL_PROVIDERS["cheaperinference"],
        _SecretStore(),
        transport=_client(lambda _: httpx.Response(200, json=document)),
    )
    result = await catalog.list_models(
        _credential(CredentialProvider.CHEAPERINFERENCE),
        FreshnessRequirement.DISPLAY_ALLOW_STALE,
    )

    assert result.reason is None
    assert [model.provider_model_id for model in result.models] == ["good", "unpriced"]


async def test_cheaperinference_catalog_rejects_secret_reflection() -> None:
    secret = "ci-private-reflected-key"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=_cheaperinference_body([secret]))

    catalog = CheaperInferenceModelsCatalog(
        MODEL_PROVIDERS["cheaperinference"],
        _SecretStore(secret),
        transport=_client(handler),
    )
    result = await catalog.list_models(
        _credential(CredentialProvider.CHEAPERINFERENCE),
        FreshnessRequirement.DISPLAY_ALLOW_STALE,
    )

    assert result.models == ()
    assert result.reason is CatalogUnavailableReason.INVALID_RESPONSE
    assert secret not in repr(result)


async def test_cheaperinference_catalog_distinguishes_auth_from_outage() -> None:
    provider = MODEL_PROVIDERS["cheaperinference"]
    credential = _credential(CredentialProvider.CHEAPERINFERENCE)

    for status, expected in [
        (401, CatalogUnavailableReason.CREDENTIAL_UNUSABLE),
        (403, CatalogUnavailableReason.CREDENTIAL_UNUSABLE),
        (503, CatalogUnavailableReason.PROVIDER_UNAVAILABLE),
    ]:
        catalog = CheaperInferenceModelsCatalog(
            provider,
            _SecretStore(),
            transport=_client(lambda request, status=status: httpx.Response(status)),
        )
        result = await catalog.list_models(
            credential, FreshnessRequirement.DISPLAY_ALLOW_STALE
        )
        assert result.reason is expected


async def test_list_account_models_prefers_the_supplied_key_over_platform() -> None:
    """424, Codex r2: a per-credential picker must enumerate the user's own
    account. Red before: `list_models` preferred the operator's platform key."""
    body = json.dumps(
        {"object": "list", "data": [{"id": "gpt-5.4", "object": "model"}]}
    ).encode()
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["authorization"])
        return httpx.Response(200, content=body)

    provider = MODEL_PROVIDERS["openai"]
    catalog = OpenAIModelsCatalog(
        provider,
        _SecretStore("sk-oai-user"),
        transport=_client(handler),
        platform_key="sk-oai-platform",
    )
    credential = _credential(CredentialProvider.OPENAI)

    shared = await catalog.list_models(
        credential, FreshnessRequirement.DISPLAY_ALLOW_STALE
    )
    own = await catalog.list_account_models(
        credential, FreshnessRequirement.DISPLAY_ALLOW_STALE
    )

    assert seen == ["Bearer sk-oai-platform", "Bearer sk-oai-user"]
    assert shared.credential_id is None
    assert own.credential_id == credential.credential_id


async def test_list_account_models_never_falls_back_to_the_platform_key() -> None:
    """CodeRabbit (PR 423 r9): a credential kind the provider's catalog cannot
    use is unusable for an account listing, not the platform account. Red
    before: the platform key enumerated an account the credential cannot use."""
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["authorization"])
        return httpx.Response(
            200, content=json.dumps({"object": "list", "data": []}).encode()
        )

    catalog = OpenAIModelsCatalog(
        MODEL_PROVIDERS["openai"],
        _SecretStore("sk-oai-user"),
        transport=_client(handler),
        platform_key="sk-oai-platform",
    )
    credential = _credential(
        CredentialProvider.OPENAI, kind=CredentialKind.OAUTH_SUBSCRIPTION
    )

    own = await catalog.list_account_models(
        credential, FreshnessRequirement.DISPLAY_ALLOW_STALE
    )

    assert seen == []
    assert own.freshness is CatalogFreshness.UNAVAILABLE
    assert own.reason is CatalogUnavailableReason.CREDENTIAL_UNUSABLE
    assert own.credential_id == credential.credential_id


async def test_account_models_keep_their_original_price_date_without_blocking() -> None:
    """The account was just queried even if its price was checked yesterday."""
    body = _cheaperinference_body(
        ["claude-fable-5.1"],
        pricing_checked_at=datetime.now(UTC) - timedelta(hours=25),
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=body)

    provider = MODEL_PROVIDERS["cheaperinference"]
    catalog = CheaperInferenceModelsCatalog(
        provider, _SecretStore("ci-user"), transport=_client(handler)
    )

    result = await catalog.list_account_models(
        _credential(CredentialProvider.CHEAPERINFERENCE),
        FreshnessRequirement.ADMISSION_FRESH,
    )

    assert result.freshness is CatalogFreshness.FRESH
    assert result.reason is None
    assert [m.provider_model_id for m in result.models] == ["claude-fable-5.1"]
    assert result.models[0].available
    assert result.models[0].price.observed_at < datetime.now(UTC) - timedelta(hours=24)


async def test_a_static_price_past_its_verification_window_is_not_re_attested() -> None:
    """Codex, PR 476: stamping `now` on every listing made a hand-recorded price
    fresh forever; past `STATIC_PRICE_MAX_AGE` it keeps its verified day."""
    from dataclasses import replace as dc_replace
    from datetime import date

    from ge_cli_core.models.model_providers import ProviderPrice
    from ge_core.adapters.cheaperinference_catalog import (
        cheaperinference_price_is_fresh,
    )

    row = MODEL_PROVIDERS["deepseek"]
    stale_row = dc_replace(
        row,
        static_prices=tuple(
            ProviderPrice(
                p.slug,
                p.input_usd_per_million,
                p.output_usd_per_million,
                date(2026, 1, 1),
            )
            for p in row.static_prices
        ),
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=DEEPSEEK_MODELS_BODY)

    catalog = OpenAICompatibleModelsCatalog(
        stale_row, _SecretStore(), transport=_client(handler)
    )
    result = await catalog.list_models(
        _credential(CredentialProvider.DEEPSEEK),
        FreshnessRequirement.DISPLAY_ALLOW_STALE,
    )

    observed = {m.price.observed_at for m in result.models if m.price is not None}
    assert observed == {datetime(2026, 1, 1, tzinfo=UTC)}
    assert not any(cheaperinference_price_is_fresh(when) for when in observed)
    assert {m.availability_reason for m in result.models} == {None}
    assert all(m.available for m in result.models)


async def test_a_re_attested_static_price_never_outlives_its_verification_cutoff() -> (
    None
):
    """Codex round 2: a listing just before the cutoff must not grant a fresh
    24 hours past it; the stamp is capped at cutoff minus the admission window."""
    from dataclasses import replace as dc_replace

    from ge_cli_core.models.model_providers import ProviderPrice
    from ge_core.adapters.cheaperinference_catalog import (
        PRICE_MAX_AGE,
        cheaperinference_price_is_fresh,
    )
    from ge_core.adapters.provider_http_catalogs import STATIC_PRICE_MAX_AGE

    # Cutoff is tomorrow 00:00 UTC at any run time: in the future, under a day away.
    verified_on = (datetime.now(UTC) - STATIC_PRICE_MAX_AGE).date() + timedelta(days=1)
    row = MODEL_PROVIDERS["deepseek"]
    edge_row = dc_replace(
        row,
        static_prices=tuple(
            ProviderPrice(
                p.slug, p.input_usd_per_million, p.output_usd_per_million, verified_on
            )
            for p in row.static_prices
        ),
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=DEEPSEEK_MODELS_BODY)

    catalog = OpenAICompatibleModelsCatalog(
        edge_row, _SecretStore(), transport=_client(handler)
    )
    result = await catalog.list_models(
        _credential(CredentialProvider.DEEPSEEK),
        FreshnessRequirement.ADMISSION_FRESH,
    )

    cutoff = (
        datetime.combine(verified_on, datetime.min.time(), UTC) + STATIC_PRICE_MAX_AGE
    )
    for model in result.models:
        assert model.price is not None
        assert model.price.observed_at == cutoff - PRICE_MAX_AGE
        assert not cheaperinference_price_is_fresh(
            model.price.observed_at, now=cutoff + timedelta(minutes=1)
        )


async def test_the_platforms_own_listing_still_lapses_an_old_row_price() -> None:
    """Runs the platform pays for keep the 30 days (2026-12-24): its key's listing
    reads an old row price as not current."""
    from dataclasses import replace as dc_replace

    from ge_core.adapters.cheaperinference_catalog import current_price

    row = MODEL_PROVIDERS["deepseek"]
    checked = (datetime.now(UTC) - timedelta(days=31)).date()
    stale_row = dc_replace(
        row,
        static_prices=tuple(
            dc_replace(price, verified_on=checked) for price in row.static_prices
        ),
    )

    def handler(request: httpx.Request) -> httpx.Response:
        """DeepSeek's list, which carries no prices."""
        return httpx.Response(200, content=DEEPSEEK_MODELS_BODY)

    catalog = OpenAICompatibleModelsCatalog(
        stale_row,
        _SecretStore(),
        transport=_client(handler),
        platform_key="platform-key",
    )
    result = await catalog.list_models(None, FreshnessRequirement.ADMISSION_FRESH)

    assert result.credential_id is None and result.models
    assert [current_price(model.price) for model in result.models] == [None, None]


def test_a_quote_past_the_decimal_context_still_rounds_up_not_down() -> None:
    # 31 significant digits: division under the default 28-digit context would
    # round the tail away before the bound sees it.
    from decimal import Decimal

    from ge_core.adapters.cheaperinference_catalog import _per_token

    assert _per_token("1.00000000000000000000000000001") == Decimal(
        "0.000001000000000001"
    )


def test_a_quote_too_wide_for_the_decimal_context_is_refused_as_invalid() -> None:
    import pytest

    from ge_core.adapters.cheaperinference_catalog import _per_token

    with pytest.raises(ValueError, match="price is invalid"):
        _per_token("1" + "0" * 40 + ".0000000000000000000001")


async def test_a_replaced_secret_lists_with_the_new_key() -> None:
    """Editing a credential's key keeps its id; the next read uses the new ref."""

    class ReplacedSecrets(_SecretStore):
        async def get(self, ref: str) -> str:
            return {"vault/old": "ci-key-old", "vault/new": "ci-key-new"}[ref]

    requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        key = request.headers["authorization"].removeprefix("Bearer ")
        requests.append(key)
        if key == "ci-key-old":
            return httpx.Response(401, json={"error": "invalid key"})
        return httpx.Response(200, content=_cheaperinference_body(["model-new"]))

    provider = MODEL_PROVIDERS["cheaperinference"]
    catalog = CheaperInferenceModelsCatalog(
        provider, ReplacedSecrets(), transport=_client(handler)
    )
    old = ModelCredentialRef(
        credential_id=uuid4(),
        owner_id="user-a",
        provider=CredentialProvider.CHEAPERINFERENCE,
        kind=CredentialKind.API_KEY,
        secret_ref="vault/old",
        health=CredentialHealth.VALID,
        source=CredentialSource.BYO_API_KEY,
    )
    new = dataclasses.replace(old, secret_ref="vault/new")

    rejected = await catalog.list_models(old, FreshnessRequirement.DISPLAY_ALLOW_STALE)
    listed = await catalog.list_models(new, FreshnessRequirement.DISPLAY_ALLOW_STALE)

    assert rejected.reason is CatalogUnavailableReason.CREDENTIAL_UNUSABLE
    assert requests == ["ci-key-old", "ci-key-new"]
    assert [model.provider_model_id for model in listed.models] == ["model-new"]


#: The chat proxy's real `GET /v1/models` body for a Grok subscription, recorded
#: 2026-10-19 with a `grok login` session; efforts are objects, not strings.
GROK_MODELS_BODY = (
    Path(__file__).parent / "fixtures" / "grok-proxy-models-2026-10-19.json"
).read_bytes()


def _grok_session(key: str) -> str:
    """A `grok login` session file whose access token is `key`."""
    entry = {
        "key": key,
        "refresh_token": "rt",
        "expires_at": "2026-10-19T19:53:43.827933Z",
        "oidc_issuer": "https://auth.x.ai",
        "oidc_client_id": "b1a00492-073a-47ea-816f-4c329264a828",
    }
    return json.dumps({"https://auth.x.ai::b1a00492": entry})


async def test_grok_catalog_reads_each_model_s_efforts_from_the_recorded_body() -> None:
    """The recorded proxy body lists four models with their efforts."""
    seen_requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Answer with the recorded proxy body."""
        seen_requests.append(request)
        return httpx.Response(200, content=GROK_MODELS_BODY)

    catalog = GrokModelsCatalog(
        MODEL_PROVIDERS["grok"],
        _SecretStore(_grok_session("eyJ.access.sig")),
        transport=_client(handler),
    )
    result = await catalog.list_models(
        _credential(CredentialProvider.XAI, kind=CredentialKind.OAUTH_SUBSCRIPTION),
        FreshnessRequirement.DISPLAY_ALLOW_STALE,
    )

    assert str(seen_requests[0].url) == "https://cli-chat-proxy.grok.com/v1/models"
    assert seen_requests[0].headers["authorization"] == "Bearer eyJ.access.sig"
    by_id = {m.provider_model_id: m for m in result.models}
    assert list(by_id) == ["grok-4.7", "grok-4.7-build-fast", "grok-4.6", "grok-4.5"]
    assert by_id["grok-4.7"].harbor_model_name == "xai/grok-4.7"
    assert by_id["grok-4.7"].efforts == ("xhigh", "high", "medium", "low")
    assert by_id["grok-4.5"].efforts == ("high", "medium", "low")
    assert all(m.default_effort == "high" for m in result.models)
    assert all(m.context_length == 256_000 for m in result.models)
    assert all(m.context_windows == (256_000, 500_000) for m in result.models)


async def test_grok_catalog_skips_malformed_context_windows() -> None:
    """Non-integer, boolean, non-positive, and duplicate context windows are dropped."""
    body = json.loads(GROK_MODELS_BODY)
    body["data"][0]["context_windows"] = [
        True,
        0,
        -1,
        "256k",
        256_000,
        500_000,
        256_000,
    ]
    body["data"][1]["context_windows"] = "invalid"
    catalog = GrokModelsCatalog(
        MODEL_PROVIDERS["grok"],
        _SecretStore(_grok_session("eyJ.access.sig")),
        transport=_client(lambda request: httpx.Response(200, json=body)),
    )
    result = await catalog.list_models(
        _credential(CredentialProvider.XAI, kind=CredentialKind.OAUTH_SUBSCRIPTION),
        FreshnessRequirement.DISPLAY_ALLOW_STALE,
    )
    assert result.models[0].context_windows == (256_000, 500_000)
    assert result.models[1].context_windows == ()


async def test_grok_catalog_skips_an_effort_whose_value_is_not_a_string() -> None:
    """A malformed effort entry is dropped, never a TypeError that fails the listing."""
    body = json.loads(GROK_MODELS_BODY)
    body["data"][0]["reasoning_efforts"].insert(0, {"value": ["high"]})
    catalog = GrokModelsCatalog(
        MODEL_PROVIDERS["grok"],
        _SecretStore(_grok_session("eyJ.access.sig")),
        transport=_client(lambda request: httpx.Response(200, json=body)),
    )
    result = await catalog.list_models(
        _credential(CredentialProvider.XAI, kind=CredentialKind.OAUTH_SUBSCRIPTION),
        FreshnessRequirement.DISPLAY_ALLOW_STALE,
    )
    assert result.models[0].efforts == ("xhigh", "high", "medium", "low")


def test_a_platform_key_makes_a_stored_list_for_each_direct_provider() -> None:
    """The sync and the Refresh acknowledgement name OpenRouter and each direct
    provider a platform key lists, never a CLI row such as `claude-code`."""
    from types import SimpleNamespace

    from ge_core.adapters.model_catalogs import build_model_catalog_service

    keys = {
        CredentialProvider.OPENAI: "sk-oai-operator",
        CredentialProvider.ANTHROPIC: "sk-ant-operator",
        CredentialProvider.GOOGLE: "goog-operator",
    }
    service = build_model_catalog_service(
        SimpleNamespace(),
        secret_store=_SecretStore(),
        catalog_keys=keys,
        stored=lambda _provider: SimpleNamespace(),
    )

    assert set(service.stored_provider_ids()) == {
        "openrouter",
        "openai",
        "anthropic",
        "google",
    }

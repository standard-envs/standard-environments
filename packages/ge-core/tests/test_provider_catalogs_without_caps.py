"""Provider HTTP catalogs list past the old 4,096-entry and 20-page caps (Code rule 12);
a repeated cursor, not a count, stops a looping server."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from uuid import uuid4

import httpx

from ge_cli_core.models.model_providers import MODEL_PROVIDERS
from ge_core.adapters import provider_http_catalogs
from ge_core.adapters.provider_http_catalogs import (
    AnthropicModelsCatalog,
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
    CatalogUnavailableReason,
    FreshnessRequirement,
    ModelCredentialRef,
)

#: One past the old 4,096-entry ceiling.
PAST_THE_OLD_CEILING = 4097
#: More pages than the old 20-page bound.
PAST_THE_OLD_PAGE_BOUND = 25


class _SecretStore:
    """A vault that holds one secret under the reference the tests use."""

    def __init__(self, secret: str = "the-stored-key") -> None:
        """Hold *secret* as the stored value."""
        self._secret = secret

    async def get(self, ref: str) -> str:
        """Return the held secret."""
        assert ref == "vault/ref"
        return self._secret

    async def put(self, secret: str) -> str:  # pragma: no cover - unused
        """Unused: listing never stores a secret."""
        raise NotImplementedError

    async def delete(self, ref: str) -> None:  # pragma: no cover - unused
        """Unused: listing never deletes a secret."""
        raise NotImplementedError


def _credential(
    provider: CredentialProvider, *, kind: CredentialKind = CredentialKind.API_KEY
) -> ModelCredentialRef:
    """A valid credential of *provider* and *kind*."""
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
    """A client whose every request *handler* answers."""
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _anthropic_page(ids: list[str], *, has_more: bool, last_id: str | None) -> dict:
    """One Anthropic `/v1/models` page of *ids*."""
    return {
        "data": [{"id": model_id, "display_name": model_id} for model_id in ids],
        "has_more": has_more,
        "last_id": last_id,
    }


async def _list_anthropic(handler):
    """List Anthropic's catalog against *handler*."""
    catalog = AnthropicModelsCatalog(
        MODEL_PROVIDERS["claude-code"], _SecretStore(), transport=_client(handler)
    )
    return await catalog.list_models(
        _credential(CredentialProvider.ANTHROPIC),
        FreshnessRequirement.DISPLAY_ALLOW_STALE,
    )


async def _list_google(handler):
    """List Google's catalog against *handler*."""
    catalog = GoogleModelsCatalog(
        MODEL_PROVIDERS["google"], _SecretStore(), transport=_client(handler)
    )
    return await catalog.list_models(
        _credential(CredentialProvider.GOOGLE),
        FreshnessRequirement.DISPLAY_ALLOW_STALE,
    )


def _google_page(ids: list[str], token: str | None) -> dict:
    """One Google `/v1beta/models` page of *ids*."""
    page: dict = {
        "models": [
            {
                "name": f"models/{model_id}",
                "supportedGenerationMethods": ["generateContent"],
            }
            for model_id in ids
        ]
    }
    if token is not None:
        page["nextPageToken"] = token
    return page


async def test_anthropic_lists_a_page_past_the_old_ceiling() -> None:
    """4,097 models on one page all list."""
    ids = [f"claude-model-{n}" for n in range(PAST_THE_OLD_CEILING)]
    result = await _list_anthropic(
        lambda request: httpx.Response(
            200, json=_anthropic_page(ids, has_more=False, last_id=None)
        )
    )

    assert result.reason is None
    assert len(result.models) == PAST_THE_OLD_CEILING


async def test_anthropic_follows_more_pages_than_the_old_page_bound() -> None:
    """25 one-model pages, each cursor new, all list."""

    def handler(request: httpx.Request) -> httpx.Response:
        """Serve page *n* from `after_id=claude-model-(n-1)`."""
        after = request.url.params.get("after_id")
        page = 0 if after is None else int(after.rsplit("-", 1)[1]) + 1
        last = page == PAST_THE_OLD_PAGE_BOUND - 1
        return httpx.Response(
            200,
            json=_anthropic_page(
                [f"claude-model-{page}"],
                has_more=not last,
                last_id=None if last else f"claude-model-{page}",
            ),
        )

    result = await _list_anthropic(handler)

    assert result.reason is None
    assert len(result.models) == PAST_THE_OLD_PAGE_BOUND


async def test_anthropic_refuses_a_repeated_cursor_after_two_requests() -> None:
    """A server that keeps answering `last_id=same` is stopped by the repeat."""
    requests: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Always say there is more, from the same cursor."""
        requests.append(request.url.params.get("after_id"))
        return httpx.Response(
            200,
            json=_anthropic_page(["claude-model-0"], has_more=True, last_id="same"),
        )

    result = await _list_anthropic(handler)

    assert result.reason is CatalogUnavailableReason.INVALID_RESPONSE
    assert requests == [None, "same"]


async def test_anthropic_refuses_a_cursor_cycle_on_the_third_request() -> None:
    """A cursor cycle a, b, a is refused when the third answer repeats the first."""
    requests: list[str | None] = []
    answers = {None: "a", "a": "b", "b": "a"}

    async def handler(request: httpx.Request) -> httpx.Response:
        """Answer each request with the next cursor of the cycle."""
        await asyncio.sleep(0)
        after = request.url.params.get("after_id")
        requests.append(after)
        page = _anthropic_page(
            ["claude-model-0"], has_more=True, last_id=answers[after]
        )
        return httpx.Response(200, json=page)

    result = await asyncio.wait_for(_list_anthropic(handler), 5)

    assert result.reason is CatalogUnavailableReason.INVALID_RESPONSE
    assert requests == [None, "a", "b"]


async def test_google_refuses_a_token_cycle_on_the_third_request() -> None:
    """A token cycle a, b, a is refused when the third answer repeats the first."""
    requests: list[str | None] = []
    answers = {None: "a", "a": "b", "b": "a"}

    async def handler(request: httpx.Request) -> httpx.Response:
        """Answer each request with the next token of the cycle."""
        await asyncio.sleep(0)
        token = request.url.params.get("pageToken")
        requests.append(token)
        return httpx.Response(
            200, json=_google_page(["gemini-model-0"], answers[token])
        )

    result = await asyncio.wait_for(_list_google(handler), 5)

    assert result.reason is CatalogUnavailableReason.INVALID_RESPONSE
    assert requests == [None, "a", "b"]


async def test_google_lists_a_page_past_the_old_ceiling() -> None:
    """4,097 models on one page all list."""
    ids = [f"gemini-model-{n}" for n in range(PAST_THE_OLD_CEILING)]
    result = await _list_google(
        lambda request: httpx.Response(200, json=_google_page(ids, None))
    )

    assert result.reason is None
    assert len(result.models) == PAST_THE_OLD_CEILING


async def test_google_follows_more_pages_than_the_old_page_bound() -> None:
    """25 one-model pages, each token new, all list."""

    def handler(request: httpx.Request) -> httpx.Response:
        """Serve page *n* from `pageToken=page-n`."""
        token = request.url.params.get("pageToken")
        page = 0 if token is None else int(token.removeprefix("page-"))
        last = page == PAST_THE_OLD_PAGE_BOUND - 1
        return httpx.Response(
            200,
            json=_google_page(
                [f"gemini-model-{page}"], None if last else f"page-{page + 1}"
            ),
        )

    result = await _list_google(handler)

    assert result.reason is None
    assert len(result.models) == PAST_THE_OLD_PAGE_BOUND


async def test_google_refuses_a_repeated_token_after_two_requests() -> None:
    """A server that keeps answering `nextPageToken=same` is stopped by the repeat."""
    requests: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Always hand back the same next-page token."""
        requests.append(request.url.params.get("pageToken"))
        return httpx.Response(200, json=_google_page(["gemini-model-0"], "same"))

    result = await _list_google(handler)

    assert result.reason is CatalogUnavailableReason.INVALID_RESPONSE
    assert requests == [None, "same"]


def _never_ending(page_for):
    """A handler that answers every request with `page_for(n)`, a fresh cursor each."""
    served = {"pages": 0}

    async def handler(request: httpx.Request) -> httpx.Response:
        """Yield to the loop, then serve the next page."""
        await asyncio.sleep(0)
        served["pages"] += 1
        return httpx.Response(200, json=page_for(served["pages"]))

    return handler


async def test_anthropic_listing_ends_at_the_listing_deadline(monkeypatch) -> None:
    """A server sending a fresh cursor each page times out at the listing deadline."""
    monkeypatch.setattr(provider_http_catalogs, "_DEADLINE_SECONDS", 0.2)
    handler = _never_ending(
        lambda n: _anthropic_page([f"claude-{n}"], has_more=True, last_id=f"c{n}")
    )

    result = await asyncio.wait_for(_list_anthropic(handler), 5)

    assert result.reason is CatalogUnavailableReason.PROVIDER_TIMEOUT


async def test_google_listing_ends_at_the_listing_deadline(monkeypatch) -> None:
    """A server sending a fresh token each page times out at the listing deadline."""
    monkeypatch.setattr(provider_http_catalogs, "_DEADLINE_SECONDS", 0.2)
    handler = _never_ending(lambda n: _google_page([f"gemini-{n}"], f"p{n}"))

    result = await asyncio.wait_for(_list_google(handler), 5)

    assert result.reason is CatalogUnavailableReason.PROVIDER_TIMEOUT


async def test_openai_lists_a_catalog_past_the_old_ceiling() -> None:
    """4,097 chat models all list."""
    body = {"data": [{"id": f"gpt-5-{n}"} for n in range(PAST_THE_OLD_CEILING)]}
    catalog = OpenAIModelsCatalog(
        MODEL_PROVIDERS["openai"],
        _SecretStore(),
        transport=_client(lambda request: httpx.Response(200, json=body)),
    )
    result = await catalog.list_models(
        _credential(CredentialProvider.OPENAI),
        FreshnessRequirement.DISPLAY_ALLOW_STALE,
    )

    assert result.reason is None
    assert len(result.models) == PAST_THE_OLD_CEILING


async def test_grok_lists_a_catalog_past_the_old_ceiling() -> None:
    """4,097 models from the chat proxy all list."""
    entry = {
        "key": "eyJ.access.sig",
        "refresh_token": "rt",
        "expires_at": "2026-10-19T19:53:43.827933Z",
        "oidc_issuer": "https://auth.x.ai",
        "oidc_client_id": "b1a00492-073a-47ea-816f-4c329264a828",
    }
    session = json.dumps({"https://auth.x.ai::b1a00492": entry})
    body = {"data": [{"id": f"grok-model-{n}"} for n in range(PAST_THE_OLD_CEILING)]}
    catalog = GrokModelsCatalog(
        MODEL_PROVIDERS["grok"],
        _SecretStore(session),
        transport=_client(lambda request: httpx.Response(200, json=body)),
    )
    result = await catalog.list_models(
        _credential(CredentialProvider.XAI, kind=CredentialKind.OAUTH_SUBSCRIPTION),
        FreshnessRequirement.DISPLAY_ALLOW_STALE,
    )

    assert result.reason is None
    assert len(result.models) == PAST_THE_OLD_CEILING


async def test_openai_compatible_lists_a_catalog_past_the_old_ceiling() -> None:
    """4,097 models of an unpriced OpenAI-compatible row all list."""
    provider = dataclasses.replace(MODEL_PROVIDERS["deepseek"], static_prices=())
    body = {"data": [{"id": f"deepseek-{n}"} for n in range(PAST_THE_OLD_CEILING)]}
    catalog = OpenAICompatibleModelsCatalog(
        provider,
        _SecretStore(),
        transport=_client(lambda request: httpx.Response(200, json=body)),
    )
    result = await catalog.list_models(
        _credential(CredentialProvider.DEEPSEEK),
        FreshnessRequirement.DISPLAY_ALLOW_STALE,
    )

    assert result.reason is None
    assert len(result.models) == PAST_THE_OLD_CEILING

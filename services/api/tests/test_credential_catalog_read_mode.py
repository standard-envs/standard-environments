"""The credential response states its account read mode, independently of retries."""

from dataclasses import replace
from pathlib import Path

import httpx
import pytest

from ge_api.deps import get_model_catalogs
from ge_api.testing import as_user, seed_cli_listing
from ge_core.adapters.direct_openrouter_gateway import (
    DirectOpenRouterGateway,
    HttpResponse,
)
from ge_core.adapters.model_catalogs import (
    GatewayCatalogSource,
    ModelCatalogService,
    unavailable_catalog,
)
from ge_core.adapters.provider_http_catalogs import HTTP_CATALOG_ADAPTERS
from ge_core.models.model_providers import MODEL_PROVIDERS, AccessMode
from ge_core.ports.model_gateway import CatalogUnavailableReason


class _Secrets:
    """A fake vault behind the real OpenRouter adapter."""

    async def get(self, ref):
        """Return a production-shaped fake key."""
        return "sk-or-v1-test-read-mode-A9x_Kd3Qw8Ex2m"


async def _register(client, api_app, users, monkeypatch, provider):
    """Save a real credential while replacing only its external validation probe."""

    async def accepted(*args, **kwargs):
        """Accept the fake key without external I/O."""
        return None

    monkeypatch.setattr(
        "ge_api.routers.settings.validate_credential_material", accepted
    )
    api_app.state.services = replace(
        api_app.state.services,
        settings=api_app.state.services.settings.model_copy(
            update={"cheaperinference_byok_enabled": True}
        ),
    )
    response = await client.post(
        "/settings/credentials",
        headers=as_user(users["contributor"]),
        json={
            "provider": provider,
            "kind": "api_key",
            "label": f"read_mode_{provider}",
            "secret": f"sk-{provider}-test-read-mode-A9x_Kd3Qw8Ex2m",
        },
    )
    assert response.status_code == 201, response.text
    return response.json()["credential_id"]


async def _read(client, api_app, users, credential_id, service):
    """Read through the real authenticated route and its response schema."""
    api_app.dependency_overrides[get_model_catalogs] = lambda: service
    try:
        response = await client.get(
            f"/settings/credentials/{credential_id}/models",
            headers=as_user(users["contributor"]),
        )
    finally:
        api_app.dependency_overrides.pop(get_model_catalogs)
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.parametrize("status_code", [200, 503])
@pytest.mark.parametrize("provider_id", ["openrouter", "future-live-provider"])
async def test_live_account_flag_follows_the_source_on_success_and_failure(
    client, api_app, users, monkeypatch, status_code, provider_id
):
    """A live account read stays live through an outage, including a new provider id."""
    credential_id = await _register(client, api_app, users, monkeypatch, "openrouter")
    payload = (
        Path(__file__).resolve().parents[3]
        / "packages/ge-core/tests/fixtures/openrouter-v1-models-2026-09-08.json"
    ).read_bytes()
    calls = []

    class Transport:
        """Exercise the real gateway's success and failure parsing without a network."""

        async def get(self, url, **kwargs):
            """Record each account request and return the selected provider outcome."""
            calls.append(kwargs)
            return HttpResponse(status_code=status_code, headers={}, body=payload)

    class Resolver:
        """Resolve the fake provider to a public address for admission."""

        async def resolve(self, host):
            """Return a public test address."""
            return ("93.184.216.34",)

    provider = replace(MODEL_PROVIDERS["openrouter"], id=provider_id)
    gateway = DirectOpenRouterGateway(
        secret_store=_Secrets(),
        transport=Transport(),
        resolver=Resolver(),
        base_url="https://openrouter.example/api/v1",
    )
    service = ModelCatalogService(
        {provider_id: GatewayCatalogSource(provider, gateway)}, {provider_id: provider}
    )
    body = await _read(client, api_app, users, credential_id, service)

    assert calls
    assert body["freshness"] == ("fresh" if status_code == 200 else "unavailable")
    assert bool(body["items"]) is (status_code == 200)
    assert body["live_account_catalog"] is True


@pytest.mark.parametrize("provider_id", ["deepseek", "google"])
@pytest.mark.parametrize("pending", [False, True])
async def test_stored_account_flag_is_false_with_or_without_a_pending_retry(
    client, api_app, session, users, monkeypatch, provider_id, pending
):
    """Unavailable bound HTTP sources stay stored, with or without a pending retry."""
    from uuid import UUID

    from ge_api.db.tables import UserCredential
    from ge_api.services.user_cli_models import request_listing

    credential_id = await _register(client, api_app, users, monkeypatch, provider_id)
    await seed_cli_listing(
        session,
        credential_id,
        harness=provider_id,
        version="*",
        slugs=[],
        reason="provider_unavailable",
    )
    if pending:
        credential = await session.get(UserCredential, UUID(credential_id))
        await request_listing(
            session,
            user_id=credential.user_id,
            harness=provider_id,
            kind=credential.kind,
            version="*",
            asked=credential.credential_id,
            sign_in=credential.credential_id,
        )
    calls = []

    def unexpected(request):
        """Record a forbidden live request from a stored account page read."""
        calls.append(request)
        return httpx.Response(503)

    source = HTTP_CATALOG_ADAPTERS[provider_id](
        MODEL_PROVIDERS[provider_id],
        _Secrets(),
        transport=httpx.AsyncClient(transport=httpx.MockTransport(unexpected)),
    )
    service = ModelCatalogService({provider_id: source}, MODEL_PROVIDERS)
    body = await _read(client, api_app, users, credential_id, service)

    assert body["freshness"] == "unavailable"
    assert body["items"] == []
    assert calls == []
    assert body["live_account_catalog"] is False


@pytest.mark.parametrize("own_key", [False, True])
async def test_catalog_only_source_is_live_only_on_the_own_key_fallback(
    client, api_app, users, monkeypatch, own_key
):
    """Own-key reads support list_models; other accounts require their own method."""
    provider = MODEL_PROVIDERS["deepseek"]
    if not own_key:
        provider = replace(provider, access_mode=AccessMode.SUBSCRIPTION_CLI)
    credential_id = await _register(
        client, api_app, users, monkeypatch, provider.credential_provider.value
    )
    calls = []

    class CatalogOnly:
        """A configured live source implementing the ordinary catalog protocol."""

        async def list_models(self, credential, freshness):
            """Report a live provider outage after recording the supplied credential."""
            calls.append(credential.credential_id)
            return unavailable_catalog(
                provider, provider.id, CatalogUnavailableReason.PROVIDER_UNAVAILABLE
            )

    service = ModelCatalogService({provider.id: CatalogOnly()}, {provider.id: provider})
    body = await _read(client, api_app, users, credential_id, service)

    assert len(calls) == int(own_key)
    assert body["freshness"] == "unavailable"
    assert body["live_account_catalog"] is own_key


@pytest.mark.parametrize("provider_id", [None, "codex", "openrouter"])
async def test_unknown_and_user_listed_providers_never_claim_a_live_account_read(
    client, api_app, users, monkeypatch, provider_id
):
    """Unresolved or unconfigured providers fail closed; USER_LISTED is stored."""
    credential_provider = "openrouter" if provider_id == "openrouter" else "openai"
    credential_id = await _register(
        client, api_app, users, monkeypatch, credential_provider
    )
    providers = {provider_id: MODEL_PROVIDERS[provider_id]} if provider_id else {}
    body = await _read(
        client, api_app, users, credential_id, ModelCatalogService({}, providers)
    )

    assert body["freshness"] == "unavailable"
    assert body["items"] == []
    assert body["live_account_catalog"] is False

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




DEEPSEEK_MODELS_BODY = (
    Path(__file__).resolve().parents[3]
    / "packages/ge-core/tests/fixtures/deepseek-models-2026-09-22.json"
).read_bytes()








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







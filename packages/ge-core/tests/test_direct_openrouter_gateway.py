"""193: the openrouter row's list endpoint needs no credential -- a caller
with none still reaches the live platform catalog, keyed by the row's own
`catalog_public` fact rather than a copy of the credential-scoped fetch path.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from ge_core.adapters.direct_openrouter_gateway import (
    DirectOpenRouterGateway,
    HttpResponse,
)
from ge_core.models.credential import (
    CredentialHealth,
    CredentialKind,
    CredentialProvider,
)
from ge_core.models.market import CredentialSource
from ge_core.ports.model_gateway import (
    CatalogFreshness,
    FreshnessRequirement,
    ModelCredentialRef,
)

#: The recorded (and trimmed) `GET https://openrouter.ai/api/v1/models`
#: response body (controller, 2026-09-08) -- exact item shape, 10 eligible
#: rows: `inclusionai/ling-3.0-flash-sante:free`, one `openrouter/` meta id,
#: one `~` alias id, one `:batch` id, and a handful of ordinary rows.
_OPENROUTER_FIXTURE = (
    Path(__file__).resolve().parents[3]
    / "packages/ge-core/tests/fixtures/openrouter-v1-models-2026-09-08.json"
)


class _SecretStore:
    def __init__(self, secret: str = "or-test-secret-never-render") -> None:
        self._secret = secret
        self.gets: list[str] = []

    async def get(self, ref: str) -> str:
        self.gets.append(ref)
        return self._secret


class _Resolver:
    async def resolve(self, host: str) -> tuple[str, ...]:
        assert host == "openrouter.example"
        return ("93.184.216.34",)


class _RecordingTransport:
    def __init__(self, body: bytes) -> None:
        self._body = body
        self.calls: list[dict[str, object]] = []

    async def get(self, url, **kwargs):
        self.calls.append({"url": url, **kwargs})
        return HttpResponse(status_code=200, headers={}, body=self._body)


def _credential() -> ModelCredentialRef:
    return ModelCredentialRef(
        credential_id=uuid4(),
        owner_id="dev-contributor",
        provider=CredentialProvider.OPENROUTER,
        kind=CredentialKind.API_KEY,
        secret_ref="vault/ref",
        health=CredentialHealth.VALID,
        source=CredentialSource.BYO_API_KEY,
    )


def _gateway(
    transport: _RecordingTransport, *, secret_store: _SecretStore
) -> DirectOpenRouterGateway:
    return DirectOpenRouterGateway(
        secret_store=secret_store,
        transport=transport,
        resolver=_Resolver(),
        base_url="https://openrouter.example/api/v1",
        clock=lambda: datetime(2026, 9, 8, 12, tzinfo=UTC),
    )


async def test_keyless_fetch_sends_no_authorization_header() -> None:
    """The named 193 test: a credential-less fetch of the recorded catalog
    sends no `Authorization` header and still surfaces the model whose
    absence from LiteLLM's frozen table opened this ticket."""
    body = _OPENROUTER_FIXTURE.read_bytes()
    transport = _RecordingTransport(body)
    store = _SecretStore()
    gateway = _gateway(transport, secret_store=store)

    catalog = await gateway.list_models(None, FreshnessRequirement.DISPLAY_ALLOW_STALE)

    assert catalog.freshness is CatalogFreshness.FRESH
    assert catalog.credential_id is None
    assert store.gets == []
    call = transport.calls[0]
    assert call["headers"] == {}
    assert "inclusionai/ling-3.0-flash-sante:free" in {
        model.provider_model_id for model in catalog.models
    }
    assert catalog.provider_total == len(catalog.models)


async def test_a_credentialed_fetch_still_sends_the_bearer_header() -> None:
    """Contrast case: the credential path this gateway already served is
    unchanged -- only the `None` branch is new (193)."""
    body = _OPENROUTER_FIXTURE.read_bytes()
    transport = _RecordingTransport(body)
    store = _SecretStore("or-test-secret-never-render")
    gateway = _gateway(transport, secret_store=store)

    catalog = await gateway.list_models(
        _credential(), FreshnessRequirement.DISPLAY_ALLOW_STALE
    )

    assert catalog.freshness is CatalogFreshness.FRESH
    assert store.gets == ["vault/ref"]
    call = transport.calls[0]
    assert call["headers"] == {"Authorization": "Bearer or-test-secret-never-render"}


async def test_keyless_and_credentialed_fetches_cache_independently() -> None:
    """The anonymous platform catalog and a caller's own credential-scoped
    fetch never collide in the single-flight cache (193: same code path,
    a `None`-safe key, not a copy)."""
    body = _OPENROUTER_FIXTURE.read_bytes()
    transport = _RecordingTransport(body)
    gateway = _gateway(transport, secret_store=_SecretStore())

    await gateway.list_models(None, FreshnessRequirement.DISPLAY_ALLOW_STALE)
    await gateway.list_models(None, FreshnessRequirement.DISPLAY_ALLOW_STALE)
    await gateway.list_models(_credential(), FreshnessRequirement.DISPLAY_ALLOW_STALE)

    # One fetch reused across the two keyless calls, plus one for the
    # distinct credentialed call -- never a shared cache entry.
    assert len(transport.calls) == 2

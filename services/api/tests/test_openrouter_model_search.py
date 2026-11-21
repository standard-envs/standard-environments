"""The bounded, searchable OpenRouter catalog query (ticket 169): search and
page over the full retained snapshot, not just the first page sent."""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

import httpx

from ge_api.services.platform_catalogs import store_platform_catalog
from ge_api.testing import as_user
from ge_core.models.credential import CredentialProvider
from ge_core.ports.model_gateway import (
    CatalogFreshness,
    CatalogModel,
    ModelCatalog,
    ModelPrice,
)


class _FakeGateway:
    def __init__(self, catalog: ModelCatalog) -> None:
        self.catalog = catalog
        self.calls: list[object] = []

    async def list_models(self, credential, freshness):
        self.calls.append((credential, freshness))
        # 193: the openrouter row is `catalog_public`, so this is reached with
        # no credential too -- a caller's own key is no longer required.
        credential_id = credential.credential_id if credential is not None else None
        return dataclasses.replace(self.catalog, credential_id=credential_id)


async def _serve(api_app, session, catalog: ModelCatalog) -> None:
    """Answer *catalog* from the gateway and store it as the public row (37)."""
    api_app.state.services = dataclasses.replace(
        api_app.state.services, model_gateway=_FakeGateway(catalog)
    )
    await store_platform_catalog(session, "openrouter", catalog)


async def _register_openrouter_credential(
    client: httpx.AsyncClient, headers: dict[str, str]
) -> UUID:
    created = await client.post(
        "/settings/credentials",
        json={
            "provider": "openrouter",
            "kind": "api_key",
            "label": "openrouter_key",
            "secret": "sk-or-v1-production-shaped-A9x_Kd3Qw8Ex2m",
        },
        headers=headers,
    )
    assert created.status_code == 201, created.text
    return UUID(created.json()["credential_id"])


def _catalog(
    credential_id: UUID | None, models: tuple[CatalogModel, ...]
) -> ModelCatalog:
    observed = datetime(2026, 9, 3, tzinfo=UTC)
    return ModelCatalog(
        provider=CredentialProvider.OPENROUTER,
        credential_id=credential_id,
        endpoint="https://openrouter.example/api/v1",
        freshness=CatalogFreshness.FRESH,
        models=models,
        observed_at=observed,
        fresh_until=observed + timedelta(seconds=300),
        stale_until=observed + timedelta(seconds=1800),
        provider_total=len(models),
    )


def _bulk_models(count: int) -> tuple[CatalogModel, ...]:
    return tuple(
        CatalogModel(
            provider_model_id=f"vendor/model-{i:04d}",
            harbor_model_name=f"openrouter/vendor/model-{i:04d}",
            display_name=f"Model {i:04d}",
        )
        for i in range(count)
    )


async def test_search_finds_a_model_past_the_old_512_cutoff_by_exact_id(
    client: httpx.AsyncClient, api_app, session, users: dict[str, str]
) -> None:
    """An exact-id search finds model 550 of a 600-model stored snapshot."""
    headers = as_user(users["contributor"])
    credential_id = await _register_openrouter_credential(client, headers)
    await _serve(api_app, session, _catalog(credential_id, _bulk_models(600)))

    response = await client.get(
        "/agents/openrouter/models?q=vendor/model-0550", headers=headers
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["provider_total"] == 600
    assert [item["provider_model_id"] for item in body["items"]] == [
        "vendor/model-0550"
    ]


async def test_pagination_covers_the_whole_snapshot_without_duplicates_or_omissions(
    client: httpx.AsyncClient, api_app, session, users: dict[str, str]
) -> None:
    """Paging by 100 returns all 600 stored models exactly once."""
    headers = as_user(users["contributor"])
    credential_id = await _register_openrouter_credential(client, headers)
    await _serve(api_app, session, _catalog(credential_id, _bulk_models(600)))

    seen: list[str] = []
    offset = 0
    while True:
        response = await client.get(
            f"/agents/openrouter/models?limit=100&offset={offset}", headers=headers
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["total"] == 600
        if not body["items"]:
            break
        seen.extend(item["provider_model_id"] for item in body["items"])
        offset += 100

    assert len(seen) == 600
    assert len(set(seen)) == 600


async def test_response_serializes_has_more(
    client: httpx.AsyncClient, api_app, session, users: dict[str, str]
) -> None:
    """PR 236, CodeRabbit minor: a plain @property never reaches the wire."""
    headers = as_user(users["contributor"])
    credential_id = await _register_openrouter_credential(client, headers)
    await _serve(api_app, session, _catalog(credential_id, _bulk_models(600)))

    first_page = await client.get(
        "/agents/openrouter/models?limit=100&offset=0", headers=headers
    )
    assert first_page.status_code == 200, first_page.text
    assert first_page.json()["has_more"] is True

    last_page = await client.get(
        "/agents/openrouter/models?limit=100&offset=500", headers=headers
    )
    assert last_page.status_code == 200, last_page.text
    assert last_page.json()["has_more"] is False


async def test_search_ranks_exact_and_prefix_ahead_of_substring(
    client: httpx.AsyncClient, api_app, session, users: dict[str, str]
) -> None:
    """An exact name match ranks above a prefix match, then a substring-only match."""
    headers = as_user(users["contributor"])
    credential_id = await _register_openrouter_credential(client, headers)
    models = (
        CatalogModel(
            provider_model_id="acme/ling-flash",
            harbor_model_name="openrouter/acme/ling-flash",
            display_name="Ling Flash",
        ),
        CatalogModel(
            provider_model_id="acme/flash-ling",
            harbor_model_name="openrouter/acme/flash-ling",
            display_name="Flash Ling",
        ),
        CatalogModel(
            provider_model_id="acme/ling",
            harbor_model_name="openrouter/acme/ling",
            display_name="Ling",
        ),
    )
    await _serve(api_app, session, _catalog(credential_id, models))

    response = await client.get("/agents/openrouter/models?q=ling", headers=headers)

    assert response.status_code == 200, response.text
    # Exact display-name match ("Ling"), then a display-name prefix match
    # ("Ling Flash"), then a substring-only match -- ranked last.
    assert [item["provider_model_id"] for item in response.json()["items"]] == [
        "acme/ling",
        "acme/ling-flash",
        "acme/flash-ling",
    ]


async def test_free_only_filter_keeps_zero_priced_models_and_drops_paid(
    client: httpx.AsyncClient, api_app, session, users: dict[str, str]
) -> None:
    """The free-only filter keeps zero-priced models and drops paid ones."""
    headers = as_user(users["contributor"])
    credential_id = await _register_openrouter_credential(client, headers)
    observed = datetime(2026, 9, 3, tzinfo=UTC)
    free_price = ModelPrice(
        input_usd_per_token=Decimal("0"),
        output_usd_per_token=Decimal("0"),
        observed_at=observed,
    )
    paid_price = ModelPrice(
        input_usd_per_token=Decimal("0.000002"),
        output_usd_per_token=Decimal("0.000008"),
        observed_at=observed,
    )
    models = (
        CatalogModel(
            provider_model_id="acme/free-model",
            harbor_model_name="openrouter/acme/free-model",
            display_name="Free Model",
            price=free_price,
        ),
        CatalogModel(
            provider_model_id="acme/paid-model",
            harbor_model_name="openrouter/acme/paid-model",
            display_name="Paid Model",
            price=paid_price,
        ),
    )
    await _serve(api_app, session, _catalog(credential_id, models))

    response = await client.get(
        "/agents/openrouter/models?free_only=true", headers=headers
    )

    assert response.status_code == 200, response.text
    assert [item["provider_model_id"] for item in response.json()["items"]] == [
        "acme/free-model"
    ]


async def test_revoking_the_credential_falls_back_to_the_public_platform_catalog(
    client: httpx.AsyncClient, api_app, session, users: dict[str, str]
) -> None:
    """193: revoking a BYO key no longer empties the search -- the openrouter
    row's list endpoint needs no credential, so the platform catalog remains."""
    headers = as_user(users["contributor"])
    credential_id = await _register_openrouter_credential(client, headers)
    await _serve(api_app, session, _catalog(credential_id, _bulk_models(3)))

    before = await client.get("/agents/openrouter/models", headers=headers)
    assert before.status_code == 200, before.text
    assert before.json()["total"] == 3

    revoked = await client.delete(
        f"/settings/credentials/{credential_id}", headers=headers
    )
    assert revoked.status_code == 200, revoked.text

    after = await client.get("/agents/openrouter/models", headers=headers)

    assert after.status_code == 200, after.text
    body = after.json()
    assert body["total"] == 3
    assert body["freshness"] == "fresh"
    assert body["reason"] is None


async def test_no_openrouter_credential_still_reaches_the_public_platform_catalog(
    client: httpx.AsyncClient, api_app, session, users: dict[str, str]
) -> None:
    """193: the paged search answers a caller with no OpenRouter credential
    from the public platform catalog, fresh, with the live eligible count."""
    headers = as_user(users["contributor"])
    models = (
        CatalogModel(
            provider_model_id="inclusionai/ling-3.0-flash-sante:free",
            harbor_model_name="openrouter/inclusionai/ling-3.0-flash-sante:free",
            display_name="Ling 3.0 Flash Sante (free)",
        ),
        CatalogModel(
            provider_model_id="acme/paid-model",
            harbor_model_name="openrouter/acme/paid-model",
            display_name="Paid Model",
        ),
    )
    await _serve(api_app, session, _catalog(None, models))

    response = await client.get("/agents/openrouter/models", headers=headers)

    assert response.status_code == 200, response.text
    body = response.json()
    assert [item["provider_model_id"] for item in body["items"]] == [
        "inclusionai/ling-3.0-flash-sante:free",
        "acme/paid-model",
    ]
    assert body["total"] == 2
    assert body["provider_total"] == 2
    assert body["freshness"] == "fresh"
    assert body["reason"] is None


async def test_a_revoked_openrouter_key_never_blanks_the_public_catalog(
    client, session, users, api_app
) -> None:
    """193 (Macroscope): revoking the caller's own key clears launch identity
    but must not replace the platform's public catalog with `credential_unusable`."""
    from ge_api.deps import get_model_catalogs
    from ge_core.adapters.model_catalogs import build_model_catalog_service

    headers = as_user(users["contributor"])
    credential_id = await _register_openrouter_credential(client, headers)
    api_app.dependency_overrides[get_model_catalogs] = lambda: (
        build_model_catalog_service(
            _FakeGateway(
                _catalog(
                    None,
                    (
                        CatalogModel(
                            provider_model_id="inclusionai/ling-3.0-flash-sante:free",
                            harbor_model_name="openrouter/inclusionai/ling-3.0-flash-sante:free",
                            display_name="Ling 3.0 Flash Sante",
                        ),
                    ),
                )
            ),
            secret_store=object(),
            http_adapters={},
        )
    )
    revoked = await client.delete(
        f"/settings/credentials/{credential_id}", headers=headers
    )
    assert revoked.status_code in (200, 204), revoked.text

    response = await client.get("/agents/openrouter/models?q=ling", headers=headers)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["freshness"] == "fresh" and body["reason"] is None
    assert [m["provider_model_id"] for m in body["items"]] == [
        "inclusionai/ling-3.0-flash-sante:free"
    ]

"""The picker's two roster reads: every verdict with no model lists, then one
agent in full once it is picked."""

from __future__ import annotations

import dataclasses
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx
import pytest

from ge_api.testing import as_user
from ge_core.adapters.model_catalogs import build_model_catalog_service
from ge_core.harbor import harness_registry
from ge_core.harbor.harness_registry import HarnessRegistryView
from ge_core.models.credential import CredentialProvider
from ge_core.ports.model_gateway import (
    CatalogFreshness,
    CatalogModel,
    ModelCatalog,
    ModelPrice,
)

_OBSERVED = datetime(2026, 9, 29, 12, tzinfo=UTC)
_CODEX_SECRET = json.dumps(
    {
        "tokens": {
            "access_token": "eyJhbGciOiJSUzI1NiJ9.payload.signature",
            "refresh_token": "rt_" + "E4pLm7q" * 6,
        }
    }
)


class _OpenRouter:
    """The public OpenRouter row, as `test_agents_roster._RosterGateway` serves it."""

    def __init__(self) -> None:
        model = CatalogModel(
            provider_model_id="openai/gpt-4.1",
            harbor_model_name="openrouter/openai/gpt-4.1",
            display_name="GPT 4.1",
            context_length=1048576,
            input_modalities=("text",),
            output_modalities=("text",),
            supported_parameters=("tools",),
            price=ModelPrice(
                input_usd_per_token=Decimal("0"),
                output_usd_per_token=Decimal("0"),
                observed_at=_OBSERVED,
            ),
        )
        self.catalog = ModelCatalog(
            provider=CredentialProvider("openrouter"),
            credential_id=None,
            endpoint="https://openrouter.example/api/v1",
            freshness=CatalogFreshness.FRESH,
            models=(model,),
            observed_at=_OBSERVED,
            fresh_until=_OBSERVED + timedelta(days=7),
            stale_until=_OBSERVED + timedelta(days=8),
            provider_total=1,
        )

    async def list_models(self, credential, freshness):
        del freshness
        return dataclasses.replace(
            self.catalog,
            credential_id=credential.credential_id if credential is not None else None,
        )


@pytest.fixture
async def picker(api_app, client: httpx.AsyncClient, session, users: dict[str, str]):
    """A caller with a codex subscription (listed at 0.159.3), a Claude token (not
    listed yet) and an OpenRouter key, so native, CLI and OpenRouter-derived
    verdicts all appear on one roster."""
    from ge_api.adapters.harbor_roster import clear_native_agent_cache
    from ge_api.deps import get_harness_registry, get_model_catalogs
    from ge_api.testing import seed_cli_listing

    headers = as_user(users["contributor"])
    ids = {}
    for provider, kind, label, secret in (
        ("openai", "oauth_subscription", "codex subscription", _CODEX_SECRET),
        (
            "anthropic",
            "oauth_subscription",
            "claude subscription",
            "sk-ant-oat01-" + "A9x_Kd3" * 8,
        ),
        (
            "openrouter",
            "api_key",
            "OpenRouter key",
            "sk-or-v1-production-shaped-A9x_Kd3Qw8Ex2m",
        ),
    ):
        created = await client.post(
            "/settings/credentials",
            json={"provider": provider, "kind": kind, "label": label, "secret": secret},
            headers=headers,
        )
        assert created.status_code == 201, created.text
        ids[provider] = created.json()["credential_id"]
    await seed_cli_listing(
        session,
        ids["openai"],
        harness="codex",
        version="0.159.3",
        slugs=["gpt-5.6-sol"],
    )

    async def retained_registry() -> HarnessRegistryView:
        return HarnessRegistryView.from_snapshot(
            harness_registry.discover_harness_registry(generated_at=datetime.now(UTC))
        )

    service = build_model_catalog_service(_OpenRouter())
    api_app.dependency_overrides[get_harness_registry] = retained_registry
    api_app.dependency_overrides[get_model_catalogs] = lambda: service
    clear_native_agent_cache()
    try:
        yield headers
    finally:
        clear_native_agent_cache()
        api_app.dependency_overrides.pop(get_model_catalogs)
        api_app.dependency_overrides.pop(get_harness_registry)


def _verdicts(page: dict) -> dict[str, tuple]:
    return {
        item["name"]: (
            item["state"],
            item["reason"],
            item["satisfying_credential_id"],
            item["credential_choice_required"],
            [choice["credential_id"] for choice in item["credential_choices"]],
        )
        for item in page["items"]
    }


async def test_deferred_roster_runs_no_cli_and_keeps_every_verdict(
    client: httpx.AsyncClient, picker, session, users: dict[str, str]
) -> None:
    headers = picker
    deferred = await client.get("/agents?limit=200&defer_models=true", headers=headers)

    assert deferred.status_code == 200, deferred.text
    # Deferred reads ask the main VM for nothing; only a picked agent's read does.
    assert await _requested(session, users["contributor"]) == {}
    full = await client.get("/agents?limit=200", headers=headers)
    assert full.status_code == 200, full.text
    assert "models_deferred" not in full.json()
    assert set(await _requested(session, users["contributor"])) == {"claude-code"}
    page = deferred.json()
    assert page["models_deferred"] is True
    assert _verdicts(page) == _verdicts(full.json())
    by_name = {item["name"]: item for item in page["items"]}
    # OpenRouter-derived verdicts still hold without their model lists.
    assert by_name["trae-agent"]["state"] == "available"
    assert by_name["aider"]["state"] == "unavailable"
    for item in page["items"]:
        assert item["model_catalog"]["choices"] == []
        assert item["gateway_models"] is None
        assert item["self_hosted_models"] is None
        assert item["model_routes"] == []
        for choice in item["credential_choices"]:
            assert choice["model_catalog"]["choices"] == []


async def test_one_agent_read_equals_its_full_row_and_skips_other_clis(
    client: httpx.AsyncClient, picker, session, users: dict[str, str]
) -> None:
    headers = picker
    codex = await client.get("/agents?agent=codex", headers=headers)

    assert codex.status_code == 200, codex.text
    # Reading codex asks for no other CLI's list.
    assert await _requested(session, users["contributor"]) == {}
    full = await client.get("/agents?limit=200", headers=headers)
    assert full.status_code == 200, full.text
    rows = {item["name"]: item for item in full.json()["items"]}
    assert codex.json()["total"] == 1
    assert codex.json()["items"] == [rows["codex"]]
    assert rows["codex"]["model_catalog"]["choices"] == ["openai/gpt-5.6-sol"]
    for name in ("trae-agent", "claude-code"):
        one = await client.get(f"/agents?agent={name}", headers=headers)
        assert one.status_code == 200, one.text
        assert one.json()["items"] == [rows[name]]


async def test_the_preferred_credential_catalog_is_enumerated_once(
    client: httpx.AsyncClient, picker, session, users: dict[str, str]
) -> None:
    """The preferred row reuses its offered choice's list: one sign-in with no
    list yet is requested from the main VM once, not once per read path."""
    headers = as_user(users["dev"])
    created = await client.post(
        "/settings/credentials",
        json={
            "provider": "openai",
            "kind": "api_key",
            "label": "codex key",
            "secret": "sk-proj-" + "Nq2Fz8w" * 7,
        },
        headers=headers,
    )
    assert created.status_code == 201, created.text
    response = await client.get("/agents?agent=codex", headers=headers)
    assert response.status_code == 200, response.text
    codex = response.json()["items"][0]
    assert codex["satisfying_credential_id"] == created.json()["credential_id"]
    assert codex["model_catalog"]["reason"] == "listing"
    assert await _requested(session, users["dev"]) == {
        "codex": [(created.json()["credential_id"], "0.159.3")]
    }


async def test_an_unknown_agent_is_a_404(client: httpx.AsyncClient, picker) -> None:
    headers = picker
    response = await client.get("/agents?agent=no-such-agent", headers=headers)
    assert response.status_code == 404, response.text


async def _requested(session, user_id: str) -> dict[str, list[tuple[str, str]]]:
    """Listings each CLI has waiting for the main VM, by harness."""
    import sqlalchemy as sa

    from ge_api.db.tables import UserCliModels

    rows = await session.scalars(
        sa.select(UserCliModels)
        .where(UserCliModels.user_id == user_id)
        .execution_options(populate_existing=True)
    )
    return {
        row.harness: [(r["credential_id"], r["version"]) for r in row.requested]
        for row in rows
        if row.requested
    }

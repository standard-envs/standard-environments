"""Every provider with an upstream row funds an own-key gateway route (2026-10-22)."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from ge_core.adapters.model_catalogs import ModelCatalogService
from ge_core.models.credential import CredentialProvider
from ge_core.models.model_providers import (
    MODEL_PROVIDERS,
    litellm_byok_provider,
    litellm_byok_provider_for_model,
    own_key_gateway_providers,
)
from ge_core.models.platform_gateway_providers import PLATFORM_GATEWAY_PROVIDERS
from ge_core.models.provider_upstreams import (
    CACHE_CONTROL_INJECTION_POINTS,
    PROVIDER_UPSTREAMS,
)
from ge_core.ports.model_gateway import (
    CatalogFreshness,
    CatalogModel,
    CatalogUnavailableReason,
    FreshnessRequirement,
    ModelCatalog,
    ModelPrice,
)

_FIXTURES = Path(__file__).parent / "fixtures"


def _ids(name: str) -> list[str]:
    """Model ids from a recorded `/models` body."""
    return [item["id"] for item in json.loads((_FIXTURES / name).read_text())["data"]]


@pytest.mark.parametrize("provider", sorted(PROVIDER_UPSTREAMS))
def test_every_upstream_provider_funds_an_own_key_route(
    provider: CredentialProvider,
) -> None:
    """Each upstream provider has one own-key row, found by provider and prefix."""
    row = litellm_byok_provider(provider)
    assert row is not None and row.upstream is PROVIDER_UPSTREAMS[provider]
    assert provider in own_key_gateway_providers()
    assert litellm_byok_provider_for_model(row.harbor_model_name("m")) is row


def test_anthropic_and_openai_keys_fund_own_key_routes() -> None:
    """The opencode bug: a saved Anthropic or OpenAI key had no gateway route."""
    for provider in (CredentialProvider.ANTHROPIC, CredentialProvider.OPENAI):
        row = litellm_byok_provider(provider)
        assert row is not None and row.credential_provider is provider


def test_the_platform_table_reads_its_upstream_rows() -> None:
    """The operator-funded table states no endpoint or marker of its own."""
    for provider_id, platform in PLATFORM_GATEWAY_PROVIDERS.items():
        upstream = PROVIDER_UPSTREAMS[CredentialProvider(provider_id)]
        assert platform.api_base == upstream.api_base
        assert platform.upstream_model_prefix == upstream.litellm_provider
        assert platform.catalog_path == upstream.catalog_path


def test_only_unmarked_caching_upstreams_get_markers() -> None:
    """Probes 2026-10-22: an unmarked Anthropic call cached nothing; OpenAI cached
    3,840 of 4,028 prompt tokens with or without markers."""
    points = [dict(point) for point in CACHE_CONTROL_INJECTION_POINTS]
    anthropic = PROVIDER_UPSTREAMS[CredentialProvider.ANTHROPIC]
    openai = PROVIDER_UPSTREAMS[CredentialProvider.OPENAI]
    assert anthropic.cache_control_points("claude-haiku-5-5") == points
    assert openai.cache_control_points("gpt-5.4-mini") is None


def test_every_recorded_anthropic_model_matches_one_openrouter_price() -> None:
    """Every id in the recorded Anthropic listing finds exactly one OpenRouter price."""
    upstream = PROVIDER_UPSTREAMS[CredentialProvider.ANTHROPIC]
    openrouter = frozenset(_ids("openrouter-models-2026-10-22.json"))
    matched = {
        model_id: upstream.openrouter_match(model_id, openrouter)
        for model_id in _ids("anthropic-models-2026-10-22.json")
    }
    assert None not in matched.values()
    assert matched["claude-haiku-5-5"] == "anthropic/claude-haiku-5.5"
    assert matched["claude-opus-4-5-20251101"] == "anthropic/claude-opus-4.5"


def test_an_ambiguous_or_foreign_openrouter_id_prices_nothing() -> None:
    """Two candidate ids, or one outside the namespace, price nothing."""
    upstream = PROVIDER_UPSTREAMS[CredentialProvider.ANTHROPIC]
    twins = frozenset({"anthropic/claude-x-1.5", "anthropic/claude-x-1-5"})
    assert upstream.openrouter_match("claude-x-1-5", twins) is None
    assert upstream.openrouter_match("gpt-5.4", frozenset({"openai/gpt-5.4"})) is None


class _Listing:
    """A catalog source answering with fixed models."""

    def __init__(
        self,
        provider: CredentialProvider,
        models: tuple[CatalogModel, ...],
        *,
        freshness: CatalogFreshness = CatalogFreshness.FRESH,
        reason: CatalogUnavailableReason | None = None,
    ):
        """Answer for `provider` with these models, at this freshness."""
        self._provider = provider
        self._models = models
        self._freshness = freshness
        self._reason = reason

    async def list_models(self, credential, freshness) -> ModelCatalog:
        """The fixed catalog this fake answers with."""
        now = datetime.now(UTC)
        return ModelCatalog(
            provider=self._provider,
            credential_id=None,
            endpoint="https://example.test/models",
            freshness=self._freshness,
            reason=self._reason,
            models=self._models,
            observed_at=now,
            fresh_until=now + timedelta(minutes=5),
            stale_until=None,
        )


def _model(model_id: str, prefix: str, price: ModelPrice | None = None) -> CatalogModel:
    """One listed model under `prefix`, priced when `price` is given."""
    return CatalogModel(
        provider_model_id=model_id,
        harbor_model_name=f"{prefix}/{model_id}",
        display_name=model_id,
        price=price,
    )


async def test_an_unpriced_own_key_listing_takes_openrouters_price() -> None:
    """An own-key listing takes OpenRouter's price; a native one stays unpriced."""
    price = ModelPrice(
        input_usd_per_token=Decimal("0.0000001"),
        output_usd_per_token=Decimal("0.0000005"),
        input_cache_read_usd_per_token=Decimal("0.00000001"),
        input_cache_write_usd_per_token=Decimal("0.000000125"),
        observed_at=datetime.now(UTC),
    )
    service = ModelCatalogService(
        {
            "anthropic": _Listing(
                CredentialProvider.ANTHROPIC,
                (
                    _model("claude-haiku-5-5", "anthropic"),
                    _model("claude-unlisted-9", "anthropic"),
                ),
            ),
            "openrouter": _Listing(
                CredentialProvider.OPENROUTER,
                (_model("anthropic/claude-haiku-5.5", "openrouter", price),),
            ),
        },
        MODEL_PROVIDERS,
    )

    catalog = await service.own_key_catalog(
        "anthropic", credential=None, freshness=FreshnessRequirement.ADMISSION_FRESH
    )
    native = await service.catalog(
        "anthropic", freshness=FreshnessRequirement.ADMISSION_FRESH
    )

    by_id = {model.provider_model_id: model for model in catalog.models}
    assert by_id["claude-haiku-5-5"].price == price
    assert by_id["claude-unlisted-9"].price is None
    # A native listing never reaches for OpenRouter: its prices go unused there.
    assert all(model.price is None for model in native.models)


async def test_an_expired_static_price_takes_openrouters_fresh_price() -> None:
    """Review (PR 1152): DeepSeek's expired row price left its listing stale, so
    admission refused although OpenRouter, the last resort, prices the model."""
    now = datetime.now(UTC)
    expired = ModelPrice(
        input_usd_per_token=Decimal("0.00000027"),
        output_usd_per_token=Decimal("0.0000011"),
        observed_at=now - timedelta(days=31),
    )
    fresh = ModelPrice(
        input_usd_per_token=Decimal("0.0000003"),
        output_usd_per_token=Decimal("0.0000012"),
        observed_at=now,
    )
    listed = replace(
        _model("deepseek-flash", "deepseek", expired),
        availability_reason=CatalogUnavailableReason.CACHE_EXPIRED,
    )
    service = ModelCatalogService(
        {
            "deepseek": _Listing(
                CredentialProvider.DEEPSEEK,
                (listed,),
                freshness=CatalogFreshness.STALE,
                reason=CatalogUnavailableReason.CACHE_EXPIRED,
            ),
            "openrouter": _Listing(
                CredentialProvider.OPENROUTER,
                (_model("deepseek/deepseek-flash", "openrouter", fresh),),
            ),
        },
        MODEL_PROVIDERS,
    )

    catalog = await service.own_key_catalog(
        "deepseek", credential=None, freshness=FreshnessRequirement.ADMISSION_FRESH
    )

    assert catalog.freshness is CatalogFreshness.FRESH and catalog.reason is None
    (model,) = catalog.models
    assert model.price == fresh and model.availability_reason is None


async def test_own_key_pricing_follows_the_services_own_provider_rows() -> None:
    """Review (PR 1152): the price fallback matched the module table by identity, so a
    service built with its own copy of the Anthropic row skipped OpenRouter."""
    price = ModelPrice(
        input_usd_per_token=Decimal("0.0000001"),
        output_usd_per_token=Decimal("0.0000005"),
        observed_at=datetime.now(UTC),
    )
    rows = {**MODEL_PROVIDERS, "anthropic": replace(MODEL_PROVIDERS["anthropic"])}
    service = ModelCatalogService(
        {
            "anthropic": _Listing(
                CredentialProvider.ANTHROPIC, (_model("claude-haiku-5-5", "anthropic"),)
            ),
            "openrouter": _Listing(
                CredentialProvider.OPENROUTER,
                (_model("anthropic/claude-haiku-5.5", "openrouter", price),),
            ),
        },
        rows,
    )

    catalog = await service.own_key_catalog(
        "anthropic", credential=None, freshness=FreshnessRequirement.ADMISSION_FRESH
    )

    assert catalog.models[0].price == price


async def test_an_own_key_openrouter_route_lists_the_keys_own_account() -> None:
    """Live roster, 2026-10-22: OpenRouter's public catalog ignored the key, so the
    listing carried no credential and the roster dropped the route."""
    from uuid import uuid4

    from ge_core.adapters.model_catalogs import GatewayCatalogSource
    from ge_core.models.credential import CredentialHealth, CredentialKind
    from ge_core.models.market import CredentialSource
    from ge_core.ports.model_gateway import ModelCredentialRef

    key = ModelCredentialRef(
        credential_id=uuid4(),
        secret_ref="secret://key",
        owner_id="dev-admin",
        provider=CredentialProvider.OPENROUTER,
        kind=CredentialKind.API_KEY,
        health=CredentialHealth.UNKNOWN,
        source=CredentialSource.BYO_API_KEY,
    )

    class _Gateway:
        """OpenRouter's catalog, scoped to the key when one is forced."""

        async def list_models(self, credential, freshness) -> ModelCatalog:
            """One model, carrying the key it was listed with."""
            now = datetime.now(UTC)
            return ModelCatalog(
                provider=CredentialProvider.OPENROUTER,
                credential_id=None if credential is None else credential.credential_id,
                endpoint="https://openrouter.ai/api/v1/models",
                freshness=CatalogFreshness.FRESH,
                models=(_model("anthropic/claude-haiku-5.5", "openrouter"),),
                observed_at=now,
                fresh_until=None,
                stale_until=None,
            )

    row = MODEL_PROVIDERS["openrouter"]
    assert row.catalog_public
    service = ModelCatalogService(
        {"openrouter": GatewayCatalogSource(row, _Gateway())}, MODEL_PROVIDERS
    )

    catalog = await service.own_key_catalog(
        "openrouter", credential=key, freshness=FreshnessRequirement.ADMISSION_FRESH
    )

    assert catalog.credential_id == key.credential_id

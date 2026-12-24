"""Every provider with an upstream row funds an own-key gateway route (2026-10-22)."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from fnmatch import fnmatchcase
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from ge_cli_core.models.model_providers import (
    MODEL_PROVIDERS,
    litellm_byok_provider,
    litellm_byok_provider_for_model,
    own_key_gateway_providers,
)
from ge_cli_core.models.platform_gateway_providers import PLATFORM_GATEWAY_PROVIDERS
from ge_cli_core.models.provider_upstreams import (
    CACHE_CONTROL_INJECTION_POINTS,
    PROVIDER_UPSTREAMS,
)
from ge_core.adapters.cheaperinference_catalog import current_price
from ge_core.adapters.model_catalogs import ModelCatalogService, OpenRouterPriceIndex
from ge_core.cli_listing import model_from_json, model_to_json
from ge_core.models.credential import CredentialProvider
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
        # A stale answer, as `_fallback` serves it, is past fresh but not past stale.
        stale = self._freshness is CatalogFreshness.STALE
        observed_at = now - timedelta(minutes=10) if stale else now
        return ModelCatalog(
            provider=self._provider,
            credential_id=None,
            endpoint="https://example.test/models",
            freshness=self._freshness,
            reason=self._reason,
            models=self._models,
            observed_at=observed_at,
            fresh_until=observed_at + timedelta(minutes=5),
            stale_until=observed_at + timedelta(minutes=30) if stale else None,
        )


def _model(model_id: str, prefix: str, price: ModelPrice | None = None) -> CatalogModel:
    """One listed model under `prefix`, priced when `price` is given."""
    return CatalogModel(
        provider_model_id=model_id,
        harbor_model_name=f"{prefix}/{model_id}",
        display_name=model_id,
        price=price,
    )


async def test_single_and_indexed_quotes_preserve_unique_fresh_matches() -> None:
    """Duplicate IDs keep their last price. Ambiguous names get none."""
    first = ModelPrice(Decimal("0.000001"), Decimal("0.000002"), datetime.now(UTC))
    last = replace(first, input_usd_per_token=Decimal("0.000003"))
    public = _Listing(
        CredentialProvider.OPENROUTER,
        (
            _model("anthropic/chat/v1.2", "openrouter", first),
            _model("anthropic/chat/v1.2", "openrouter", last),
            _model("anthropic/chat/v1-2", "openrouter"),
            _model("openai/chat/v1-2", "openrouter", first),
            _model("anthropic/alt-4.5", "openrouter", first),
            _model("anthropic/alt-4-5", "openrouter", last),
        ),
    )
    service = ModelCatalogService({"openrouter": public})
    snapshot = await public.list_models(None, FreshnessRequirement.ADMISSION_FRESH)
    stale = replace(snapshot, freshness=CatalogFreshness.STALE)
    for source in (snapshot, OpenRouterPriceIndex(snapshot)):
        assert (
            service.openrouter_price_for("anthropic", "CHAT/v1-2-20261101", source)
            == last
        )
        assert service.openrouter_price_for("anthropic", "alt-4-5", source) is None
        assert service.openrouter_price_for("openai", "chat/v1.2", source) == first
        assert service.openrouter_price_for("unknown", "chat/v1.2", source) is None
    for source in (stale, OpenRouterPriceIndex(stale)):
        assert service.openrouter_price_for("anthropic", "chat/v1.2", source) is None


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


async def test_an_own_key_listing_takes_no_price_from_a_stale_openrouter_list() -> None:
    """After a failed refresh OpenRouter's gateway serves its cached list stale, prices
    and all (`_fallback`); no own-key model borrows those prices (PR 2570 r4)."""
    price = ModelPrice(
        input_usd_per_token=Decimal("0.0000001"),
        output_usd_per_token=Decimal("0.0000005"),
        observed_at=datetime.now(UTC),
    )
    stale = replace(
        _model("anthropic/claude-haiku-5.5", "openrouter", price),
        availability_reason=CatalogUnavailableReason.CACHE_EXPIRED,
    )
    service = ModelCatalogService(
        {
            "anthropic": _Listing(
                CredentialProvider.ANTHROPIC, (_model("claude-haiku-5-5", "anthropic"),)
            ),
            "openrouter": _Listing(
                CredentialProvider.OPENROUTER,
                (stale,),
                freshness=CatalogFreshness.STALE,
                reason=CatalogUnavailableReason.CACHE_EXPIRED,
            ),
        },
        MODEL_PROVIDERS,
    )

    catalog = await service.own_key_catalog(
        "anthropic",
        credential=None,
        freshness=FreshnessRequirement.DISPLAY_ALLOW_STALE,
    )

    assert [model.price for model in catalog.models] == [None]


async def test_an_own_key_keeps_the_rows_price_past_its_window() -> None:
    """A saved key's route never swaps a hand-checked rate for another seller's
    (2026-12-24); a model the row does not price still takes OpenRouter's."""
    now = datetime.now(UTC)
    checked = (now - timedelta(days=31)).date()
    old = ModelPrice(
        input_usd_per_token=Decimal("0.00000027"),
        output_usd_per_token=Decimal("0.0000011"),
        observed_at=now - timedelta(days=31),
    )
    other_seller = ModelPrice(
        input_usd_per_token=Decimal("0.000000756"),
        output_usd_per_token=Decimal("0.000001586"),
        observed_at=now,
    )
    row = MODEL_PROVIDERS["deepseek"]
    row = replace(
        row,
        static_prices=tuple(
            replace(price, verified_on=checked) for price in row.static_prices
        ),
    )
    ids = ("deepseek-flash", "deepseek-v4-pro", "deepseek-unrowed")
    service = ModelCatalogService(
        {
            "deepseek": _Listing(
                CredentialProvider.DEEPSEEK,
                tuple(
                    replace(
                        _model(model_id, "deepseek", old),
                        availability_reason=CatalogUnavailableReason.CACHE_EXPIRED,
                    )
                    for model_id in ids
                ),
                freshness=CatalogFreshness.STALE,
                reason=CatalogUnavailableReason.CACHE_EXPIRED,
            ),
            "openrouter": _Listing(
                CredentialProvider.OPENROUTER,
                tuple(
                    _model(f"deepseek/{model_id}", "openrouter", other_seller)
                    for model_id in ids
                ),
            ),
        },
        {**MODEL_PROVIDERS, "deepseek": row},
    )

    catalog = await service.own_key_catalog(
        "deepseek", credential=None, freshness=FreshnessRequirement.ADMISSION_FRESH
    )

    assert catalog.freshness is CatalogFreshness.FRESH and catalog.reason is None
    assert all(model.available for model in catalog.models)
    checked_at = datetime(checked.year, checked.month, checked.day, tzinfo=UTC)
    got = {
        model.provider_model_id: (
            price.input_usd_per_token,
            price.output_usd_per_token,
            price.observed_at,
        )
        for model in catalog.models
        if (price := current_price(model.price)) is not None
    }
    assert got == {
        **{
            p.slug: (
                p.input_usd_per_million / 1_000_000,
                p.output_usd_per_million / 1_000_000,
                checked_at,
            )
            for p in row.static_prices
        },
        "deepseek-unrowed": (
            other_seller.input_usd_per_token,
            other_seller.output_usd_per_token,
            now,
        ),
    }


def test_the_kept_rate_is_dropped_when_the_list_is_saved() -> None:
    """Only the key owner's own pricing keeps an old row rate: a saved key list drops
    that, so no later reader inherits it, a platform launch included."""
    row = MODEL_PROVIDERS["deepseek"]
    checked = (datetime.now(UTC) - timedelta(days=31)).date()
    row = replace(
        row,
        static_prices=tuple(
            replace(price, verified_on=checked) for price in row.static_prices
        ),
    )
    service = ModelCatalogService({}, {**MODEL_PROVIDERS, "deepseek": row})

    kept = service.own_key_priced(
        "deepseek", _model("deepseek-flash", "deepseek"), None
    )
    saved = model_from_json(model_to_json(kept))

    assert current_price(kept.price) is not None
    assert saved.price is not None and saved.price.observed_at.date() == checked
    assert current_price(saved.price) is None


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

        prepare_run = AsyncMock(side_effect=AssertionError("unexpected run"))
        finish_run = AsyncMock(side_effect=AssertionError("unexpected run"))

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


_SYSTEM_ONLY = [{"location": "message", "role": "system"}]
_OR_CATALOG = "openrouter-models-cache-markers-2026-11-07.json"
_OR_INVENTED = "openrouter-models-cache-markers-invented-2026-11-07.json"
_CI_CATALOG = "cheaperinference-models-cache-markers-2026-11-07.json"


def _default_points() -> list[dict[str, object]]:
    """The system message and the last message."""
    return [dict(point) for point in CACHE_CONTROL_INJECTION_POINTS]


def _catalog_rows(name: str) -> list[dict[str, object]]:
    """Rows from a recorded catalog body."""
    data = json.loads((_FIXTURES / name).read_text())["data"]
    assert isinstance(data, list)
    return data


def _write_price(row: dict[str, object]) -> Decimal | None:
    """OpenRouter's cache-write price, absent when its parser would drop it."""
    pricing = row.get("pricing")
    raw = pricing.get("input_cache_write") if isinstance(pricing, dict) else None
    if not isinstance(raw, str) or not raw:
        return None
    return Decimal(raw)


def _openrouter_row(model_id: str) -> dict[str, object]:
    """One model from the trimmed 2026-11-07 OpenRouter catalog."""
    for row in _catalog_rows(_OR_CATALOG):
        if row["id"] == model_id:
            return row
    raise AssertionError(model_id)


def _marked(model_id: str, row: dict[str, object]) -> list[dict[str, object]] | None:
    """The OpenRouter rule for one recorded row, using its write price."""
    return PROVIDER_UPSTREAMS[CredentialProvider.OPENROUTER].cache_control_points(
        model_id, cache_write_price=_write_price(row)
    )


def test_openrouter_marks_a_model_that_lists_a_cache_write_price() -> None:
    """A listed write price marks a family the name globs do not name."""
    row = _openrouter_row("qwen/qwen3.7-flash")
    assert _write_price(row) is not None
    assert _marked("qwen/qwen3.7-flash", row) == _default_points()


def test_openrouter_marks_a_zero_cache_write_price() -> None:
    """A present zero write price is still a price, so the model is marked."""
    points = PROVIDER_UPSTREAMS[CredentialProvider.OPENROUTER].cache_control_points(
        "other/zero-price", cache_write_price=Decimal("0")
    )

    assert points == _default_points()


def test_openrouter_does_not_mark_a_model_without_a_write_price() -> None:
    """No write price and no name glob means no markers."""
    for model_id in (
        "deepseek/deepseek-v4-flash",
        "moonshotai/kimi-k2-thinking",
        "qwen/qwen3.6-35b-a3b",
        "openai/gpt-5.4-mini",
    ):
        row = _openrouter_row(model_id)
        assert _write_price(row) is None
        assert _marked(model_id, row) is None


def test_openrouter_marks_google_models_on_the_system_message_only() -> None:
    """google/gemini-3.7-flash gets the system point and not the last message."""
    row = _openrouter_row("google/gemini-3.7-flash")
    assert _write_price(row) is not None
    assert _marked("google/gemini-3.7-flash", row) == _SYSTEM_ONLY


def test_a_points_row_overrides_the_default_points_but_not_the_decision_to_mark() -> (
    None
):
    """An unpriced Google model stays unmarked; the points row does not decide."""
    row = _openrouter_row("google/gemma-3-27b-it")
    assert _write_price(row) is None
    assert _marked("google/gemma-3-27b-it", row) is None
    priced = _openrouter_row("google/gemini-3.7-flash")
    assert _marked("google/gemini-3.7-flash", priced) == _SYSTEM_ONLY


def test_every_other_marked_model_keeps_the_system_and_last_message_points() -> None:
    """Qwen, Claude and GPT keep both injection points."""
    for model_id in (
        "qwen/qwen3.7-flash",
        "anthropic/claude-haiku-5.5",
        "openai/gpt-6-luna",
    ):
        row = _openrouter_row(model_id)
        assert _marked(model_id, row) == _default_points()


def test_openrouter_still_marks_anthropic_without_a_price() -> None:
    """The anthropic/* glob still marks Claude when no write price is passed."""
    upstream = PROVIDER_UPSTREAMS[CredentialProvider.OPENROUTER]
    assert (
        upstream.cache_control_points(
            "anthropic/claude-haiku-5.5", cache_write_price=None
        )
        == _default_points()
    )


def test_a_new_family_with_a_write_price_is_marked_with_no_code_change() -> None:
    """An invented family is marked from its write price, not a new glob."""
    (row,) = _catalog_rows(_OR_INVENTED)
    model_id = str(row["id"])
    upstream = PROVIDER_UPSTREAMS[CredentialProvider.OPENROUTER]
    assert model_id == "invented/cache-writer-1"
    assert not any(fnmatchcase(model_id, glob) for glob in upstream.cache_marker_models)
    assert _write_price(row) is not None
    assert (
        upstream.cache_control_points(model_id, cache_write_price=_write_price(row))
        == _default_points()
    )


def test_cheaperinference_marks_by_catalog_vendor_case_insensitively() -> None:
    """Vendor Anthropic matches any case, including an id the claude-* glob misses."""
    upstream = PROVIDER_UPSTREAMS[CredentialProvider.CHEAPERINFERENCE]
    for vendor in ("Anthropic", "anthropic", "ANTHROPIC"):
        assert (
            upstream.cache_control_points("haiku-5.5", vendor=vendor)
            == _default_points()
        )


def test_cheaperinference_marks_only_the_measured_alibaba_ids() -> None:
    """Exact globs mark the two measured ids and no other Alibaba model."""
    upstream = PROVIDER_UPSTREAMS[CredentialProvider.CHEAPERINFERENCE]
    measured = ("qwen3.5-flash", "qwen3.7-flash")
    others = ("qwen3-coder-30b-a3b",)
    for model_id in measured:
        assert upstream.cache_control_points(model_id) == _default_points()
        assert [
            glob for glob in upstream.cache_marker_models if fnmatchcase(model_id, glob)
        ] == [model_id]
    for model_id in others:
        assert upstream.cache_control_points(model_id, vendor="Alibaba") is None
        assert not any(
            fnmatchcase(model_id, glob) for glob in upstream.cache_marker_models
        )


def test_cheaperinference_ignores_its_defaulted_write_price() -> None:
    """A write price equal to input does not mark a non-Anthropic model."""
    upstream = PROVIDER_UPSTREAMS[CredentialProvider.CHEAPERINFERENCE]
    assert upstream.marks_on_write_price is False
    assert (
        upstream.cache_control_points(
            "gpt-4.1-nano",
            cache_write_price=Decimal("0.000000085"),
            vendor="OpenAI",
        )
        is None
    )


def test_openai_and_deepseek_upstreams_are_never_marked() -> None:
    """Native OpenAI and DeepSeek stay unmarked even with a price or a vendor."""
    for provider, model_id in (
        (CredentialProvider.OPENAI, "gpt-5.4-mini"),
        (CredentialProvider.DEEPSEEK, "deepseek-flash"),
    ):
        upstream = PROVIDER_UPSTREAMS[provider]
        assert (
            upstream.cache_control_points(
                model_id,
                cache_write_price=Decimal("0.0000001"),
                vendor="Anthropic",
            )
            is None
        )


def _login_route(
    provider: CredentialProvider,
    model: str,
    *,
    cache_write_price: Decimal | None = None,
):
    """An own-key route exposing the fields the marker check reads."""
    from types import SimpleNamespace

    return SimpleNamespace(
        provider=provider,
        model=model,
        cache_creation_input_token_cost=cache_write_price,
    )


def test_every_registration_site_agrees_for_each_model_in_the_fixtures() -> None:
    """Each registration site returns the rule's verdict for the facts it has."""
    import yaml

    from ge_api.services.gateway_login_models import _cache_markers
    from ge_core.adapters.cheaperinference_catalog import (
        normalize_cheaperinference_catalog,
    )
    from ge_core.adapters.cheaperinference_sync import _registration
    from ge_core.adapters.direct_openrouter_gateway import openrouter_catalog_models
    from ge_core.adapters.openrouter_sync import (
        _registration as openrouter_registration,
    )
    from ge_core.adapters.provider_sync import _static_registration

    openrouter_models = {
        model.provider_model_id: model
        for model in openrouter_catalog_models(
            (_FIXTURES / _OR_CATALOG).read_bytes(),
            observed_at=datetime.now(UTC),
        )
    }

    config = yaml.safe_load(
        (Path(__file__).parents[3] / "infra/litellm/config.yaml").read_text()
    )
    static = next(
        item
        for item in config["model_list"]
        if item["model_name"] == "openrouter/anthropic/*"
    )
    static_points = static["litellm_params"]["cache_control_injection_points"]
    openrouter = PROVIDER_UPSTREAMS[CredentialProvider.OPENROUTER]
    for row in _catalog_rows(_OR_CATALOG):
        model_id = str(row["id"])
        write = _write_price(row)
        rule = openrouter.cache_control_points(model_id, cache_write_price=write)
        glob_only = openrouter.cache_control_points(model_id)
        if fnmatchcase(model_id, "anthropic/*"):
            assert static_points == rule == glob_only == _default_points()
        else:
            assert glob_only is None
        route_model = f"openrouter/{model_id}"
        assert _cache_markers(
            _login_route(
                CredentialProvider.OPENROUTER,
                route_model,
                cache_write_price=write,
            )
        ) is (rule is not None)
        assert _cache_markers(
            _login_route(CredentialProvider.OPENROUTER, route_model)
        ) is (glob_only is not None)
        registration = openrouter_registration(openrouter_models[model_id])
        params = registration["litellm_params"]
        assert isinstance(params, dict)
        if rule is None:
            assert "cache_control_injection_points" not in params
        else:
            assert params["cache_control_injection_points"] == rule

    document = json.loads((_FIXTURES / _CI_CATALOG).read_text())
    catalog = normalize_cheaperinference_catalog(document, secret="not-in-fixture")
    cheaper = PROVIDER_UPSTREAMS[CredentialProvider.CHEAPERINFERENCE]
    for model in catalog.models:
        assert model.provider == "cheaperinference"
        registration = _registration(model, catalog)
        rule = cheaper.cache_control_points(
            model.provider_model_id, vendor=model.vendor
        )
        params = registration["litellm_params"]
        assert isinstance(params, dict)
        if rule is None:
            assert "cache_control_injection_points" not in params
        else:
            assert params["cache_control_injection_points"] == rule
        own_key = fnmatchcase(
            model.provider_model_id, "claude-*"
        ) or model.provider_model_id in {"qwen3.5-flash", "qwen3.7-flash"}
        route = _login_route(
            CredentialProvider.CHEAPERINFERENCE,
            f"cheaperinference/{model.provider_model_id}",
        )
        if own_key:
            assert cheaper.cache_control_points(model.provider_model_id) == rule
            assert _cache_markers(route)
        elif (model.vendor or "").lower() == "alibaba":
            assert cheaper.cache_control_points(model.provider_model_id) is None
            assert not _cache_markers(route)
    seen = {model.provider_model_id for model in catalog.models}
    assert {"qwen3.5-flash", "qwen3.7-flash"} <= seen
    assert any(
        model.provider_model_id not in {"qwen3.5-flash", "qwen3.7-flash"}
        and (model.vendor or "").lower() == "alibaba"
        for model in catalog.models
    )

    gateway = PLATFORM_GATEWAY_PROVIDERS["deepseek"]
    provider = MODEL_PROVIDERS["deepseek"]
    for model_id in provider.static_prices_by_slug:
        static = _static_registration(model_id, provider, gateway)
        assert static is not None
        params = static["litellm_params"]
        assert isinstance(params, dict)
        assert "cache_control_injection_points" not in params
        assert gateway.cache_control_points(model_id) is None


@pytest.mark.parametrize(
    "reason", [None, CatalogUnavailableReason.CACHE_EXPIRED], ids=["old", "expired"]
)
async def test_an_old_saved_list_keeps_the_rows_price(reason) -> None:
    """A list over a day old takes the row's price again, not OpenRouter's, and a
    model marked expired for that old price is available again."""
    now = datetime.now(UTC)
    row = MODEL_PROVIDERS["deepseek"]
    row = replace(
        row,
        static_prices=tuple(
            replace(price, verified_on=now.date()) for price in row.static_prices
        ),
    )
    old = now - timedelta(days=3)
    listed = ModelCatalog(
        provider=CredentialProvider.DEEPSEEK,
        credential_id=None,
        endpoint="stored",
        freshness=CatalogFreshness.STALE if reason else CatalogFreshness.FRESH,
        reason=reason,
        models=tuple(
            replace(
                _model(price.slug, "deepseek"),
                price=ModelPrice(*row.price_for_model(price.slug), old),
                availability_reason=reason,
            )
            for price in row.static_prices
        ),
        observed_at=old,
        fresh_until=None,
        stale_until=None,
    )
    service = ModelCatalogService(
        {"openrouter": _Listing(CredentialProvider.OPENROUTER, ())},
        {**MODEL_PROVIDERS, "deepseek": row},
    )
    # OpenRouter lists one DeepSeek name at another seller's rate.
    other_seller = ModelPrice(Decimal("0.000000756"), Decimal("0.000001586"), now)
    read_public = AsyncMock(
        return_value=ModelCatalog(
            provider=CredentialProvider.OPENROUTER,
            credential_id=None,
            endpoint="stored",
            freshness=CatalogFreshness.FRESH,
            models=(_model("deepseek/deepseek-v4-pro", "openrouter", other_seller),),
            observed_at=now,
            fresh_until=None,
            stale_until=None,
        )
    )

    catalog = await service.own_key_catalog(
        "deepseek",
        credential=None,
        freshness=FreshnessRequirement.DISPLAY_ALLOW_STALE,
        listed=listed,
        read_public=read_public,
    )

    assert {
        model.provider_model_id: (
            model.price.input_usd_per_token * 1_000_000,
            model.price.output_usd_per_token * 1_000_000,
            model.price.observed_at >= now,
        )
        for model in catalog.models
        if model.price is not None
    } == {
        price.slug: (price.input_usd_per_million, price.output_usd_per_million, True)
        for price in row.static_prices
    }
    assert (catalog.freshness, catalog.reason) == (CatalogFreshness.FRESH, None)
    assert all(model.available for model in catalog.models)
    read_public.assert_not_awaited()

"""One seat can run models from several providers during one trial."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from ge_api.services.platform_catalogs import _dump
from ge_core.live.cost import litellm
from ge_core.ports.model_gateway import CatalogModel, ModelPrice

_NOW = datetime(2026, 12, 29, tzinfo=UTC)


def _catalog_session(age: timedelta = timedelta(), model: str = "gemini-helium") -> Any:
    """The stored public OpenRouter snapshot, read *age* after its observation."""
    helium = CatalogModel(
        f"google/{model}",
        f"openrouter/google/{model}",
        "Helium",
        price=ModelPrice(
            Decimal("0.0000015"),
            Decimal("0.0000075"),
            _NOW,
            input_cache_read_usd_per_token=Decimal("0.000000075"),
        ),
    )
    row = ("https://openrouter.ai/api/v1/models", _dump([helium], _NOW), _NOW)
    stored = SimpleNamespace(endpoint=row[0], models=row[1], observed_at=row[2])
    timed = Mock(one_or_none=Mock(return_value=(*row, _NOW + age)))
    return SimpleNamespace(
        execute=AsyncMock(return_value=timed), get=AsyncMock(return_value=stored)
    )


def _listed(name: str) -> dict[str, ModelPrice]:
    """A stored OpenRouter row for *name* that states only flat token prices."""
    return {name: ModelPrice(Decimal("0.000001"), Decimal("0.000001"), _NOW)}


async def test_an_old_price_list_still_prices_a_finished_seat() -> None:
    """Only a launch needs a fresh list: a stored row with no price is not redone."""
    from ge_api.services.seat_cost import SeatCall, seat_cost, seat_prices

    prices = await seat_prices(_catalog_session(timedelta(days=2), "gemini-unlisted"))
    call = SeatCall("google", "gemini-unlisted", 1000, 100)
    assert seat_cost([call], prices=prices).estimated_usd == pytest.approx(0.00225)
    assert seat_cost([call], prices=prices).cost_source == "openrouter"


async def test_mixed_seat_pricing_rejects_a_wrong_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Helium uses published rates, while a long Haiku call pays its hour tier."""
    from ge_api.services.seat_cost import SeatCall, seat_cost, seat_prices

    prices = await seat_prices(_catalog_session())
    calls = [
        SeatCall("google", "gemini-helium-medium", 1000, 100, cache_read=1000),
        SeatCall("google", "gemini-3.1-flash-lite", 1000, 100),
        SeatCall("anthropic", "claude-haiku-5-5", 0, 0, cache_write_1h=150000),
        SeatCall("anthropic", "claude-sonnet-5-5", 1000, 100),
        SeatCall("xai", "grok-4.7-high", 1000, 100, cache_read=1000),
    ]
    result = seat_cost(calls, prices=prices)
    assert result.measured_usd is None
    assert result.estimated_usd == pytest.approx(
        0.002325 + 0.0004 + 0.15 + 0.003 + 0.0031
    )
    assert (result.priced_calls, result.total_calls) == (5, 5)
    assert result.cost_source == "catalog"
    mismatched = SeatCall("xai", "azure_ai/grok-4.7", 1000, 100)
    partial = seat_cost([*calls, mismatched], prices=prices)
    assert partial.measured_usd is partial.estimated_usd is None
    assert (partial.priced_calls, partial.total_calls) == (5, 6)
    assert partial.known_subtotal_usd == result.estimated_usd
    monkeypatch.delitem(litellm.model_cost, "xai/grok-4.7")
    assert "azure_ai/grok-4.7" in litellm.model_cost
    assert seat_cost([calls[-1]], prices=prices).priced_calls == 0


async def test_frozen_rate_applies_only_to_its_model_and_request_fee() -> None:
    """A matching frozen route overrides the advertised price for that call alone."""
    from ge_api.db.tables import PluginRunGatewayRoute
    from ge_api.services.seat_cost import SeatCall, seat_cost, seat_prices
    from ge_core.models.credential import CredentialProvider
    from ge_core.run_plugins import role_route_id, seat_role

    job, role = uuid4(), seat_role("lead")
    route = PluginRunGatewayRoute(
        run_id=job,
        role=role,
        route_id=role_route_id(job, role),
        provider=CredentialProvider.OPENROUTER,
        model="openrouter/google/gemini-helium",
        upstream_model="google/gemini-helium",
        deployment_alias="entry",
        cli_model="google/gemini-helium",
        input_cost_per_token=1e-6,
        output_cost_per_token=2e-6,
        cache_read_input_token_cost=0.1e-6,
        request_cost=0.01,
        request_cost_known=True,
    )
    prices = await seat_prices(_catalog_session())
    helium = SeatCall("google", "gemini-helium", 1000, 100, cache_read=1000)
    result = seat_cost(
        [helium, SeatCall("xai", "grok-4.7", 1000, 100)], route=route, prices=prices
    )
    assert result.estimated_usd == pytest.approx(0.0113 + 0.0026)
    assert "frozen" in result.cost_source
    assert result.measured_usd is None


@pytest.mark.parametrize("bucket", ["cache_read", "cache_write"])
def test_a_catalog_price_needs_each_count_that_has_its_own_rate(bucket: str) -> None:
    """A count of 0 was recorded and None was not; a model without a rate of its own for
    those tokens is priced either way. No other list guesses what the turn left out."""
    from ge_api.services.seat_cost import SeatCall, seat_cost

    listed = _listed("anthropic/claude-sonnet-5-5")

    def priced(count: int | None) -> int:
        """How many of one call are priced with *count* in the bucket."""
        call = SeatCall("anthropic", "claude-sonnet-5-5", 1000, 100)
        call = (
            replace(call, cache_read=count)
            if bucket == "cache_read"
            else replace(call, cache_write=count)
        )
        return seat_cost([call], prices=listed).priced_calls

    assert (priced(0), priced(None)) == (1, 0)
    entry = litellm.model_cost["claude-sonnet-5-5"]
    flat = {key: value for key, value in entry.items() if not key.startswith("cache_")}
    with pytest.MonkeyPatch.context() as patch:
        patch.setitem(litellm.model_cost, "claude-sonnet-5-5", flat)
        assert priced(None) == 1


@pytest.mark.parametrize(
    ("prompt", "requests", "rate"),
    [(272_000, 2, 1), (300_000, 1, 2), (300_000, 2, None)],
    ids=["below for each", "one long request", "unknown for each"],
)
def test_a_long_context_rate_needs_the_size_of_each_request(
    monkeypatch: pytest.MonkeyPatch, prompt: int, requests: int, rate: int | None
) -> None:
    """Junie and Pi record several requests as one turn, whose sum can pass a size that
    none did. A flat list cannot tell either, but prices models the tiered one lacks."""
    from ge_api.services.seat_cost import SeatCall, seat_cost

    entry = {
        "input_cost_per_token": 1e-6,
        "input_cost_per_token_above_272k_tokens": 2e-6,
        "output_cost_per_token": 1e-6,
        "output_cost_per_token_above_272k_tokens": 2e-6,
        "litellm_provider": "openai",
        "mode": "chat",
    }
    monkeypatch.setitem(litellm.model_cost, "gpt-5.5", entry)
    call = SeatCall("openai", "gpt-5.5", prompt, 1000, requests=requests)
    wanted = None if rate is None else pytest.approx((prompt + 1000) * rate / 1e6)
    listed = _listed("openai/gpt-5.5")
    assert seat_cost([call], prices=listed).estimated_usd == wanted
    guessed = replace(call, estimated_usd=0.5)
    if rate is None:
        assert seat_cost([guessed], prices=listed).cost_source == "harness"
    monkeypatch.delitem(litellm.model_cost, "gpt-5.5")
    monkeypatch.delitem(litellm.model_cost, "openai/gpt-5.5", raising=False)
    flat = seat_cost([call], prices=listed)
    assert (flat.priced_calls, flat.cost_source) == (requests, "openrouter")


@pytest.mark.parametrize(
    ("rate", "priced"),
    [
        ("input_cost_per_token", 0),
        ("output_cost_per_token", 0),
        ("cache_read_input_token_cost", 0),
        ("cache_creation_input_token_cost", 0),
        ("input_cost_per_audio_token", 2),
    ],
)
def test_a_tier_of_any_text_rate_needs_the_size_of_each_request(
    monkeypatch: pytest.MonkeyPatch, rate: str, priced: int
) -> None:
    """LiteLLM applies each text rate's own tier; Gemini Flash has one for audio only,
    which no turn of a seat pays."""
    from ge_api.services.seat_cost import SeatCall, seat_cost

    entry = {
        "input_cost_per_token": 1e-6,
        "output_cost_per_token": 1e-6,
        "cache_read_input_token_cost": 1e-7,
        "cache_creation_input_token_cost": 1e-6,
        f"{rate}_above_272k_tokens": 9e-6,
        "litellm_provider": "openai",
        "mode": "chat",
    }
    monkeypatch.setitem(litellm.model_cost, "gpt-5.5", entry)
    call = SeatCall("openai", "gpt-5.5", 300_000, 1000, requests=2)
    assert seat_cost([call]).priced_calls == priced


def test_an_off_peak_model_needs_the_time_of_a_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no time and no regular price to use, a flat list does not decide it."""
    from ge_api.services.seat_cost import SeatCall, seat_cost

    timed = litellm.model_cost["deepseek/deepseek-v4-pro"]
    monkeypatch.setitem(litellm.model_cost, "deepseek/deepseek-new", timed)
    call = SeatCall("deepseek", "deepseek-new", 1000, 100)
    listed = _listed("deepseek/deepseek-new")
    assert seat_cost([call], prices=listed).cost_source == "unpriced"
    assert seat_cost([replace(call, timestamp=_NOW)], prices=listed).priced_calls == 1


def test_recorded_calls_supersede_estimates_only_for_the_same_request() -> None:
    """Missing IDs within one inventory do not collapse equal calls."""
    from ge_api.services.seat_cost import SeatCall, seat_cost

    estimate = SeatCall("deepseek", "deepseek-flash", 100, 20, request_id="abc")
    recorded = SeatCall(
        "deepseek", "deepseek-flash", 100, 20, request_id="abc", usd=0.1
    )
    other = SeatCall("deepseek", "deepseek-flash", 100, 20, usd=0.2)
    for pair in ([estimate, recorded], [recorded, estimate]):
        result = seat_cost([*pair, other, other])
        assert result.measured_usd == pytest.approx(0.5)
        assert result.estimated_usd is None
        assert (result.priced_calls, result.total_calls) == (3, 3)
    harness = SeatCall("self_hosted", "local", None, None, estimated_usd=0.02)
    mixed = seat_cost([recorded, harness])
    assert mixed.measured_usd is None
    assert mixed.estimated_usd == pytest.approx(0.12)
    assert mixed.cost_source == "harness+measured"
    unknown = seat_cost(
        [SeatCall("deepseek", "deepseek-flash", 100, 20, tier="unknown")]
    )
    assert unknown.priced_calls == 0
    assert unknown.measured_usd is unknown.estimated_usd is None
    empty = seat_cost([])
    assert (empty.total_calls, empty.known_subtotal_usd) == (0, None)


def test_request_time_and_missing_hub_row_affect_only_their_own_estimates() -> None:
    """The recorded UTC instant selects DeepSeek's tier even on a later replay, for a
    trace's own turn too."""
    from ge_api.services.actor_metrics import _trace_calls
    from ge_api.services.seat_cost import SeatCall, seat_cost

    peak, off_peak = [
        SeatCall(
            "deepseek",
            "deepseek-flash",
            788,
            228,
            cache_read=14208,
            timestamp=_NOW.replace(hour=hour),
        )
        for hour in (2, 4)
    ]
    assert seat_cost([peak]).estimated_usd == pytest.approx(0.000595248)
    assert seat_cost([off_peak]).estimated_usd == pytest.approx(0.000297624)
    metrics = {"prompt_tokens": 14996, "completion_tokens": 228, "cached_tokens": 14208}
    turn = {
        "source": "agent",
        "model_name": "deepseek/deepseek-flash",
        "metrics": metrics,
        "timestamp": "2026-12-29T04:00:00Z",
    }
    traced = _trace_calls({"steps": [turn]}, {}, None)
    assert seat_cost(traced).estimated_usd == pytest.approx(0.000297624)
    missing = seat_cost([peak, off_peak], total_requests=3)
    assert missing.measured_usd is missing.estimated_usd is None
    assert missing.known_subtotal_usd == pytest.approx(0.000892872)
    assert (missing.priced_calls, missing.total_calls) == (2, 3)


@pytest.mark.parametrize(
    ("prompt", "requests", "expected"),
    [(272_000, 2, 2.216), (272_001, 1, 4.412016), (272_001, 2, None)],
)
def test_fallback_context_tiers_require_request_sizes(
    prompt: int, requests: int, expected: float | None
) -> None:
    """An aggregated prompt above the fallback tier cannot identify each call's tier."""
    from ge_api.services.seat_cost import SeatCall, seat_cost

    call = SeatCall("openai", "gpt-6.3-astra", prompt, 1000, requests=requests)
    result = seat_cost([call], prices=_listed("openai/gpt-6.3-astra"))
    if expected is None:
        assert result.estimated_usd is None
        assert result.priced_calls == 0
    else:
        assert result.estimated_usd == pytest.approx(expected)
        assert result.priced_calls == requests


@pytest.mark.parametrize("bucket", ["cache_read", "cache_write"])
@pytest.mark.parametrize(
    "provider,model", [("openai", "gpt-6.3-astra"), ("google", "gemini-helium")]
)
def test_fallback_needs_missing_cache_counts(
    provider: str, model: str, bucket: str
) -> None:
    """An unrecorded cache count cannot be supplied by a flat advertised price."""
    from ge_api.services.seat_cost import SeatCall, seat_cost

    call = SeatCall(provider, model, 1000, 100)
    assert seat_cost([call]).priced_calls == 1
    unknown = (
        replace(call, cache_read=None)
        if bucket == "cache_read"
        else replace(call, cache_write=None)
    )
    assert seat_cost([unknown], prices=_listed(f"{provider}/{model}")).priced_calls == 0


def test_fallback_with_unpriced_write_does_not_use_flat_catalog() -> None:
    """A known write without a published rate cannot fall through to a flat listing."""
    from ge_api.services.seat_cost import SeatCall, seat_cost

    call = SeatCall("google", "gemini-helium", 1000, 100, cache_write=10)
    assert seat_cost([call], prices=_listed("google/gemini-helium")).priced_calls == 0


def test_fallback_cache_counts_use_the_selected_context_tier(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A missing read count matters when only the long-context rate discounts it."""
    from ge_api.services.seat_cost import SeatCall, seat_cost
    from ge_core.live import cost

    monkeypatch.setitem(
        cost._CURRENT_MODEL_PRICES,
        "openai/gpt-6.3-astra",
        (8e-6, 4e-5, 1e-5, None, 8e-6),
    )
    short = SeatCall("openai", "gpt-6.3-astra", 1000, 100, cache_read=None)
    long = replace(short, fresh_input=272_001)
    assert seat_cost([short]).priced_calls == 1
    assert seat_cost([long], prices=_listed("openai/gpt-6.3-astra")).priced_calls == 0


def test_existing_anthropic_fallback_keeps_cache_pricing() -> None:
    """An existing fallback prices recorded cache reads and writes separately."""
    from ge_api.services.seat_cost import SeatCall, seat_cost

    call = SeatCall("anthropic", "claude-sonnet-5-6", 1000, 100, 10, 10)
    assert seat_cost([call]).estimated_usd == pytest.approx(0.003026)
    assert seat_cost([replace(call, cache_read=None)]).priced_calls == 0

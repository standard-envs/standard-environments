"""Recorded amounts and catalog estimates for the individual calls of one seat."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import JobGatewayRoute, PluginRunGatewayRoute
from ge_api.services.platform_catalogs import StoredPlatformCatalog
from ge_api.services.retained_metrics import _token_cost
from ge_cli_core.models.model_providers import MODEL_PROVIDERS
from ge_cli_core.models.model_shapes import AGY_EFFORT_VALUES, GROK_EFFORT_VALUES
from ge_core.adapters.model_catalogs import OPENROUTER_PROVIDER_ID
from ge_core.harbor.trajectory_metrics import (
    WRITE_TOTAL_KEYS,
    metric_number,
    metric_sum,
)
from ge_core.live.cost import (
    estimate_live_cost,
    fallback_price_metadata,
    litellm_module,
)
from ge_core.models.credential import CredentialProvider
from ge_core.ports.model_gateway import ModelPrice

#: A rate for the whole of a request whose prompt passes this many thousand tokens.
_TIER = re.compile(
    r"(?:(?:in|out)put_cost_per_token|cache_(?:read|creation)_input_token_cost)"
    r"_above_(\d+)k_tokens"
)

#: The rates a seat's calls, or those of a job's one agent, were launched with.
type Route = PluginRunGatewayRoute | JobGatewayRoute


@dataclass(frozen=True, slots=True)
class SeatCall:
    """One request or a turn of several; a cache count nobody recorded is None."""

    provider: str
    model: str
    fresh_input: int | None
    output: int | None
    cache_read: int | None = 0
    cache_write: int | None = 0
    cache_write_1h: int = 0
    usd: float | None = None
    estimated_usd: float | None = None
    request_id: str | None = None
    timestamp: datetime | None = None
    tier: str = "standard"
    requests: int = 1


@dataclass(frozen=True, slots=True)
class SeatCostSummary:
    """Complete amounts, the priced portion and the sources used for it."""

    measured_usd: float | None
    estimated_usd: float | None
    known_subtotal_usd: float | None
    priced_calls: int
    total_calls: int
    cost_source: str


async def seat_prices(session: AsyncSession) -> dict[str, ModelPrice]:
    """Read the advertised OpenRouter prices once for a batch of seats, at any age."""
    stored = StoredPlatformCatalog(lambda: nullcontext(session), OPENROUTER_PROVIDER_ID)
    public = await stored.read()
    if public is None:
        return {}
    return {
        model.provider_model_id: model.price
        for model in public.models
        if model.available and model.price is not None
    }


def _identities(call: SeatCall) -> Iterable[str]:
    """Try the exact provider ID before removing a recognized CLI effort."""
    provider = call.provider
    model = call.model
    if not provider or not model:
        return
    if provider == OPENROUTER_PROVIDER_ID:
        model = model.removeprefix("openrouter/")
        if "/" in model:
            yield model
        return
    if "/" in model:
        prefix, _, model = model.partition("/")
        if prefix != provider or "/" in model:
            return
    if provider == "gemini":
        provider = "google"
    yield f"{provider}/{model}"
    base, _, effort = model.rpartition("-")
    if (
        provider == "google"
        and base.startswith("gemini-")
        and effort in AGY_EFFORT_VALUES
    ) or (
        provider == "xai" and base.startswith("grok-") and effort in GROK_EFFORT_VALUES
    ):
        yield f"{provider}/{base}"


def _flat_cost(
    call: SeatCall,
    prompt: int,
    rates: tuple[object, object, object, object],
    fee: Decimal | float | None = None,
) -> float | None:
    """Apply flat per-token and request prices where the write duration is covered."""
    if call.cache_write_1h:
        return None
    amount = _token_cost(
        {
            "total_prompt_tokens": prompt,
            "total_cached_tokens": call.cache_read,
            "total_completion_tokens": call.output,
            "extra": {WRITE_TOTAL_KEYS[0]: call.cache_write},
        },
        rates,
    )
    if amount is None:
        return None
    return float(amount + Decimal(str(fee or 0)) * call.requests)


def _bundled(call: SeatCall, key: str, prompt: int) -> tuple[float | None, bool]:
    """Price context and hour tiers at the call's time, scoped to its provider; True
    where the model is known and the call lacks a fact that its rates depend on."""
    provider, _, slug = key.partition("/")
    if provider not in CredentialProvider or provider == CredentialProvider.SELF_HOSTED:
        return None, False
    if provider == "google":
        key = f"gemini/{slug}"
    module = litellm_module()
    if module is None:
        return None, False
    fallback = fallback_price_metadata(module.model_cost, key)
    entry = module.model_cost.get(key) or module.model_cost.get(slug, {})
    if fallback is None and entry.get("off_peak_pricing") and call.timestamp is None:
        row = MODEL_PROVIDERS.get(provider)
        rates = row.price_for_model(slug) if row else None
        if not rates or not row:
            return None, True
        amount = _flat_cost(
            call, prompt, (*rates, row.cache_read_price_for_model(slug), None)
        )
        return amount, amount is None

    # As `_token_cost`: a count nobody recorded matters where it has its own rate. A
    # write rate of 0 is none: it marks a vendor that bills no writes, as DeepSeek.
    if fallback is not None:
        fallback_rates, tier = fallback
        if tier is not None and prompt > tier[0]:
            if call.requests > 1:
                return None, True
            fallback_rates = tier[1]
        for count, rate in (
            (call.cache_read, fallback_rates[4]),
            (call.cache_write, fallback_rates[2]),
        ):
            if count is None and (rate is None or rate != fallback_rates[0]):
                return None, True
    else:
        for count, rate in (
            (call.cache_read, entry.get("cache_read_input_token_cost")),
            (call.cache_write, entry.get("cache_creation_input_token_cost") or None),
        ):
            fresh = entry.get("input_cost_per_token")
            if count is None and (fresh is None or rate not in (None, fresh)):
                return None, fresh is not None

    # The sum of several prompts does not say which of them passed a tier. Review
    # finding (a tier of cache rates alone, with no cached token) shown invalid: each of
    # the 466 entries with tiers has one for input, and no lower one (2026-12-29).
    tiers = [int(found[1]) * 1000 for name in entry if (found := _TIER.fullmatch(name))]
    if fallback is None and call.requests > 1 and tiers and prompt > min(tiers):
        return None, True

    from litellm._internal_context import pinned_billing_time

    with pinned_billing_time(call.timestamp) if call.timestamp else nullcontext():
        amount = estimate_live_cost(
            key,
            {
                "input_tokens": prompt,
                "output_tokens": call.output,
                "cached_input_tokens": call.cache_read or 0,
                "cache_write_input_tokens": (call.cache_write or 0)
                + call.cache_write_1h,
                "cache_write_1h_input_tokens": call.cache_write_1h,
            },
        )
    return amount, fallback is not None and amount is None


def _price(
    call: SeatCall,
    route: Route | None,
    prices: Mapping[str, ModelPrice],
) -> tuple[float, str] | None:
    """Use a measured amount first, then a matching route or catalog estimate."""
    if (measured := metric_number(call.usd)) is not None:
        return float(measured), "measured"
    read, write = call.cache_read or 0, call.cache_write or 0
    buckets = (call.fresh_input, read, write, call.cache_write_1h)
    if (
        call.tier == "standard"
        and call.fresh_input is not None
        and all(
            metric_number(n, count=True) is not None for n in (*buckets, call.output)
        )
    ):
        prompt = call.fresh_input + read + write + call.cache_write_1h
        for key in _identities(call):
            if (
                route is not None
                and route.model.removeprefix("openrouter/") == key
                and route.provider in (key.partition("/")[0], OPENROUTER_PROVIDER_ID)
                and route.input_cost_per_token is not None
                and route.output_cost_per_token is not None
            ):
                amount = _flat_cost(
                    call,
                    prompt,
                    (
                        route.input_cost_per_token,
                        route.output_cost_per_token,
                        route.cache_read_input_token_cost,
                        route.cache_creation_input_token_cost,
                    ),
                    route.request_cost,
                )
                if amount is not None:
                    return amount, "frozen"
            if call.provider != OPENROUTER_PROVIDER_ID:
                amount, undecided = _bundled(call, key, prompt)
                if amount is not None:
                    return amount, "catalog"
                # A flat list would charge its base rate for what the call left out.
                if undecided:
                    break
            if (price := prices.get(key)) is not None:
                amount = _flat_cost(
                    call,
                    prompt,
                    (
                        price.input_usd_per_token,
                        price.output_usd_per_token,
                        price.input_cache_read_usd_per_token,
                        price.input_cache_write_usd_per_token,
                    ),
                    price.request_usd,
                )
                if amount is not None:
                    return amount, "openrouter"
    if (estimate := metric_number(call.estimated_usd)) is not None:
        return float(estimate), "harness"
    return None


def seat_cost(
    calls: Iterable[SeatCall],
    *,
    prices: Mapping[str, ModelPrice] | None = None,
    route: Route | None = None,
    total_requests: int | None = None,
) -> SeatCostSummary:
    """Reconcile one call inventory by request ID and keep missing requests unpriced."""
    priced: dict[str | int, tuple[float, str] | None] = {}
    requests: dict[str | int, int] = {}
    for index, call in enumerate(calls):
        identity = call.request_id or index
        requests[identity] = call.requests
        previous = priced.get(identity)
        if previous is not None and previous[1] == "measured":
            continue
        reading = _price(call, route, prices or {})
        if previous is None or (
            reading and (reading[1] == "measured" or previous[1] == "harness")
        ):
            priced[identity] = reading
    total = max(sum(requests.values()), total_requests or 0)
    known = [reading for reading in priced.values() if reading is not None]
    covered = sum(requests[key] for key, found in priced.items() if found is not None)
    sources = {source for _, source in known}
    subtotal = metric_sum([amount for amount, _ in known])
    whole = float(subtotal) if subtotal is not None and covered == total else None
    measured = sources == {"measured"}
    return SeatCostSummary(
        whole if measured else None,
        None if measured else whole,
        float(subtotal) if subtotal is not None else None,
        covered,
        total,
        "+".join(sorted(sources)) or "unpriced",
    )

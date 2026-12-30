"""Fail-closed live cost estimates from LiteLLM's pinned pricing data."""

from __future__ import annotations

import logging
import math
import os
import re
from typing import Any

# Live previews must not turn worker startup into a network dependency. Operators
# can explicitly opt back into LiteLLM's remote map, while the default remains
# the versioned map shipped with the pinned package.
os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "true")
# In DEV mode (its default) litellm runs load_dotenv() at import, silently
# injecting whatever .env find_dotenv reaches — from a worktree that is the
# parent checkout's .env — into the whole process. Config must stay the only
# thing that reads .env, so opt out unless the operator explicitly set a mode.
os.environ.setdefault("LITELLM_MODE", "PRODUCTION")

logger = logging.getLogger(__name__)

_TOKEN_FIELDS = (
    "input_tokens",
    "output_tokens",
    "cache_write_input_tokens",
    "cached_input_tokens",
    "cache_write_1h_input_tokens",
)

# USD per token: input, output, 5-minute write, 1-hour write, cache read.
# The bundled list wins where it has the model, except for the Google rows
# (`_pricing_name`); None write rates fail closed if > 0.
type _TokenPrices = tuple[float, float, float | None, float | None, float]
type _PriceTier = tuple[int, _TokenPrices]
_CURRENT_MODEL_PRICES: dict[str, _TokenPrices] = {
    # Anthropic and LiteLLM, 2026-12-22.
    "claude-sonnet-5-6": (2e-06, 1e-05, 2.5e-06, 4e-06, 1e-07),
    "claude-opus-5-6": (4e-06, 2e-05, 5e-06, 8e-06, 2e-07),
    "claude-fable-5-2": (8e-06, 4e-05, 1e-05, 1.6e-05, 2e-07),
    # https://github.com/BerriAI/litellm/blob/main/model_prices_and_context_window.json
    # GPT-6.3-astra entry, read 2026-12-30.
    "openai/gpt-6.3-astra": (8e-06, 4e-05, 1e-05, None, 4e-07),
    # https://github.com/BerriAI/litellm/blob/main/model_prices_and_context_window.json
    # Gemini Helium entries, read 2026-12-30.
    "gemini/gemini-helium": (1.5e-06, 7.5e-06, None, None, 7.5e-08),
    "vertex_ai/gemini-helium": (1.5e-06, 7.5e-06, None, None, 7.5e-08),
    # Google AI Studio and Vertex AI, 2026-12-22; implicit cache only until 2027-01-12.
    # LiteLLM's `gemini/` names use these too.
    "gemini/gemini-4-neon": (3e-06, 1.5e-05, None, None, 1.5e-07),
    "gemini/gemini-4-carbon": (4e-06, 2e-05, None, None, 2e-07),
    "gemini/gemini-4-hydrogen": (1.5e-06, 7.5e-06, None, None, 7.5e-08),
    "vertex_ai/gemini-4-neon": (3e-06, 1.5e-05, None, None, 1.5e-07),
    "vertex_ai/gemini-4-carbon": (4e-06, 2e-05, None, None, 2e-07),
    "vertex_ai/gemini-4-hydrogen": (1.5e-06, 7.5e-06, None, None, 7.5e-08),
}
# https://github.com/BerriAI/litellm/blob/main/model_prices_and_context_window.json
# GPT-6.3-astra entry, read 2026-12-30.
_CURRENT_MODEL_TIERS: dict[str, _PriceTier] = {
    "openai/gpt-6.3-astra": (272_000, (1.6e-05, 6e-05, 2e-05, None, 8e-07)),
}
# Efforts `agy 1.6.2` lists on model slugs (`agy models`).
_AGY_EFFORT_SUFFIX = re.compile(r"-(?:xhigh|high|medium|low)$")
_GEMINI_API_SCHEME = "gemini-api://"
# `global.` and the plain `anthropic.` form keep the direct price. Every other region
# prefix the bundled list carries is 1.1x, as its Sonnet 5.5 and Haiku 5.5 rows are.
_BEDROCK_REGIONS = ("us", "eu", "apac", "au", "jp", "ca", "in")


def _anthropic_fallback(model_name: str) -> _TokenPrices | None:
    """Look up an unqualified Anthropic fallback without crossing providers."""
    return _CURRENT_MODEL_PRICES.get(model_name) if "/" not in model_name else None


def _current_model_price(model_name: str) -> _TokenPrices | None:
    """A published price for a current model the bundled list lacks, or none."""
    direct = _CURRENT_MODEL_PRICES.get(model_name)
    if direct is not None:
        return direct
    region, dot, rest = model_name.partition(".")
    if (
        dot
        and region in (*_BEDROCK_REGIONS, "global")
        and rest.startswith("anthropic.")
    ):
        base = _anthropic_fallback(rest.removeprefix("anthropic."))
        if base is not None:
            if region in _BEDROCK_REGIONS:
                return (
                    base[0] * 1.1,
                    base[1] * 1.1,
                    None if base[2] is None else base[2] * 1.1,
                    None if base[3] is None else base[3] * 1.1,
                    base[4] * 1.1,
                )
            return base
    bare = model_name.removeprefix("anthropic.")
    if bare != model_name:
        return _anthropic_fallback(bare)
    # Review: anthropic.gpt-6.3-astra returns above; the table has no bare Astra row.
    return _CURRENT_MODEL_PRICES.get(f"openai/{model_name}")


def _pricing_name(model_cost: Any, model_name: str) -> str | None:
    """The bundled-list key for *model_name*: itself, or its id inside an ARN; None for
    a Google model priced above."""
    # LiteLLM 1.112.9 bundles Carbon at the half price Google ended on 2026-11-30, and
    # charges Gemini 4 cache writes, which have no price until 2027-01-12.
    # Review, shown invalid: gateway spend needs no such rows, since the gateway has no
    # `gemini/` or `vertex_ai/` route.
    if model_name.startswith(("gemini/", "vertex_ai/")) and (
        model_name in _CURRENT_MODEL_PRICES
    ):
        return None
    if model_cost.get(model_name):
        return model_name
    profile = model_name.split("inference-profile/", 1)
    if len(profile) == 2 and model_cost.get(profile[1]):
        return profile[1]
    return None


def litellm_module() -> Any | None:
    """Import LiteLLM on first use, so importing this module does not load it; `None`
    where the image ships none (the batch runner), which leaves estimates unpriced."""
    try:
        import litellm
    except ImportError:
        return None
    return litellm


def __getattr__(name: str) -> Any:
    """Keep `cost.litellm` readable for importers, loading it on first read."""
    if name == "litellm":
        return litellm_module()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _row_provider(model_cost: Any, pricing_name: str | None) -> str | None:
    """The provider of a bare name whose `provider/name` row is also in the list."""
    if not isinstance(pricing_name, str) or "/" in pricing_name:
        return None
    entry = model_cost.get(pricing_name)
    listed: Any = entry.get("litellm_provider") if isinstance(entry, dict) else None
    if isinstance(listed, str) and model_cost.get(f"{listed}/{pricing_name}"):
        return listed
    return None


def _resolve_price(
    model_cost: Any, model_name: str
) -> tuple[str | None, _TokenPrices | None, str]:
    """Select the bundled or published price and its fallback model name."""
    if model_name.startswith(_GEMINI_API_SCHEME):
        candidate = f"gemini/{model_name.removeprefix(_GEMINI_API_SCHEME)}"
        base = _AGY_EFFORT_SUFFIX.sub("", candidate)
        for name in (candidate, base) if base != candidate else (candidate,):
            pricing_name = _pricing_name(model_cost, name)
            if pricing_name is not None:
                return pricing_name, None, name
            published = _current_model_price(name)
            if published is not None:
                return None, published, name
        return None, None, candidate
    named = model_name.split("inference-profile/", 1)[-1]
    pricing_name = _pricing_name(model_cost, named)
    published = None if pricing_name else _current_model_price(named)
    if pricing_name is None and "/" in model_name:
        provider, bare_name = model_name.split("/", 1)
        if published is None or provider == "openai":
            bare_pricing = model_cost.get(bare_name)
            if (
                isinstance(bare_pricing, dict)
                and bare_pricing.get("litellm_provider") == provider
            ):
                pricing_name, published = bare_name, None
            elif published is None and provider in ("anthropic", "bedrock"):
                candidate = bare_name
                if not (
                    candidate.startswith("anthropic.") or ".anthropic." in candidate
                ):
                    candidate = f"anthropic.{candidate}"
                published = _current_model_price(candidate)
                named = candidate
    return pricing_name, published, named


def _current_model_tier(model_name: str) -> _PriceTier | None:
    """Return the fallback tier for a qualified or bare OpenAI name."""
    return _CURRENT_MODEL_TIERS.get(model_name) or _CURRENT_MODEL_TIERS.get(
        f"openai/{model_name}"
    )


def fallback_price_metadata(
    model_cost: Any, model_name: str
) -> tuple[_TokenPrices, _PriceTier | None] | None:
    """Return selected fallback rates and tier, or None for a bundled price."""
    _, published, name = _resolve_price(model_cost, model_name)
    return (published, _current_model_tier(name)) if published is not None else None


def estimate_live_cost(model_name: str | None, usage: dict[str, Any]) -> float | None:
    """Return a model-priced estimate, or ``None`` when it cannot be trusted."""
    if not isinstance(model_name, str) or not model_name.strip():
        return None
    if "input_tokens" not in usage or "output_tokens" not in usage:
        return None

    tokens: dict[str, int] = {}
    for field in _TOKEN_FIELDS:
        value = usage.get(field, 0)
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            return None
        tokens[field] = value
    if (
        tokens["cached_input_tokens"] + tokens["cache_write_input_tokens"]
        > tokens["input_tokens"]
    ):
        return None
    litellm = litellm_module()
    if litellm is None:
        return None

    try:
        pricing_name, published, named = _resolve_price(litellm.model_cost, model_name)
        if pricing_name is None and published is None:
            return None
        if published is not None:
            tier = _current_model_tier(named)
            if tier is not None and tokens["input_tokens"] > tier[0]:
                published = tier[1]
            hour = tokens["cache_write_1h_input_tokens"]
            five = tokens["cache_write_input_tokens"] - hour
            # The projector's prompt count already holds the cached and written tokens.
            fresh = (
                tokens["input_tokens"]
                - tokens["cached_input_tokens"]
                - tokens["cache_write_input_tokens"]
            )
            if five < 0 or fresh < 0:
                return None
            if (five and published[2] is None) or (hour and published[3] is None):
                return None
            estimate = (
                published[0] * fresh
                + published[1] * tokens["output_tokens"]
                + (published[2] or 0.0) * five
                + (published[3] or 0.0) * hour
                + published[4] * tokens["cached_input_tokens"]
            )
            return estimate if estimate >= 0 and math.isfinite(estimate) else None
        hour = tokens["cache_write_1h_input_tokens"]
        if hour > tokens["cache_write_input_tokens"]:
            return None
        # Pricing a github_copilot or chatgpt name makes LiteLLM start a sign-in.
        from litellm.litellm_core_utils.get_llm_provider_logic import (
            declared_authenticating_provider,
        )

        if declared_authenticating_provider(pricing_name):
            return None
        row_provider = _row_provider(litellm.model_cost, pricing_name)
        if hour:
            # Hand LiteLLM the whole prompt, so a prompt over 100,000 tokens keeps its
            # higher rate; pricing the hour by hand makes the prompt look short.
            entry = litellm.model_cost.get(pricing_name)
            hour_rate = (
                entry.get("cache_creation_input_token_cost_above_1hr")
                if isinstance(entry, dict)
                else None
            )
            if not isinstance(hour_rate, (int, float)) or isinstance(hour_rate, bool):
                return None
            from litellm.types.utils import (
                CacheCreationTokenDetails,
                PromptTokensDetailsWrapper,
                Usage,
            )

            usage_object = Usage(
                prompt_tokens=tokens["input_tokens"],
                completion_tokens=tokens["output_tokens"],
                total_tokens=tokens["input_tokens"] + tokens["output_tokens"],
                prompt_tokens_details=PromptTokensDetailsWrapper(
                    cached_tokens=tokens["cached_input_tokens"],
                    cache_creation_tokens=tokens["cache_write_input_tokens"],
                    cache_creation_token_details=CacheCreationTokenDetails(
                        ephemeral_5m_input_tokens=tokens["cache_write_input_tokens"]
                        - hour,
                        ephemeral_1h_input_tokens=hour,
                    ),
                ),
                cache_creation_input_tokens=tokens["cache_write_input_tokens"],
                cache_read_input_tokens=tokens["cached_input_tokens"],
            )
            input_cost, output_cost = litellm.cost_per_token(
                model=pricing_name,
                usage_object=usage_object,
                custom_llm_provider=row_provider,
            )
        else:
            input_cost, output_cost = litellm.cost_per_token(
                model=pricing_name,
                custom_llm_provider=row_provider,
                prompt_tokens=tokens["input_tokens"],
                completion_tokens=tokens["output_tokens"],
                cache_creation_input_tokens=tokens["cache_write_input_tokens"],
                cache_read_input_tokens=tokens["cached_input_tokens"],
            )
        parts = (input_cost, output_cost)
        if any(
            not isinstance(part, (int, float))
            or isinstance(part, bool)
            or part < 0
            or not math.isfinite(part)
            for part in parts
        ):
            return None
        estimate = float(input_cost + output_cost)
        return estimate if estimate >= 0 and math.isfinite(estimate) else None
    except Exception:
        logger.debug("unable to estimate live Codex cost", exc_info=True)
        return None

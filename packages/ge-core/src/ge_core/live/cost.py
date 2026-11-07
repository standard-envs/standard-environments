"""Fail-closed live cost estimates from LiteLLM's pinned pricing data."""

from __future__ import annotations

import logging
import math
import os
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
)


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
    if tokens["cached_input_tokens"] > tokens["input_tokens"]:
        return None
    litellm = litellm_module()
    if litellm is None:
        return None

    try:
        exact = litellm.model_cost.get(model_name)
        pricing_name = model_name if exact else None
        if pricing_name is None and "/" not in model_name:
            pricing_name = model_name if litellm.model_cost.get(model_name) else None
        elif pricing_name is None:
            provider, bare_name = model_name.split("/", 1)
            bare_pricing = litellm.model_cost.get(bare_name)
            if (
                isinstance(bare_pricing, dict)
                and bare_pricing.get("litellm_provider") == provider
            ):
                pricing_name = bare_name
        if pricing_name is None:
            return None
        input_cost, output_cost = litellm.cost_per_token(
            model=pricing_name,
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

"""Pure APEX-SWE model defaults and conversation context policy."""

from __future__ import annotations

from copy import deepcopy
from typing import Any

import litellm
from harbor.agents.agent_auth_resolution import provider_aliases
from harbor.llms.utils import split_provider_model_name

from ge_core.benchmark_agents.model import completion_options

_PROVIDER_ALIASES = provider_aliases()
# Harbor 0.25 calls Google's API `gemini` where 0.24 called it `google`.
_GOOGLE_PROVIDERS = frozenset({"gemini", "google"})

_MODEL_MAX_TOKENS = {
    "claude-sonnet-4-20250514": 1_000_000,
    "claude-sonnet-4-5-20250929": 1_000_000,
    "claude-opus-4-5-20251101": 200_000,
    "claude-opus-4-6": 1_000_000,
    "gemini/gemini-2.5-pro": 1_000_000,
    "gemini/gemini-3-pro-preview": 1_000_000,
    "gemini/gemini-3.1-pro-preview": 1_000_000,
    "gpt-5.1-codex": 272_000,
    "gpt-5.2": 400_000,
    "gpt-5.2-codex": 400_000,
    "gpt-5.3": 400_000,
    "gpt-5.3-codex": 400_000,
    "gpt-5.4": 272_000,
    "xai/grok-4": 256_000,
}
_MODELS_NOT_SUPPORTING_TEMPERATURE = frozenset(
    {
        "gpt-5",
        "gpt-5-codex",
        "gpt-5.1-codex",
        "gpt-5.2",
        "gpt-5.2-codex",
        "gpt-5.3",
        "gpt-5.3-codex",
        "gpt-5.4",
    }
)
_REASONING_DEFAULTS = {
    "o1": "high",
    "o3": "high",
    "gpt-5-codex": "high",
    "gpt-5.1-codex": "high",
    "gpt-5.2": "high",
    "gpt-5.2-codex": "high",
    "gpt-5.3": "high",
    "gpt-5.3-codex": "high",
    "gpt-5.4": "high",
    "xai/grok-4": "high",
    "claude-opus-4-5": "high",
    "claude-opus-4-6": "high",
    "claude-sonnet-4-5": "high",
    "claude-sonnet-4-6": "high",
    "gemini/gemini-2.5-pro": "high",
    "gemini/gemini-2.5-flash": "high",
    "gemini/gemini-3": "high",
}
_ANTHROPIC_BUDGETS = {"low": 5_000, "medium": 10_000, "high": 32_000}
_GOOGLE_BUDGETS = {"low": 2_048, "medium": 8_192, "high": 32_768}
_REASONING_EFFORTS = frozenset({"low", "medium", "high"})


def _provider_and_policy_name(model_name: str) -> tuple[str | None, str]:
    current = model_name
    provider: str | None = None
    while True:
        candidate, provider_model = split_provider_model_name(current)
        if candidate is None or not provider_model or provider_model == current:
            break
        provider = _PROVIDER_ALIASES.get(candidate, candidate)
        current = provider_model
    if provider is None:
        metadata = litellm.model_cost.get(model_name)
        candidate = (
            metadata.get("litellm_provider") if isinstance(metadata, dict) else None
        )
        provider = candidate if isinstance(candidate, str) and candidate else None
        provider = _PROVIDER_ALIASES.get(provider or "", provider)
    if provider in _GOOGLE_PROVIDERS:
        current = f"gemini/{current}"
    elif provider == "xai":
        current = f"xai/{current}"
    return provider, current


def _provider(model_name: str) -> str | None:
    return _provider_and_policy_name(model_name)[0]


def _policy_model_name(model_name: str) -> str:
    return _provider_and_policy_name(model_name)[1]


def _default_reasoning(model_name: str) -> str | None:
    candidates = (model_name, _policy_model_name(model_name))
    for candidate in candidates:
        for prefix, effort in _REASONING_DEFAULTS.items():
            if candidate.startswith(prefix):
                return effort
    return None


def request_options(model_name: str, values: dict | None) -> dict:
    """Return validated source-compatible options for a Harbor-owned request."""
    if values is not None and not isinstance(values, dict):
        raise TypeError("request options must be a dictionary or None")
    configured = dict(values or {})
    policy_model = _policy_model_name(model_name)
    explicit_reasoning = "reasoning_effort" in configured
    reasoning = configured.pop("reasoning_effort", None)
    if explicit_reasoning and reasoning not in _REASONING_EFFORTS:
        raise ValueError("reasoning_effort must be low, medium, or high")

    options = completion_options(configured)
    if policy_model in _MODELS_NOT_SUPPORTING_TEMPERATURE:
        options["temperature"] = 1.0
    else:
        options.setdefault("temperature", 0.1)
    reasoning = reasoning or _default_reasoning(model_name)

    if policy_model in (
        "claude-sonnet-4-20250514",
        "claude-sonnet-4-5-20250929",
    ):
        options["extra_headers"] = {"anthropic-beta": "context-1m-2025-08-07"}
    if policy_model in (
        "claude-sonnet-4-5-20250929",
        "claude-opus-4-5-20251101",
    ):
        options["temperature"] = 1.0

    if reasoning:
        provider = _provider(model_name)
        if provider == "anthropic":
            budget = _ANTHROPIC_BUDGETS[reasoning]
            max_tokens = options.get("max_tokens")
            if max_tokens is None:
                max_tokens = 64_000
                options["max_tokens"] = max_tokens
            if type(max_tokens) is int and budget >= max_tokens:
                raise ValueError(
                    "Anthropic thinking budget must be smaller than max_tokens"
                )
            options["thinking"] = {
                "type": "enabled",
                "budget_tokens": budget,
            }
            options["temperature"] = 1.0
        elif provider in _GOOGLE_PROVIDERS:
            options["thinking"] = {
                "type": "enabled",
                "budget_tokens": _GOOGLE_BUDGETS[reasoning],
            }
        else:
            options["reasoning_effort"] = reasoning
    return options


def context_limit(model_name: str) -> int:
    """Return the pinned source context limit or its conservative fallback."""
    exact = _MODEL_MAX_TOKENS.get(model_name)
    if exact is None:
        exact = _MODEL_MAX_TOKENS.get(_policy_model_name(model_name))
    if exact is not None:
        return exact
    lowered = model_name.lower()
    if "qwen3-coder" in lowered:
        return 262_144
    if "deepseek" in lowered:
        return 163_840
    if "kimi-k2" in lowered:
        return 128_000
    try:
        metadata = litellm.get_max_tokens(model_name)
    except Exception:
        return 4096
    return metadata if type(metadata) is int and metadata > 0 else 4096


def count_history(model_name: str, messages: list[dict]) -> int:
    """Estimate history tokens separately from provider-reported usage."""
    try:
        return litellm.utils.token_counter(model=model_name, messages=messages)
    except Exception:
        return sum(
            len(str(message.get("content", "")).encode("utf-8")) + 4
            for message in messages
        )


def _suffix_within_budget(
    model_name: str, messages: list[dict[str, Any]], target: int
) -> list[dict[str, Any]]:
    retained: list[dict[str, Any]] = []
    for size in range(2, len(messages) + 1, 2):
        candidate = messages[-size:]
        if count_history(model_name, candidate) > target:
            break
        retained = candidate
    return retained


def prepare_history(
    model_name: str,
    messages: list[dict],
    limit: int,
    *,
    fixed: list[dict] | None = None,
) -> list[dict]:
    """Copy history while budgeting the complete request."""
    history = deepcopy(messages)
    fixed_messages = deepcopy(fixed or [])
    hard_target = int(limit * 0.9)
    fixed_tokens = count_history(model_name, fixed_messages)
    if fixed_tokens > hard_target:
        raise RuntimeError("APEX-SWE fixed request content exceeds context limit")
    if count_history(model_name, fixed_messages + history) > hard_target:
        history_target = max(0, int(limit * 0.6) - fixed_tokens)
        history = _suffix_within_budget(model_name, history, history_target)
    elif len(history) > 200:
        history = history[-150:]
        if history and history[0].get("role") != "user":
            history = history[1:]
    if count_history(model_name, fixed_messages + history) > hard_target:
        raise RuntimeError("APEX-SWE context limit reached")
    return history

"""Scoped model resolution and accounting for direct Harbor agent ports."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from typing import Any

from harbor.agents.agent_auth_resolution import (
    PROVIDERS,
    ModelConnectionSpec,
    resolve_model_connection,
    uses_aws_auth,
)
from harbor.models.agent.context import AgentContext

# Review finding shown invalid: both modules stay out of the direct-port hash.
# The port takes one key name from each, shared with the recorder or the runner,
# so a metrics or catalog edit is not an agent-source change.
from ge_core.harbor.trajectory_metrics import SERVED_BY_CALLS_KEY
from ge_core.models.provider_upstreams import PROMPT_CACHE_MODELS_ENV

DIRECT_MODEL_CONNECTION = ModelConnectionSpec()
_COMPLETION_FIELDS = {"max_tokens", "temperature", "top_p", "seed", "stop"}


def _field(value: Any, name: str) -> Any:
    if isinstance(value, dict):
        return value.get(name)
    return getattr(value, name, None)


def _nonnegative_int(value: Any) -> int | None:
    if type(value) is int and value >= 0:
        return value
    return None


def _finite_nonnegative_cost(value: Any) -> float | None:
    if not isinstance(value, (int, float)) or isinstance(value, bool) or value < 0:
        return None
    try:
        cost = float(value)
    except OverflowError:
        return None
    return cost if math.isfinite(cost) else None


@dataclass
class Usage:
    """One direct port's model calls, tokens, cost and serving providers."""

    model_calls: int = 0
    reported_calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cached_tokens: int = 0
    cached_calls: int = 0
    cost_usd: float = 0.0
    cost_calls: int = 0
    served_by: dict[str, int] = field(default_factory=dict)

    def begin_call(self) -> None:
        self.model_calls += 1

    def record(self, response: Any) -> None:
        self._record_known_response(
            response,
            input_field="prompt_tokens",
            output_field="completion_tokens",
            details_field="prompt_tokens_details",
        )

    def record_responses(self, response: Any) -> None:
        self._record_known_response(
            response,
            input_field="input_tokens",
            output_field="output_tokens",
            details_field="input_tokens_details",
        )

    def _record_known_response(
        self,
        response: Any,
        *,
        input_field: str,
        output_field: str,
        details_field: str,
    ) -> None:
        """Add one reply's tokens, cost and serving provider, where it reports them."""
        response_usage = _field(response, "usage")
        prompt = _nonnegative_int(_field(response_usage, input_field))
        completion = _nonnegative_int(_field(response_usage, output_field))
        if prompt is not None and completion is not None:
            self.reported_calls += 1
            self.prompt_tokens += prompt
            self.completion_tokens += completion

        details = _field(response_usage, details_field)
        cached = _nonnegative_int(_field(details, "cached_tokens"))
        if cached is not None:
            self.cached_calls += 1
            self.cached_tokens += cached

        hidden = _field(response, "_hidden_params")
        raw_cost = hidden.get("response_cost") if isinstance(hidden, dict) else None
        cost = _finite_nonnegative_cost(raw_cost)
        if cost is not None:
            self.cost_calls += 1
            self.cost_usd += cost

        # OpenRouter names the serving provider; a reply naming none is not counted.
        provider = _field(response, "provider")
        if isinstance(provider, str) and provider:
            self.served_by[provider] = self.served_by.get(provider, 0) + 1

    @property
    def complete(self) -> bool:
        return self.model_calls > 0 and self.reported_calls == self.model_calls

    def as_dict(self) -> dict[str, Any]:
        """The run's usage; a total appears only when every call reported it."""
        result: dict[str, Any] = {
            "model_calls": self.model_calls,
            "reported_calls": self.reported_calls,
            "complete": self.complete,
        }
        if self.complete:
            result.update(
                {
                    "prompt_tokens": self.prompt_tokens,
                    "completion_tokens": self.completion_tokens,
                    "total_tokens": self.prompt_tokens + self.completion_tokens,
                }
            )
        if self.model_calls > 0 and self.cached_calls == self.model_calls:
            result["cached_tokens"] = self.cached_tokens
        cost = _finite_nonnegative_cost(self.cost_usd)
        if (
            self.model_calls > 0
            and self.cost_calls == self.model_calls
            and cost is not None
        ):
            result["cost_usd"] = cost
        if self.served_by:
            result[SERVED_BY_CALLS_KEY] = dict(sorted(self.served_by.items()))
        return result

    def populate_context(self, context: AgentContext) -> None:
        """Copy complete totals onto Harbor's context, and providers into metadata."""
        if self.complete:
            context.n_input_tokens = self.prompt_tokens
            context.n_output_tokens = self.completion_tokens
        if self.model_calls > 0 and self.cached_calls == self.model_calls:
            context.n_cache_tokens = self.cached_tokens
        cost = _finite_nonnegative_cost(self.cost_usd)
        if (
            self.model_calls > 0
            and self.cost_calls == self.model_calls
            and cost is not None
        ):
            context.cost_usd = cost
        if self.served_by:
            context.metadata = {
                **(context.metadata or {}),
                SERVED_BY_CALLS_KEY: dict(sorted(self.served_by.items())),
            }


def scoped_model_kwargs(model_name: str, extra_env: dict[str, str]) -> dict[str, Any]:
    """LiteLLM kwargs for one direct port.
    Cache points are set when the route's flag names this model."""

    def scoped_env(*names: str) -> tuple[str, str] | None:
        """The first named value in this call's env, not the process env."""
        for name in names:
            if name in extra_env:
                return name, extra_env[name]
        return None

    # Imported here: this Harbor module loads LiteLLM, which the roster must not.
    from harbor.llms.litellm_config import litellm_client_kwargs

    connection = resolve_model_connection(
        model_name, DIRECT_MODEL_CONNECTION, scoped_env, explicit_env=extra_env
    )
    if connection.provider not in PROVIDERS:
        raise ValueError(f"Unsupported model route: {connection.provider!r}")
    # A scoped SigV4 key pair signs Bedrock and SageMaker calls with no API key.
    signs = uses_aws_auth(connection.provider, connection.model_api_format)
    if not connection.api_key and not (signs and extra_env.get("AWS_ACCESS_KEY_ID")):
        raise ValueError("Direct Harbor port requires a scoped model credential")
    kwargs, endpoint = litellm_client_kwargs(connection, explicit_env=extra_env)
    if endpoint is not None:
        kwargs["api_base"] = endpoint
    # System-only points stay system-only. This does not invent a system
    # message, because a last-message marker doubles Gemini prompt tokens.
    raw = extra_env.get(PROMPT_CACHE_MODELS_ENV, "{}")
    try:
        flagged = json.loads(raw or "{}")
    except ValueError as error:
        raise ValueError(f"{PROMPT_CACHE_MODELS_ENV} must be a JSON object") from error
    if not isinstance(flagged, dict):
        raise ValueError(f"{PROMPT_CACHE_MODELS_ENV} must be a JSON object")
    if model_name in flagged:
        kwargs["cache_control_injection_points"] = flagged[model_name]
    return kwargs


def with_run_sampling(
    values: dict[str, Any] | None,
    *,
    temperature: float | None,
    top_p: float | None,
) -> dict[str, Any] | None:
    """*values* with the run's set sampling laid over it, so the run's value
    replaces a configured or built-in one; unchanged when the run sets none."""
    run = {
        name: value
        for name, value in (("temperature", temperature), ("top_p", top_p))
        if value is not None
    }
    if not run:
        return values
    if values is not None and not isinstance(values, dict):
        raise TypeError("orchestrator_extra_args must be a dictionary or None")
    return {**(values or {}), **run}


def completion_options(values: dict[str, Any] | None) -> dict[str, Any]:
    if values is not None and not isinstance(values, dict):
        raise TypeError("orchestrator_extra_args must be a dictionary or None")
    configured = dict(values or {})
    unsupported = set(configured) - _COMPLETION_FIELDS
    if unsupported:
        names = ", ".join(sorted(map(str, unsupported)))
        raise ValueError(f"Unsupported completion option(s): {names}")

    if "max_tokens" in configured:
        value = configured["max_tokens"]
        if type(value) is not int or value < 1:
            raise ValueError("max_tokens must be a positive integer")
    for name, lower_inclusive in (("temperature", True), ("top_p", False)):
        if name not in configured:
            continue
        value = configured[name]
        if type(value) not in (int, float):
            raise ValueError(f"Invalid {name}")
        valid_lower = value >= 0 if lower_inclusive else value > 0
        upper = 2 if name == "temperature" else 1
        if not valid_lower or value > upper or not math.isfinite(value):
            raise ValueError(f"Invalid {name}")
    if "seed" in configured and type(configured["seed"]) is not int:
        raise ValueError("seed must be an integer")
    if "stop" in configured:
        stop = configured["stop"]
        if isinstance(stop, str):
            valid_stop = bool(stop)
        else:
            valid_stop = (
                isinstance(stop, list)
                and 1 <= len(stop) <= 4
                and all(isinstance(item, str) and item for item in stop)
            )
        if not valid_stop:
            raise ValueError("stop must be a nonempty string or 1..4 nonempty strings")
        if isinstance(stop, list):
            configured["stop"] = list(stop)
    return configured

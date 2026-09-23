"""Stable, public-safe configuration identity for one evaluated trial."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from typing import Any

from ge_core.harbor.launch_options import (
    admit_launch_options,
    provider_row_for_harness,
    user_facing_launch_options,
)
from ge_core.harbor.provider_support import gateway_channel_for
from ge_core.models.job_env import (
    JOB_ENV_SELECTOR_NAMES,
    judge_provider_for_selector,
    safe_job_env_selectors,
)
from ge_core.models.market import CredentialSource
from ge_core.models.model_providers import JudgeSelector
from ge_core.models.model_shapes import is_self_hosted_alias, is_self_hosted_judge_route
from ge_core.models.platform_gateway_providers import (
    gateway_provider_for_model,
    is_platform_gateway_model,
)

PROVIDER_DEFAULT = "provider_default"
TASK_DEFAULT = "task_default"
JUDGE_ENV_NAMES = JOB_ENV_SELECTOR_NAMES


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


def _safe_options(harness: str, config: Mapping[str, Any]) -> dict[str, object] | None:
    agent = config.get("agent")
    if not isinstance(agent, Mapping):
        return {}
    if "kwargs" not in agent:
        return {}
    kwargs = agent["kwargs"]
    if not isinstance(kwargs, Mapping):
        return None
    try:
        admitted = {option.name for option in user_facing_launch_options(harness)}
        if any(not isinstance(name, str) or name not in admitted for name in kwargs):
            return None
        validated = admit_launch_options(
            harness,
            dict(kwargs),
        )
        return {name: value for name, value in validated.items()}
    except (ImportError, ValueError):
        return None


def _provider_model_name(
    provider_name: str,
    resolved_model_name: str | None,
    fallback: str,
) -> str | None:
    """Return a model name only when an explicit provider prefix agrees."""
    if resolved_model_name is None:
        return fallback.removeprefix(f"{provider_name}/")
    candidate = resolved_model_name
    candidate_provider, separator, model_name = candidate.partition("/")
    if not separator:
        return candidate
    if candidate_provider != provider_name or not model_name:
        return None
    return model_name


def _model_identity(
    harness: str,
    config: Mapping[str, Any],
    model_info: Mapping[str, Any],
    resolved_model_name: str | None,
) -> tuple[str, str] | None:
    """Return the requested route identity after validating observed evidence."""
    observed_name = _text(model_info.get("name"))
    observed_provider = _text(model_info.get("provider"))
    agent = config.get("agent")
    requested = _text(agent.get("model_name")) if isinstance(agent, Mapping) else None
    if requested is None:
        if observed_name is None or observed_provider is None:
            return None
        model_name = _provider_model_name(
            observed_provider, resolved_model_name, observed_name
        )
        return (observed_provider, model_name) if model_name is not None else None
    if resolved_model_name is not None and resolved_model_name == observed_name:
        provider_name, separator, model_name = resolved_model_name.partition("/")
        if separator and observed_provider == provider_name:
            return (provider_name, model_name) if model_name else None

    try:
        channel = gateway_channel_for(harness)
    except ValueError:
        provider = provider_row_for_harness(harness)
        if provider is None:
            return None
        expected_prefix = f"{provider.harbor_model_prefix}/"
        if not requested.startswith(expected_prefix):
            return None
        model_name = requested.removeprefix(expected_prefix)
        if (
            not provider.admits_model(model_name)
            or observed_name != model_name
            or observed_provider != provider.harbor_model_prefix
        ):
            return None
        resolved = _provider_model_name(
            provider.harbor_model_prefix, resolved_model_name, model_name
        )
        return (
            (provider.harbor_model_prefix, resolved) if resolved is not None else None
        )
    gateway_model = requested
    prefix = channel.harbor_model_prefix
    if prefix is not None:
        expected_prefix = f"{prefix}/"
        if not requested.startswith(expected_prefix):
            return None
        gateway_model = requested.removeprefix(expected_prefix)
    if observed_name != channel.reported_model(gateway_model) or model_info.get(
        "provider"
    ) not in channel.reported_providers(gateway_model):
        return None

    if is_self_hosted_alias(gateway_model):
        return "self-hosted", gateway_model
    if is_platform_gateway_model(gateway_model):
        gateway_provider = gateway_provider_for_model(gateway_model)
        model_name = _provider_model_name(
            gateway_provider.id,
            resolved_model_name,
            gateway_model.partition("/")[2],
        )
        return (gateway_provider.id, model_name) if model_name is not None else None
    provider_name, separator, model_name = gateway_model.partition("/")
    if separator:
        resolved = _provider_model_name(provider_name, resolved_model_name, model_name)
        return (provider_name, resolved) if resolved is not None else None
    provider_name = observed_provider or channel.harbor_provider
    resolved = _provider_model_name(provider_name, resolved_model_name, gateway_model)
    return (provider_name, resolved) if resolved is not None else None


def evaluation_config(
    trial_payload: Mapping[str, Any],
    *,
    judge_env: Mapping[str, str] | None = None,
    credential_source: CredentialSource = CredentialSource.UNKNOWN,
    resolved_model_name: str | None = None,
    model_quantization: str | None = None,
    judge_model_quantization: str | None = None,
    judge_credential_source: CredentialSource | None = None,
) -> tuple[dict[str, object], str] | None:
    """Return comparable configuration identity; unresolved input returns None."""
    if not isinstance(trial_payload, Mapping):
        return None
    if credential_source is CredentialSource.UNKNOWN:
        return None
    agent_info = trial_payload.get("agent_info")
    if not isinstance(agent_info, Mapping):
        return None
    model_info = agent_info.get("model_info")
    if not isinstance(model_info, Mapping):
        return None
    harness = _text(agent_info.get("name"))
    harness_version = _text(agent_info.get("version"))
    if harness is None or harness_version is None:
        return None

    config = trial_payload.get("config")
    config = config if isinstance(config, Mapping) else {}
    identity = _model_identity(harness, config, model_info, resolved_model_name)
    if identity is None:
        return None
    model_provider, model_name = identity
    options = _safe_options(harness, config)
    if options is None:
        return None
    provider = provider_row_for_harness(harness)
    effort_key = (
        provider.effort_agent_kwarg if provider is not None else None
    ) or "reasoning_effort"
    effort = _text(options.get(effort_key)) or PROVIDER_DEFAULT
    requested_env = {
        name: value
        for name, value in (judge_env or {}).items()
        if name in JUDGE_ENV_NAMES
    }
    env = safe_job_env_selectors(requested_env)
    if requested_env.keys() - env.keys():
        return None
    judge_backend = env.get("REWARDKIT_JUDGE", TASK_DEFAULT)
    judge_model = env.get("REWARDKIT_MODEL", TASK_DEFAULT)
    judge_provider = judge_provider_for_selector(judge_backend)
    if (
        judge_provider is not None
        and judge_provider.judge_selector is JudgeSelector.CLI_NAME
        and judge_model == TASK_DEFAULT
    ):
        return None
    if (
        judge_provider is not None
        and judge_provider.id == "claude-code"
        and (judge_model == TASK_DEFAULT or not judge_model.startswith("claude-"))
    ):
        return None
    direct_judge = (
        judge_provider is not None
        and bool(judge_provider.credential_kinds)
        and not judge_provider.judge_via_platform_gateway
    )
    if direct_judge and judge_credential_source in (
        None,
        CredentialSource.UNKNOWN,
    ):
        return None
    judge_effort = (
        env.get(judge_provider.effort_env, PROVIDER_DEFAULT)
        if judge_provider is not None and judge_provider.effort_env is not None
        else PROVIDER_DEFAULT
    )
    model_quantization = _text(model_quantization)
    judge_model_quantization = _text(judge_model_quantization)
    if model_provider == "self-hosted" and model_quantization is None:
        return None
    if is_self_hosted_judge_route(judge_backend) and judge_model_quantization is None:
        return None
    judge: dict[str, object] = {
        "backend": judge_backend,
        "model": judge_model,
        "effort": judge_effort,
    }
    if direct_judge:
        assert judge_credential_source is not None
        judge["credential_source"] = judge_credential_source.value
    if judge_model_quantization is not None:
        judge["model_quantization"] = judge_model_quantization
    document: dict[str, object] = {
        "model_provider": model_provider,
        "model_name": model_name,
        "harness": harness,
        "harness_version": harness_version,
        "credential_source": credential_source.value,
        "reasoning_effort": effort,
        "agent_options": options,
        "judge": judge,
    }
    if model_quantization is not None:
        document["model_quantization"] = model_quantization
    try:
        encoded = json.dumps(
            document,
            allow_nan=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode()
    except (TypeError, ValueError):
        return None
    return document, f"sha256:{hashlib.sha256(encoded).hexdigest()}"

"""The graded-run cells of the web's `completed-runs-table.tsx`, stored as finished
text so the public site holds no label rules; `public_run_labels.json` proves both."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Sequence
from decimal import ROUND_HALF_UP, Decimal

from ge_api.schemas import (
    EvaluationConfigurationRead,
    RetainedMetricsRead,
    RunRead,
    RunTrialSummaryRead,
    SelfHostedReasoningRead,
)
from ge_api.services.effective_effort import DEFAULT_EFFORT_LABEL
from ge_api.services.evaluation_config import PROVIDER_DEFAULT, has_own_effort
from ge_core.models.credential import CredentialProvider

DASH = "—"
NOT_RECORDED = "Not recorded"
#: Moves when a cell's wording changes, so every stored public run chunk is rebuilt.
LABELS_VERSION = 2
#: The join of a run's several agents or models, as the web's `RUN_LIST_JOIN`.
LIST_JOIN = " + "
#: A self-hosted model's provider name, and the name a run routes it under.
SELF_HOSTED = "self-hosted"
_SELF_HOSTED_PREFIX = f"{SELF_HOSTED}/"
_SELF_HOSTED_ROUTE = re.compile(rf"^openai/(?={_SELF_HOSTED_PREFIX})")
#: The web's `BYOK_MODEL_ROUTE`, the `openai/byok/` own-key judge route.
_BYOK_ROUTE = re.compile(r"^openai/byok/")
_PROVIDERS = frozenset(provider.value for provider in CredentialProvider)
_REASONING = "reasoning"

#: What a row's Tokens and Cost cells read: its best trial's evidence, or the run's own.
Usage = RunRead | RunTrialSummaryRead


def _fixed(value: float, places: int) -> str:
    """`toFixed`: a tie rounds up, where Python's format rounds it to even."""
    return str(
        Decimal(value).quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)
    )


def _unique(values: Iterable[str]) -> list[str]:
    """Each value once, in first-seen order."""
    return list(dict.fromkeys(values))


def _bare_model(model: str) -> str:
    """The last path segment of a server's model id (`unsloth/<model>` is `<model>`)."""
    segments = [segment for segment in model.split("/") if segment]
    return segments[-1] if segments else model


def _without_provider(name: str) -> str:
    """The model id after a leading provider; `openai/` may also be the gateway route
    in front of another provider (`openai/gradiated/z-ai/glm-5.3` is `z-ai/glm-5.3`)."""
    provider, separator, model = name.partition("/")
    if not separator or provider not in _PROVIDERS:
        return name
    return _without_provider(model) if provider == "openai" else model


def _display_model(name: str) -> str:
    """A run's model alone, without its route, provider or self-hosted server."""
    unrouted = _BYOK_ROUTE.sub("", _SELF_HOSTED_ROUTE.sub("", name))
    if not unrouted.startswith(_SELF_HOSTED_PREFIX):
        return _without_provider(unrouted)
    return _bare_model(unrouted.removeprefix(_SELF_HOSTED_PREFIX))


def _configuration_model(configuration: EvaluationConfigurationRead) -> str:
    """The configuration's model alone; self-hosted shows its server's last segment."""
    if configuration.model_provider == SELF_HOSTED:
        return _bare_model(configuration.model_name)
    return configuration.model_name


def _with_quant(model: str | None, quant: str | None) -> str | None:
    """Add the frozen quant, unless an old self-hosted alias already ends in it."""
    if not model or not quant:
        return model
    slug = re.sub(r"[^a-z0-9.-]+", "-", quant.lower())
    return model if model.endswith(f"-{slug}") else f"{model} · {quant}"


def _target_label(
    configurations: Sequence[EvaluationConfigurationRead],
    key: Callable[[EvaluationConfigurationRead], str],
    value: Callable[[EvaluationConfigurationRead], str],
    submitted: str | None,
) -> str:
    """What ran, then each submitted target no configuration resolved."""
    resolved = {key(configuration) for configuration in configurations}
    labels = _unique(value(configuration) for configuration in configurations)
    for target in submitted.split(LIST_JOIN) if submitted else []:
        routed = target.partition("/")[2] if "/" in target else target
        if target not in resolved and routed not in resolved and target not in labels:
            labels.append(target)
    return LIST_JOIN.join(labels) or DASH


def model_label(run: RunRead) -> str:
    """The Model cell."""

    def value(configuration: EvaluationConfigurationRead) -> str:
        """The configuration's model and quant."""
        quant = configuration.model_quantization
        return _configuration_model(configuration) + (f" · {quant}" if quant else "")

    models = LIST_JOIN.join(_display_model(name) for name in run.models) or None
    return _target_label(
        run.evaluation_configurations,
        _configuration_model,
        value,
        _with_quant(models, run.model_quantization),
    )


def harness_label(run: RunRead) -> str:
    """The Harness cell."""
    return _target_label(
        run.evaluation_configurations,
        lambda configuration: configuration.harness,
        lambda configuration: (
            f"{configuration.harness} {configuration.harness_version}"
        ),
        LIST_JOIN.join(run.agents) or None,
    )


def _model_default(reasoning: SelfHostedReasoningRead) -> str:
    """What a self-hosted model's own server stated about its effort."""
    if reasoning.default_effort:
        return f"model default: {reasoning.default_effort}"
    return "model default (reasoning)" if reasoning.supports else "model default"


def _effort(value: str, run: RunRead) -> str:
    """A run's effort; one not recorded yet shows the reasoning its route froze."""
    if value != PROVIDER_DEFAULT:
        return value
    frozen = (run.model_sampling or {}).get(_REASONING)
    if isinstance(frozen, str):
        return frozen
    if run.model_reasoning:
        return _model_default(run.model_reasoning)
    return DEFAULT_EFFORT_LABEL


def reasoning_label(run: RunRead) -> str:
    """The Reasoning cell: retained efforts, else the evaluated configurations'."""
    efforts = run.reasoning_efforts or [
        configuration.reasoning_effort
        for configuration in run.evaluation_configurations
        if has_own_effort(configuration.harness)
    ]
    return LIST_JOIN.join(_unique(_effort(value, run) for value in efforts)) or DASH


def _complete_tokens(covered: int, metrics: RetainedMetricsRead) -> bool:
    """Whether every expected trajectory supplied this token count."""
    return (
        metrics.total_trajectories > 0
        and covered == metrics.total_trajectories
        and not metrics.missing_trajectory_inventory
    )


def tokens_label(usage: Usage | None) -> str:
    """The Tokens cell's total, which counts cached input once, inside input."""
    if usage is None:
        return DASH
    metrics = usage.retained_metrics
    if metrics is None:
        prompt, completion = usage.n_input_tokens, usage.n_output_tokens
        if prompt is None and completion is None and usage.n_cache_tokens is None:
            return DASH
        partial = False
    else:
        prompt = metrics.known_prompt_tokens
        completion = metrics.known_completion_tokens
        partial = not all(
            _complete_tokens(covered, metrics)
            for covered in (
                metrics.prompt_tokens_covered_trajectories,
                metrics.completion_tokens_covered_trajectories,
            )
        )
    if prompt is None or completion is None:
        return "Total not recorded"
    return f"{prompt + completion:,} total{' · partial' if partial else ''}"


def _recorded(cost: float | None, metrics: RetainedMetricsRead | None) -> bool:
    """Whether a recorded total's scope or coverage establishes its authority."""
    return cost is not None and (
        metrics is None
        or metrics.recorded_cost_scope == "job"
        or (
            metrics.cost_usd_covered_trajectories == metrics.total_trajectories
            and not metrics.missing_trajectory_inventory
        )
    )


def cost_label(usage: Usage | None) -> str:
    """The Cost cell: an estimate bare as a recorded total, coverage in the tooltip."""
    if usage is None:
        return NOT_RECORDED
    cost, metrics = usage.cost_usd, usage.retained_metrics
    if cost is not None and _recorded(cost, metrics):
        return f"${_fixed(cost, 2)}"
    if metrics is not None and metrics.estimated_cost_usd is not None:
        return f"${_fixed(metrics.estimated_cost_usd, 4)}"
    if metrics is not None and metrics.known_cost_usd is not None:
        return f"${_fixed(metrics.known_cost_usd, 4)} recorded · partial"
    return NOT_RECORDED

"""The complete user-facing environment selector surface.

Per-job values are inherited by the host-side Harbor process before Harbor
threads them into a task container. That makes an arbitrary environment name
process control, not merely task configuration: ``PATH``, ``LD_PRELOAD``,
``DOCKER_CONFIG`` and many others can change what the trusted launcher runs or
reads. Only selectors with a reviewed host-side consumer belong here.

Adding a task/container environment channel later requires a different
transport. It must not broaden this bootstrap-process allowlist.

Every value below is DERIVED from the provider table
(``ge_cli_core.models.model_providers``): a new provider is one row there, never a
second list here (ticket 138.A).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import replace
from types import MappingProxyType

from ge_cli_core.models.model_providers import (
    MODEL_PROVIDERS,
    JudgeSelector,
    ModelProvider,
    ModelSurface,
    own_key_judge_row,
)
from ge_cli_core.models.model_shapes import (
    CLAUDE_JUDGE_MODEL_PATTERN,
    CODEX_JUDGE_MODEL_PATTERN,
    DEFAULT_JUDGE_EFFORT,
    MODEL_JUDGE_EFFORT_ENV,
    MODEL_JUDGE_EFFORT_VALUES,
    OPENROUTER_JUDGE_ROUTE_PATTERN,
    is_claude_judge_model,
    is_codex_judge_model,
    is_openrouter_judge_route,
)

__all__ = [
    "CLAUDE_JUDGE_MODEL_PATTERN",
    "CODEX_JUDGE_MODEL_PATTERN",
    "JOB_ENV_SELECTOR_HELP",
    "JOB_ENV_SELECTOR_NAMES",
    "JOB_ENV_SELECTOR_RULES",
    "JOB_ENV_SELECTOR_VALUES",
    "JUDGE_MODEL_VALUES",
    "OPENROUTER_JUDGE_ROUTE_PATTERN",
    "ROUTED_JUDGE_PREFIXES",
    "SHAPED_JUDGE_MODELS",
    "effort_selector",
    "judge_effort_levels",
    "with_default_judge_effort",
    "is_claude_judge_model",
    "is_codex_judge_model",
    "judge_provider_for_selector",
    "api_judge_model_fill",
    "is_openrouter_judge_route",
    "safe_job_env_selectors",
    "is_approved_job_env_selector",
    "refused_job_env_selector_names",
]


def _judges(selector: JudgeSelector) -> tuple[ModelProvider, ...]:
    return tuple(
        provider
        for provider in MODEL_PROVIDERS.values()
        if provider.serves(ModelSurface.JUDGE) and provider.judge_selector is selector
    )


_CLI_JUDGES = _judges(JudgeSelector.CLI_NAME)
_ROUTED_JUDGES = _judges(JudgeSelector.PROVIDER_ROUTE)

#: The `<prefix>/` a routed judge's `REWARDKIT_JUDGE` value starts with, per routed row.
ROUTED_JUDGE_PREFIXES: tuple[str, ...] = tuple(
    dict.fromkeys(
        prefix
        for provider in _ROUTED_JUDGES
        for prefix in (provider.judge_route_prefix, provider.own_key_judge_prefix)
        if prefix
    )
)


def _judge_route_admits(provider: ModelProvider) -> Callable[[str], bool] | None:
    """The shape check a `REWARDKIT_JUDGE` value must pass for this routed
    judge: its own, unless the row names a judge-specific one (425)."""
    return provider.judge_admits or provider.admits


def judge_provider_for_selector(selector: str | None) -> ModelProvider | None:
    """The provider row a `REWARDKIT_JUDGE` value names: a CLI judge by id, a
    routed judge by its `<prefix>/<model>` shape. None for an unknown value."""
    if not selector:
        return None
    row = MODEL_PROVIDERS.get(selector)
    if row is not None and row.serves(ModelSurface.JUDGE):
        return row
    own_key = own_key_judge_row(selector)
    if own_key is not None:
        # The route spends the caller's key, so a row's platform route does not apply.
        return replace(own_key, judge_via_platform_gateway=False)
    matches = [
        provider
        for provider in _ROUTED_JUDGES
        if selector.startswith(f"{provider.judge_route_prefix}/")
        and (admits := _judge_route_admits(provider)) is not None
        and admits(selector)
    ]
    return matches[0] if len(matches) == 1 else None


def api_judge_model_fill(judge: str | None, model: str | None) -> str | None:
    """The `REWARDKIT_MODEL` the runner gives a grader when *judge* is an API judge and
    the run selected no *model*: the judge's selector, which names its model."""
    if model:
        return None
    routed = judge_provider_for_selector(judge)
    if routed is not None and routed.judge_selector is JudgeSelector.PROVIDER_ROUTE:
        return judge
    return None


#: Providers whose slugs carry a measured reasoning effort, by selector name.
_EFFORT_JUDGES: Mapping[str, ModelProvider] = MappingProxyType(
    {
        provider.effort_env: provider
        for provider in _CLI_JUDGES
        if provider.effort_env is not None
    }
)

#: Exact judge-model values reviewed per backend (principal ruling,
#: 2026-08-27: "all judges need to be chooseable"), for the frozen-probed
#: providers. Queryable catalogs admit by shape instead -- see
#: ``SHAPED_JUDGE_MODELS``.
JUDGE_MODEL_VALUES: Mapping[str, frozenset[str]] = MappingProxyType(
    {
        provider.id: provider.model_values
        for provider in _CLI_JUDGES
        if provider.frozen_models
    }
)

#: Judges whose model values are admitted by reviewed SHAPE (queryable,
#: unfreezable catalogs). A new shaped provider is a row, not a branch.
SHAPED_JUDGE_MODELS: Mapping[str, Callable[[str], bool]] = MappingProxyType(
    {
        provider.id: provider.admits
        for provider in _CLI_JUDGES
        if provider.admits is not None
    }
)

#: Exact non-secret values intentionally consumed by the pinned RewardKit
#: verifier. Names alone are not a boundary: accepting arbitrary text under an
#: allowed name would persist opaque credentials in ``job_env`` and then pass
#: them through the host Harbor process. The suite asserts the judge names
#: against the pinned build's ``known_agents()`` rather than trusting a comment.
JOB_ENV_SELECTOR_VALUES: Mapping[str, frozenset[str]] = MappingProxyType(
    {
        "REWARDKIT_JUDGE": frozenset(provider.id for provider in _CLI_JUDGES),
        "REWARDKIT_MODEL": frozenset().union(*JUDGE_MODEL_VALUES.values()),
        **{name: provider.effort_values for name, provider in _EFFORT_JUDGES.items()},
        **(
            {MODEL_JUDGE_EFFORT_ENV: MODEL_JUDGE_EFFORT_VALUES}
            if _ROUTED_JUDGES
            else {}
        ),
    }
)

JOB_ENV_SELECTOR_NAMES: frozenset[str] = frozenset(JOB_ENV_SELECTOR_VALUES)

#: Judges the pinned RewardKit registers that GE does not offer: `fx` (RewardKit 0.2)
#: needs Vercel AI Gateway credentials GE does not hold. The verifier build checks it.
UNOFFERED_REWARDKIT_JUDGES: frozenset[str] = frozenset({"fx"})


def effort_selector(judge: str | None) -> str | None:
    """The selector carrying *judge*'s reasoning effort, or None if it takes none."""
    provider = judge_provider_for_selector(judge)
    return provider.judge_effort_env if provider is not None else None


def judge_effort_levels(env: Mapping[str, str]) -> frozenset[str]:
    """The levels *env*'s judge may run at: an effort-tiered CLI's per-slug ones,
    else its judge's whole vocabulary; empty when the judge takes none."""
    judge, model = env.get("REWARDKIT_JUDGE"), env.get("REWARDKIT_MODEL")
    provider = judge_provider_for_selector(judge)
    if provider is None or provider.judge_effort_env is None:
        return frozenset()
    if provider.judge_selector is JudgeSelector.PROVIDER_ROUTE:
        return provider.judge_effort_values
    if not model:
        return frozenset()
    if provider.effort_required:
        return provider.efforts_for_slug(model)
    return provider.judge_effort_values


def with_default_judge_effort(env: Mapping[str, str] | None) -> dict[str, str] | None:
    """*env* plus its judge's default level when it names none: `medium` (principal,
    2026-11-10), else its only level (an agy slug's own tier); else unchanged."""
    if env is None:
        return None
    # Review 2026-11-10: `medium` is no new level. The pinned Reward Kit already sent
    # its rubric default `medium` to routed judges, and every production codex catalog
    # model lists `medium`; a judge whose levels lack it is left unchanged.
    selector = effort_selector(env.get("REWARDKIT_JUDGE"))
    if selector is None or selector in env:
        return dict(env)
    levels = judge_effort_levels(env)
    if DEFAULT_JUDGE_EFFORT in levels:
        return {**env, selector: DEFAULT_JUDGE_EFFORT}
    if len(levels) == 1:
        return {**env, selector: next(iter(levels))}
    return dict(env)


#: What each selector admits, for the CLI's help and the API's refusal alike.
JOB_ENV_SELECTOR_RULES = (
    "REWARDKIT_JUDGE="
    "codex|claude-code|agy for a CLI judge, or openrouter/<vendor>/<model> "
    "for a provider LLM judge, or openai/byok/<provider>/<model> for a judge on "
    "a saved API key; REWARDKIT_MODEL must name a value reviewed for "
    "that CLI judge (codex: the account catalog, query with `codex debug "
    "models`; claude-code: claude CLI ids/aliases; agy: the live `agy "
    "models` catalog) and never accompanies a provider judge; "
    "CODEX_MODEL_EFFORT=low|medium|high|xhigh|max|ultra sets a selected codex "
    "model's level and CLAUDE_CODE_MODEL_EFFORT=low|medium|high|xhigh|max a "
    "claude-code one; AGY_MODEL_EFFORT=low|medium|high pairs only with "
    "REWARDKIT_JUDGE=agy "
    "and the slug's measured effort, and is required for effort-tiered agy "
    "slugs; REWARDKIT_JUDGE_EFFORT sets a provider LLM judge's level "
    "(none|minimal|low|medium|high|xhigh). A judge that takes a level and names "
    f"none runs at {DEFAULT_JUDGE_EFFORT}."
)
JOB_ENV_SELECTOR_HELP = (
    f"Per-job selector, repeatable. Approved values: {JOB_ENV_SELECTOR_RULES}"
)


#: Name-level value shapes a selector admits besides its enumerated values:
#: routed judge values, plus every shaped judge's model rule.
_SELECTOR_SHAPES: tuple[tuple[str, Callable[[str], bool]], ...] = (
    *(
        ("REWARDKIT_JUDGE", admits)
        for provider in _ROUTED_JUDGES
        if (admits := _judge_route_admits(provider)) is not None
    ),
    *(("REWARDKIT_MODEL", admits) for admits in SHAPED_JUDGE_MODELS.values()),
)


def is_approved_job_env_selector(name: str, value: str) -> bool:
    """Whether ``name=value`` is a reviewed selector pair (exact or shaped).
    Name-level only; which judge's rule binds is the complete-mapping check."""
    if any(shaped == name and admits(value) for shaped, admits in _SELECTOR_SHAPES):
        return True
    return value in JOB_ENV_SELECTOR_VALUES.get(name, ())


def refused_job_env_selector_names(env: Mapping[str, str]) -> frozenset[str]:
    """Return selector names that make the complete mapping unsafe.

    Entry validation alone is insufficient: every model value is reviewed only
    for one backend's command-line consumer, so a model without its backend --
    or paired with a different one -- would reach a consumer the pinned
    transport tests never exercised. Only names are returned so callers can
    explain a refusal without echoing a potentially secret value.
    """
    refused = {
        name
        for name, value in env.items()
        if not is_approved_job_env_selector(name, value)
    }
    judge = env.get("REWARDKIT_JUDGE")
    model = env.get("REWARDKIT_MODEL")
    if "REWARDKIT_MODEL" in env:
        shaped = SHAPED_JUDGE_MODELS.get(judge or "")
        model_ok = (
            shaped(model or "")
            if shaped is not None
            else model in JUDGE_MODEL_VALUES.get(judge or "", ())
        )
        if not model_ok:
            refused.add("REWARDKIT_MODEL")
            if "REWARDKIT_JUDGE" in env:
                refused.add("REWARDKIT_JUDGE")
    for name, provider in _EFFORT_JUDGES.items():
        # Name the ABSENT selector, not the model (Devin, PR 101): the
        # actionable fix is adding the effort, and a refusal naming
        # REWARDKIT_MODEL sent the caller to change the wrong field.
        model_efforts = (
            provider.efforts_for_slug(model or "")
            if judge == provider.id
            else frozenset()
        )
        allowed = (
            (model_efforts if provider.effort_required else provider.effort_values)
            if judge == provider.id and model
            else frozenset()
        )
        if name in env:
            if env[name] not in allowed:
                refused.add(name)
        elif provider.effort_required and model_efforts:
            # Effort-tiered slugs hard-reject at the CLI's arg parse when the
            # flag is absent; refusing here fails submit, not grading.
            refused.add(name)
    # A routed judge's level pairs with a routed judge only; its value is checked above.
    if (
        MODEL_JUDGE_EFFORT_ENV in env
        and effort_selector(judge) != MODEL_JUDGE_EFFORT_ENV
    ):
        refused.add(MODEL_JUDGE_EFFORT_ENV)
    return frozenset(refused)


def safe_job_env_selectors(env: Mapping[str, str]) -> dict[str, str]:
    """Return the complete mapping only when it is safe to display.

    Historical rows predate the exact registry. Reads must not turn those rows
    into a credential echo merely because the current write path is strict.
    """
    return {} if refused_job_env_selector_names(env) else dict(env)

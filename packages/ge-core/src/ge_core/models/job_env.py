"""The complete user-facing environment selector surface.

Per-job values are inherited by the host-side Harbor process before Harbor
threads them into a task container. That makes an arbitrary environment name
process control, not merely task configuration: ``PATH``, ``LD_PRELOAD``,
``DOCKER_CONFIG`` and many others can change what the trusted launcher runs or
reads. Only selectors with a reviewed host-side consumer belong here.

Adding a task/container environment channel later requires a different
transport. It must not broaden this bootstrap-process allowlist.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from types import MappingProxyType

from ge_core.harbor.agy_models import AGY_MODELS

__all__ = [
    "AGY_JUDGE_MODEL_EFFORTS",
    "CODEX_JUDGE_MODEL_PATTERN",
    "JOB_ENV_SELECTOR_HELP",
    "JOB_ENV_SELECTOR_NAMES",
    "JOB_ENV_SELECTOR_VALUES",
    "JUDGE_MODEL_VALUES",
    "OPENROUTER_JUDGE_ROUTE_PATTERN",
    "SHAPED_JUDGE_MODELS",
    "is_codex_judge_model",
    "is_openrouter_judge_route",
    "safe_job_env_selectors",
    "is_approved_job_env_selector",
    "refused_job_env_selector_names",
]


#: ``--effort`` values the pinned rewardkit ``agy`` backend accepts per slug,
#: from the measured catalog (``agy models`` against a real account). An empty
#: set means the slug rejects the flag outright; a non-empty set means agy
#: REQUIRES it (rewardkit only passes ``--effort`` when ``AGY_MODEL_EFFORT``
#: is set, and agy hard-rejects effort-tiered models without it).
AGY_JUDGE_MODEL_EFFORTS: Mapping[str, frozenset[str]] = MappingProxyType(
    {model.slug: model.efforts for model in AGY_MODELS}
)

#: Exact judge-model values reviewed per backend (principal ruling,
#: 2026-08-27: "all judges need to be chooseable"). ``REWARDKIT_MODEL`` is
#: generic in the pinned rewardkit -- ``runner._build_judge_from_toml`` reads
#: it for every AgentJudge and each backend's ``model_args`` renders the CLI
#: flag -- so the pairing below is about which VALUES each CLI consumer has
#: been shown to accept, not about which backend can carry a model at all.
#:
#: Evidence per backend:
#: - codex: NOT a frozen set -- the account catalog is queryable
#:   (``codex debug models`` renders it as JSON; principal ruling,
#:   2026-08-27: "i want the list.. query the models and then use that").
#:   The original frozen value ``gpt-5.2`` proved the point by rotting: it
#:   now 400s account-side while ``gpt-5.4`` and ``gpt-5.6-sol`` answer.
#:   Codex model values are therefore admitted by shape here (the consumer
#:   is ``codex exec -m``, and an unknown slug fails closed with the API's
#:   own 400 at grading), with catalog membership checked where the catalog
#:   is queryable -- the API layer against the live ``codex debug models``
#:   output. See ``is_codex_judge_model``.
#: - claude-code: each value probed live against the claude CLI on this host
#:   (``claude --model <value> --print``, 2026-08-27) -- full ids and the
#:   CLI's documented aliases both resolved and answered.
#: - agy: the measured ``agy models`` enumeration; the slug IS what
#:   ``agy --model`` takes (never constructed from parts).
JUDGE_MODEL_VALUES: Mapping[str, frozenset[str]] = MappingProxyType(
    {
        "claude-code": frozenset(
            {"claude-sonnet-4-6", "claude-opus-4-6", "sonnet", "opus"}
        ),
        "agy": frozenset(AGY_JUDGE_MODEL_EFFORTS),
    }
)

#: Codex judge-model shape: one bounded lowercase slug (the catalog's slugs
#: are ``gpt-5.6-sol``-style). Same containment argument as the OpenRouter
#: route -- the value reaches ``codex exec -m`` as a single argv element,
#: never a shell -- and the same ``sk-`` accident-class refusal.
CODEX_JUDGE_MODEL_PATTERN = r"^[a-z0-9][a-z0-9.-]{0,48}$"

_CODEX_JUDGE_MODEL = re.compile(CODEX_JUDGE_MODEL_PATTERN)


def is_codex_judge_model(value: str) -> bool:
    """Admissible codex judge model by reviewed shape. ``fullmatch``: Python's
    ``$`` admits a trailing newline the DB CHECK refuses (Devin, PR 101)."""
    return bool(_CODEX_JUDGE_MODEL.fullmatch(value)) and "sk-" not in value


#: Exact non-secret values intentionally consumed by the pinned RewardKit
#: verifier. Names alone are not a boundary: accepting arbitrary text under an
#: allowed name would persist opaque credentials in ``job_env`` and then pass
#: them through the host Harbor process.
#:
#: The pinned RewardKit's agent registry is ``codex``, ``claude-code``, and --
#: since the pin moved to the fork commit that carries it -- ``agy``, Google's
#: Antigravity CLI. Each value here is admissible only because
#: ``rewardkit.agents.register_agent`` actually registers a backend under that
#: name in the pinned build; the suite asserts this set against
#: ``known_agents()`` rather than trusting the comment, so a fork rebase that
#: drops the agy patch fails here instead of at grading time.
JOB_ENV_SELECTOR_VALUES: Mapping[str, frozenset[str]] = MappingProxyType(
    {
        "REWARDKIT_JUDGE": frozenset({"claude-code", "codex", "agy"}),
        "REWARDKIT_MODEL": frozenset().union(*JUDGE_MODEL_VALUES.values()),
        "AGY_MODEL_EFFORT": frozenset({"low", "medium", "high"}),
    }
)

JOB_ENV_SELECTOR_NAMES: frozenset[str] = frozenset(JOB_ENV_SELECTOR_VALUES)

#: A judge name that is NOT a registered CLI agent becomes rewardkit's
#: ``LLMJudge``: the string goes to ``litellm.acompletion(model=...)`` -- the
#: exact consumer the pinned build's own default judge uses. That branch is
#: model routing, not a subprocess, so the process-control rationale for
#: frozen values does not apply; what remains is the no-secret-persistence
#: rule, held by shape: an OpenRouter route is exactly two lowercase path
#: segments after the provider prefix, bounded, and the app layer additionally
#: validates membership in the live credential-derived catalog before submit.
#: (Shape alone cannot prove a string is not a secret -- ``sk-`` is refused as
#: the accident class we can catch -- which is why this admits only the
#: ``openrouter/`` prefix and not arbitrary litellm routes.)
OPENROUTER_JUDGE_ROUTE_PATTERN = (
    r"^openrouter/[a-z0-9][a-z0-9._-]{0,48}/[a-z0-9][a-z0-9._:-]{0,48}$"
)

_OPENROUTER_JUDGE_ROUTE = re.compile(OPENROUTER_JUDGE_ROUTE_PATTERN)


def is_openrouter_judge_route(value: str) -> bool:
    """OpenRouter LLM-judge route by reviewed shape. ``fullmatch`` for DB
    CHECK parity on trailing newlines (see ``is_codex_judge_model``)."""
    return bool(_OPENROUTER_JUDGE_ROUTE.fullmatch(value)) and "sk-" not in value


JOB_ENV_SELECTOR_HELP = (
    "Per-job selector, repeatable. Approved values: REWARDKIT_JUDGE="
    "codex|claude-code|agy for a CLI judge, or openrouter/<vendor>/<model> "
    "for a provider LLM judge; REWARDKIT_MODEL must name a value reviewed for "
    "that CLI judge (codex: the account catalog, query with `codex debug "
    "models`; claude-code: claude CLI ids/aliases; agy: measured agy slugs) "
    "and never accompanies a provider judge; "
    "AGY_MODEL_EFFORT=low|medium|high pairs only with REWARDKIT_JUDGE=agy "
    "and the slug's measured effort, and is required for effort-tiered agy "
    "slugs."
)


#: Judges whose model values are admitted by reviewed SHAPE (queryable,
#: unfreezable catalogs). A new shaped provider is a row here, not a branch.
SHAPED_JUDGE_MODELS: Mapping[str, Callable[[str], bool]] = MappingProxyType(
    {"codex": is_codex_judge_model}
)

#: Name-level value shapes a selector admits besides its enumerated values:
#: routed judge values, plus every shaped judge's model rule.
_SELECTOR_SHAPES: tuple[tuple[str, Callable[[str], bool]], ...] = (
    ("REWARDKIT_JUDGE", is_openrouter_judge_route),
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
    transport tests never exercised. Likewise ``AGY_MODEL_EFFORT`` renders an
    agy-only flag whose valid values are per-slug, measured, and required
    exactly when the slug is effort-tiered.

    Only names are returned so callers can explain a refusal without echoing a
    potentially secret value from the untrusted mapping.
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
    if "AGY_MODEL_EFFORT" in env:
        allowed_efforts = (
            AGY_JUDGE_MODEL_EFFORTS.get(model or "", frozenset())
            if judge == "agy"
            else frozenset()
        )
        if env["AGY_MODEL_EFFORT"] not in allowed_efforts:
            refused.add("AGY_MODEL_EFFORT")
    elif (
        judge == "agy"
        and model is not None
        and AGY_JUDGE_MODEL_EFFORTS.get(model, frozenset())
    ):
        # Name the ABSENT selector, not the model (Devin, PR 101): the
        # actionable fix is adding AGY_MODEL_EFFORT, and a refusal naming
        # REWARDKIT_MODEL sent the caller to change the wrong field.
        refused.add("AGY_MODEL_EFFORT")
        # Effort-tiered agy slugs hard-reject at agy arg-parse time when
        # --effort is absent; refusing here fails the submit instead of the
        # grading subprocess.
    return frozenset(refused)


def safe_job_env_selectors(env: Mapping[str, str]) -> dict[str, str]:
    """Return the complete mapping only when it is safe to display.

    Historical rows predate the exact registry. Reads must not turn those rows
    into a credential echo merely because the current write path is strict.
    """
    return {} if refused_job_env_selector_names(env) else dict(env)

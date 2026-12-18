"""Reviewed value shapes for model surfaces whose catalogs cannot be frozen.

Lives below the provider table so a row can reference a shape without a cycle.
"""

from __future__ import annotations

import hashlib
import re
from uuid import UUID

from ge_cli_core.scrubber import credential_shape_in

__all__ = [
    "gateway_selection_id",
    "login_deployment_alias",
    "AGY_EFFORT_BASE_PATTERN",
    "AGY_EFFORT_SUFFIX_PATTERN",
    "AGY_EFFORT_VALUES",
    "AGY_MODEL_ID_PATTERN",
    "CLAUDE_CODE_EFFORT_VALUES",
    "CLAUDE_JUDGE_MODEL_PATTERN",
    "CODEX_JUDGE_MODEL_PATTERN",
    "DEFAULT_JUDGE_EFFORT",
    "MODEL_JUDGE_EFFORT_ENV",
    "MODEL_JUDGE_EFFORT_VALUES",
    "MUSE_CODE_EFFORT_VALUES",
    "MUSE_MODEL_ID_PATTERN",
    "GOOGLE_MODEL_ID_PATTERN",
    "GROK_EFFORT_VALUES",
    "GROK_MODEL_ID_PATTERN",
    "CHEAPERINFERENCE_MODEL_ID_PATTERN",
    "CHEAPERINFERENCE_JUDGE_ROUTE_PATTERN",
    "DEEPSEEK_MODEL_ID_PATTERN",
    "GRADIATED_MODEL_ID_PATTERN",
    "OPENAI_MODEL_ID_PATTERN",
    "OPENROUTER_JUDGE_ROUTE_PATTERN",
    "SELF_HOSTED_ALIAS_PATTERN",
    "SELF_HOSTED_JUDGE_ROUTE_PATTERN",
    "SELF_HOSTED_MODEL_PATTERN",
    "SELF_HOSTED_MODEL_PREFIX",
    "agy_model_efforts",
    "is_agy_model_id",
    "is_claude_judge_model",
    "is_codex_judge_model",
    "is_cursor_model_id",
    "is_google_model_id",
    "is_muse_model_id",
    "is_grok_model_id",
    "is_cheaperinference_model_id",
    "is_cheaperinference_judge_route",
    "is_deepseek_model_id",
    "is_gradiated_model_id",
    "is_openai_model_id",
    "is_openrouter_judge_route",
    "is_self_hosted_alias",
    "is_self_hosted_judge_route",
    "is_self_hosted_model",
    "names_self_hosted_model",
    "self_hosted_canonical_model",
]

# Claude accepts its account aliases (including ``sonnet[1m]``) and full IDs.
CLAUDE_JUDGE_MODEL_PATTERN = (
    r"^(claude-[a-z0-9][a-z0-9.-]{0,56}|sonnet(\[1m\])?|"
    r"opus(\[1m\])?|haiku|fable(\[1m\])?|best|opusplan|default)$"
)

#: One bounded lowercase slug, the shape the account catalog returns
#: (``gpt-5.6-sol``). The value reaches ``codex exec -m`` as a single argv
#: element, never a shell.
CODEX_JUDGE_MODEL_PATTERN = r"^[a-z0-9][a-z0-9.-]{0,48}$"

#: Exactly two lowercase path segments after the provider prefix. Only the
#: ``openrouter/`` prefix is admitted, never arbitrary litellm routes.
OPENROUTER_JUDGE_ROUTE_PATTERN = (
    r"^openrouter/[a-z0-9][a-z0-9._-]{0,48}/[a-z0-9][a-z0-9._:-]{0,48}$"
)

#: A self-hosted model as the platform gateway names it (ticket 144): a
#: slash-free alias so every pinned Harbor adapter keeps it intact.
SELF_HOSTED_ALIAS_PATTERN = r"^sh-[0-9a-f]{8}-[a-z0-9][a-z0-9.-]{0,60}$"

#: A self-hosted model as a run names it: the server's own model id under a fixed
#: namespace no provider row uses. The alias above stays the gateway's entry name.
SELF_HOSTED_MODEL_PREFIX = "self-hosted"
SELF_HOSTED_MODEL_PATTERN = r"^self-hosted/[A-Za-z0-9][A-Za-z0-9._:/-]{0,182}$"

#: The same alias behind LiteLLM's OpenAI-compatible route, as a judge value.
SELF_HOSTED_JUDGE_ROUTE_PATTERN = r"^openai/sh-[0-9a-f]{8}-[a-z0-9][a-z0-9.-]{0,60}$"

#: One bounded lowercase slug, the shape OpenAI's `/v1/models` returns
#: (``gpt-5.4``). Reaches Harbor as a single argv element, never a shell.
OPENAI_MODEL_ID_PATTERN = r"^[a-z0-9][a-z0-9.-]{0,64}$"

#: One of the three families offered through agy (agy_models.py), else bounded
#: like OPENAI_MODEL_ID_PATTERN; a bare slug would admit codex's values too.
AGY_MODEL_ID_PATTERN = r"^(gemini|claude|gpt-oss)-[a-z0-9][a-z0-9.-]{0,60}$"
#: Reasoning tiers `agy --effort` parses at all (agy_models.py's measured
#: probe); literal so the SQL trigger's pattern (job_env_sql.py) is deterministic.
AGY_EFFORT_VALUES: frozenset[str] = frozenset({"high", "medium", "low"})
#: A slug's suffix names the one tier above it accepts; no suffix means
#: `--effort` is refused outright (agy_models.py).
AGY_EFFORT_SUFFIX_PATTERN = r"-(high|medium|low)$"
#: Families whose bare base takes one tier through `--effort` (probe 2026-10-02,
#: agy 1.2.14: `--model gemini-3.8-flash --effort high`); Claude slugs take none.
#: Reviewed (L7 residual): agy lists every gemini/gpt-oss slug with a tier
#: (agy-1.2.14-models.tsv), so a bare one with no tiers does not occur; were a later
#: agy to list one, its runs go without `--effort` and its judge is refused, not misrun.
AGY_EFFORT_BASE_PATTERN = r"^(gemini|gpt-oss)-"

#: One bounded lowercase slug after Google strips its ``models/`` prefix
#: (``gemini-3.1-pro``).
GOOGLE_MODEL_ID_PATTERN = r"^[a-z0-9][a-z0-9.-]{0,64}$"

#: A Muse Code model id is a lowercase slug the CLI takes as one argv element, checked
#: on top of being in the stored list. It has no length cap (Code rule 12).
MUSE_MODEL_ID_PATTERN = r"^[a-z0-9][a-z0-9._:-]*$"
CHEAPERINFERENCE_MODEL_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,182}$"

#: One bounded lowercase slug (460), as DeepSeek's live `/models` lists them.
DEEPSEEK_MODEL_ID_PATTERN = r"^[a-z0-9][a-z0-9.-]{0,64}$"

#: A Gradiated model id, author-namespaced and cased as its `/v1/models` lists them
#: (`Qwen/Qwen3.8-27B`, 2026-12-18). No length cap (Code rule 12).
GRADIATED_MODEL_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._:/-]*$"

#: A grok slug as the chat proxy's `/v1/models` lists them (grok-4.7, 2026-10-18).
GROK_MODEL_ID_PATTERN = r"^grok-[a-z0-9][a-z0-9.-]{0,60}$"
#: A Cursor `agent models` id (2026-11-16): lowercase, dots and hyphens. No length cap:
#: the listing that day was all lowercase, and a longer id must still be offered.
CURSOR_MODEL_ID_PATTERN = r"^[a-z0-9][a-z0-9.-]*$"
#: What grok-build's `--reasoning-effort` accepts.
GROK_EFFORT_VALUES = frozenset(
    {"none", "minimal", "low", "medium", "high", "xhigh", "max"}
)
#: What muse-code's `--reasoning-effort` accepts (muse_code.py's Literal).
MUSE_CODE_EFFORT_VALUES = frozenset(
    {"minimal", "low", "medium", "high", "xhigh", "ultra"}
)
#: What `claude --effort` accepts (2.1.322 `--help`), for the claude-code judge.
CLAUDE_CODE_EFFORT_VALUES = frozenset({"low", "medium", "high", "xhigh", "max"})
#: The variable carrying a routed (LiteLLM) judge's level, which RewardKit applies
#: over the rubric's `reasoning_effort`.
MODEL_JUDGE_EFFORT_ENV = "REWARDKIT_JUDGE_EFFORT"
#: LiteLLM's levels without `max`, which the pinned LiteLLM runs as `xhigh`.
MODEL_JUDGE_EFFORT_VALUES = frozenset(
    {"none", "minimal", "low", "medium", "high", "xhigh"}
)
#: The level a judge gets when its launch names none and it takes `medium` (2026-11-10).
DEFAULT_JUDGE_EFFORT = "medium"

#: CheaperInference has no litellm-native provider prefix (425, proved live):
#: the judge route wraps the exact harbor model name in ``openai/``.
CHEAPERINFERENCE_JUDGE_ROUTE_PATTERN = (
    r"^openai/cheaperinference/[A-Za-z0-9][A-Za-z0-9._:/-]{0,182}$"
)

#: Every judge on a saved API key: the gateway serves ``byok/<prefix>/<model>`` to the
#: grader's own key, so a provider with a gateway upstream needs no route of its own.
OWN_KEY_JUDGE_WRAPPER = "openai/byok"
OWN_KEY_JUDGE_ROUTE_PATTERN = (
    r"^openai/byok/[a-z0-9-]+/[A-Za-z0-9][A-Za-z0-9._:/-]{0,182}$"
)

_AGY_MODEL_ID = re.compile(AGY_MODEL_ID_PATTERN)
_AGY_EFFORT_SUFFIX = re.compile(AGY_EFFORT_SUFFIX_PATTERN)
_AGY_EFFORT_BASE = re.compile(AGY_EFFORT_BASE_PATTERN)
_CODEX_JUDGE_MODEL = re.compile(CODEX_JUDGE_MODEL_PATTERN)
_CLAUDE_JUDGE_MODEL = re.compile(CLAUDE_JUDGE_MODEL_PATTERN)
_OPENROUTER_JUDGE_ROUTE = re.compile(OPENROUTER_JUDGE_ROUTE_PATTERN)
_SELF_HOSTED_ALIAS = re.compile(SELF_HOSTED_ALIAS_PATTERN)
_SELF_HOSTED_JUDGE_ROUTE = re.compile(SELF_HOSTED_JUDGE_ROUTE_PATTERN)
_SELF_HOSTED_MODEL = re.compile(SELF_HOSTED_MODEL_PATTERN)
_OUTSIDE_SELF_HOSTED_MODEL = re.compile(r"[^A-Za-z0-9._:/-]")
_OPENAI_MODEL_ID = re.compile(OPENAI_MODEL_ID_PATTERN)
_GOOGLE_MODEL_ID = re.compile(GOOGLE_MODEL_ID_PATTERN)
_MUSE_MODEL_ID = re.compile(MUSE_MODEL_ID_PATTERN)
_CHEAPERINFERENCE_MODEL_ID = re.compile(CHEAPERINFERENCE_MODEL_ID_PATTERN)
_CHEAPERINFERENCE_JUDGE_ROUTE = re.compile(CHEAPERINFERENCE_JUDGE_ROUTE_PATTERN)
_OWN_KEY_JUDGE_ROUTE = re.compile(OWN_KEY_JUDGE_ROUTE_PATTERN)
_DEEPSEEK_MODEL_ID = re.compile(DEEPSEEK_MODEL_ID_PATTERN)
_GRADIATED_MODEL_ID = re.compile(GRADIATED_MODEL_ID_PATTERN)
_GROK_MODEL_ID = re.compile(GROK_MODEL_ID_PATTERN)
_CURSOR_MODEL_ID = re.compile(CURSOR_MODEL_ID_PATTERN)


def is_agy_model_id(value: str) -> bool:
    """Admissible agy model id from its live `agy models` catalog."""
    return bool(_AGY_MODEL_ID.fullmatch(value)) and "sk-" not in value


def agy_model_efforts(slug: str) -> frozenset[str]:
    """The tiers `--effort` may name: a suffixed slug's own tier, any measured tier
    for a tiered family's base, none for the rest (Claude)."""
    match = _AGY_EFFORT_SUFFIX.search(slug)
    if match:
        return frozenset({match.group(1)})
    return AGY_EFFORT_VALUES if _AGY_EFFORT_BASE.match(slug) else frozenset()


def is_codex_judge_model(value: str) -> bool:
    """Admissible codex judge model by reviewed shape. ``fullmatch``: Python's
    ``$`` admits a trailing newline the DB CHECK refuses (Devin, PR 101)."""
    return bool(_CODEX_JUDGE_MODEL.fullmatch(value)) and "sk-" not in value


def is_claude_judge_model(value: str) -> bool:
    """Admissible Claude CLI alias or full model ID from its live catalog."""
    return bool(_CLAUDE_JUDGE_MODEL.fullmatch(value)) and "sk-" not in value


def is_openrouter_judge_route(value: str) -> bool:
    """OpenRouter LLM-judge route by reviewed shape. ``fullmatch`` for DB
    CHECK parity on trailing newlines (see ``is_codex_judge_model``)."""
    return bool(_OPENROUTER_JUDGE_ROUTE.fullmatch(value)) and "sk-" not in value


def login_deployment_alias(credential_id: UUID, upstream_model: str) -> str:
    """The gateway's housekeeping name for one login's entry for one model; it
    never leaves the gateway and its registration row (jobs carry the real model)."""
    digest = hashlib.sha256(upstream_model.encode()).hexdigest()[:12]
    return f"ge-own-{credential_id.hex}-{digest}"


def is_self_hosted_alias(value: str) -> bool:
    """Shape only, equal to the exported pattern the DB CHECK and the TS mirror
    carry: a derived alias may legitimately contain ``sk-`` (``task-router-7b``)."""
    return bool(_SELF_HOSTED_ALIAS.fullmatch(value))


def is_self_hosted_model(value: str) -> bool:
    """A run's name for a self-hosted model, by reviewed shape (``fullmatch``)."""
    return bool(_SELF_HOSTED_MODEL.fullmatch(value))


def names_self_hosted_model(value: str) -> bool:
    """Whether a route or job model is self-hosted: today's ``self-hosted/`` name,
    or the gateway alias a route admitted before 2026-10-06 carries as its model."""
    return is_self_hosted_model(value) or is_self_hosted_alias(value)


def self_hosted_canonical_model(model_id: str) -> str:
    """The name a run carries for a self-hosted model: the server's own model id
    under ``self-hosted/``, with each character outside the reviewed shape as ``-``."""
    slug = _OUTSIDE_SELF_HOSTED_MODEL.sub("-", model_id).lstrip("._:/-")[:183]
    if not slug:
        raise ValueError("self-hosted model id has no usable name")
    return f"{SELF_HOSTED_MODEL_PREFIX}/{slug}"


def is_self_hosted_judge_route(value: str) -> bool:
    """Self-hosted LLM-judge route by reviewed shape (``fullmatch``, as above);
    the ``sk-`` ban is here, on the admitted selector, matching ``job_env_sql``."""
    return bool(_SELF_HOSTED_JUDGE_ROUTE.fullmatch(value)) and "sk-" not in value


def is_openai_model_id(value: str) -> bool:
    """Admissible OpenAI model id from its live `/v1/models` catalog."""
    return bool(_OPENAI_MODEL_ID.fullmatch(value)) and "sk-" not in value


def is_google_model_id(value: str) -> bool:
    """Admissible Google model id from its live `/v1beta/models` catalog."""
    return bool(_GOOGLE_MODEL_ID.fullmatch(value)) and "sk-" not in value


def is_muse_model_id(value: str) -> bool:
    """A Muse Code model id of admissible shape; the list check is separate."""
    return bool(_MUSE_MODEL_ID.fullmatch(value)) and "sk-" not in value


def is_cheaperinference_model_id(value: str) -> bool:
    """Admissible model id from CheaperInference's reviewed live catalog."""
    return bool(_CHEAPERINFERENCE_MODEL_ID.fullmatch(value)) and "sk-" not in value


def is_cheaperinference_judge_route(value: str) -> bool:
    """CheaperInference LLM-judge route by reviewed shape (425): the
    litellm-native ``openai/`` wrapper around the exact harbor model name."""
    return bool(_CHEAPERINFERENCE_JUDGE_ROUTE.fullmatch(value)) and "sk-" not in value


def is_own_key_judge_route(value: str) -> bool:
    """A judge route spending a saved API key through the gateway, by shape alone."""
    return bool(_OWN_KEY_JUDGE_ROUTE.fullmatch(value)) and "sk-" not in value


def is_deepseek_model_id(value: str) -> bool:
    """Admissible model id from DeepSeek's live `/models` catalog (460)."""
    return bool(_DEEPSEEK_MODEL_ID.fullmatch(value)) and "sk-" not in value


def is_gradiated_model_id(value: str) -> bool:
    """Admissible model id from a Gradiated key's `/v1/models` listing."""
    return (
        bool(_GRADIATED_MODEL_ID.fullmatch(value))
        and credential_shape_in(value) is None
    )


def is_grok_model_id(value: str) -> bool:
    """Admissible grok model id from the sign-in's live `/v1/models` catalog."""
    return bool(_GROK_MODEL_ID.fullmatch(value)) and "sk-" not in value


def is_cursor_model_id(value: str) -> bool:
    """Admissible id from a sign-in's `agent models` list."""
    return bool(_CURSOR_MODEL_ID.fullmatch(value)) and "sk-" not in value


def gateway_selection_id(model: str) -> str:
    """Keep the historical bare OpenRouter id; other providers stay qualified."""
    return model.removeprefix("openrouter/")

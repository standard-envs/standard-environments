"""Reviewed value shapes for model surfaces whose catalogs cannot be frozen.

Lives below the provider table so a row can reference a shape without a cycle.
"""

from __future__ import annotations

import re

__all__ = [
    "CLAUDE_JUDGE_MODEL_PATTERN",
    "CODEX_JUDGE_MODEL_PATTERN",
    "GOOGLE_MODEL_ID_PATTERN",
    "CHEAPERINFERENCE_MODEL_ID_PATTERN",
    "CHEAPERINFERENCE_JUDGE_ROUTE_PATTERN",
    "DEEPSEEK_MODEL_ID_PATTERN",
    "OPENAI_MODEL_ID_PATTERN",
    "OPENROUTER_JUDGE_ROUTE_PATTERN",
    "SELF_HOSTED_ALIAS_PATTERN",
    "SELF_HOSTED_JUDGE_ROUTE_PATTERN",
    "is_claude_judge_model",
    "is_codex_judge_model",
    "is_google_model_id",
    "is_cheaperinference_model_id",
    "is_cheaperinference_judge_route",
    "is_deepseek_model_id",
    "is_openai_model_id",
    "is_openrouter_judge_route",
    "is_self_hosted_alias",
    "is_self_hosted_judge_route",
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

#: The same alias behind LiteLLM's OpenAI-compatible route, as a judge value.
SELF_HOSTED_JUDGE_ROUTE_PATTERN = r"^openai/sh-[0-9a-f]{8}-[a-z0-9][a-z0-9.-]{0,60}$"

#: One bounded lowercase slug, the shape OpenAI's `/v1/models` returns
#: (``gpt-5.4``). Reaches Harbor as a single argv element, never a shell.
OPENAI_MODEL_ID_PATTERN = r"^[a-z0-9][a-z0-9.-]{0,64}$"

#: One bounded lowercase slug after Google strips its ``models/`` prefix
#: (``gemini-3.1-pro``).
GOOGLE_MODEL_ID_PATTERN = r"^[a-z0-9][a-z0-9.-]{0,64}$"
CHEAPERINFERENCE_MODEL_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,182}$"

#: One bounded lowercase slug (460). Shape matches OpenAI's own catalog since
#: DeepSeek's `/models` returns the same list shape (documented, unverified
#: live -- ticket 460's Q2).
DEEPSEEK_MODEL_ID_PATTERN = r"^[a-z0-9][a-z0-9.-]{0,64}$"

#: CheaperInference has no litellm-native provider prefix (425, proved live):
#: the judge route wraps the exact harbor model name in ``openai/``.
CHEAPERINFERENCE_JUDGE_ROUTE_PATTERN = (
    r"^openai/cheaperinference/[A-Za-z0-9][A-Za-z0-9._:/-]{0,182}$"
)

_CODEX_JUDGE_MODEL = re.compile(CODEX_JUDGE_MODEL_PATTERN)
_CLAUDE_JUDGE_MODEL = re.compile(CLAUDE_JUDGE_MODEL_PATTERN)
_OPENROUTER_JUDGE_ROUTE = re.compile(OPENROUTER_JUDGE_ROUTE_PATTERN)
_SELF_HOSTED_ALIAS = re.compile(SELF_HOSTED_ALIAS_PATTERN)
_SELF_HOSTED_JUDGE_ROUTE = re.compile(SELF_HOSTED_JUDGE_ROUTE_PATTERN)
_OPENAI_MODEL_ID = re.compile(OPENAI_MODEL_ID_PATTERN)
_GOOGLE_MODEL_ID = re.compile(GOOGLE_MODEL_ID_PATTERN)
_CHEAPERINFERENCE_MODEL_ID = re.compile(CHEAPERINFERENCE_MODEL_ID_PATTERN)
_CHEAPERINFERENCE_JUDGE_ROUTE = re.compile(CHEAPERINFERENCE_JUDGE_ROUTE_PATTERN)
_DEEPSEEK_MODEL_ID = re.compile(DEEPSEEK_MODEL_ID_PATTERN)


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


def is_self_hosted_alias(value: str) -> bool:
    """Shape only, equal to the exported pattern the DB CHECK and the TS mirror
    carry: a derived alias may legitimately contain ``sk-`` (``task-router-7b``)."""
    return bool(_SELF_HOSTED_ALIAS.fullmatch(value))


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


def is_cheaperinference_model_id(value: str) -> bool:
    """Admissible model id from CheaperInference's reviewed live catalog."""
    return bool(_CHEAPERINFERENCE_MODEL_ID.fullmatch(value)) and "sk-" not in value


def is_cheaperinference_judge_route(value: str) -> bool:
    """CheaperInference LLM-judge route by reviewed shape (425): the
    litellm-native ``openai/`` wrapper around the exact harbor model name."""
    return bool(_CHEAPERINFERENCE_JUDGE_ROUTE.fullmatch(value)) and "sk-" not in value


def is_deepseek_model_id(value: str) -> bool:
    """Admissible model id from DeepSeek's live `/models` catalog (460)."""
    return bool(_DEEPSEEK_MODEL_ID.fullmatch(value)) and "sk-" not in value

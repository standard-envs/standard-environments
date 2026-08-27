"""Reviewed value shapes for model surfaces whose catalogs cannot be frozen.

Lives below the provider table so a row can reference a shape without a cycle.
"""

from __future__ import annotations

import re

__all__ = [
    "CODEX_JUDGE_MODEL_PATTERN",
    "OPENROUTER_JUDGE_ROUTE_PATTERN",
    "is_codex_judge_model",
    "is_openrouter_judge_route",
]

#: One bounded lowercase slug, the shape the account catalog returns
#: (``gpt-5.6-sol``). The value reaches ``codex exec -m`` as a single argv
#: element, never a shell.
CODEX_JUDGE_MODEL_PATTERN = r"^[a-z0-9][a-z0-9.-]{0,48}$"

#: Exactly two lowercase path segments after the provider prefix. Only the
#: ``openrouter/`` prefix is admitted, never arbitrary litellm routes.
OPENROUTER_JUDGE_ROUTE_PATTERN = (
    r"^openrouter/[a-z0-9][a-z0-9._-]{0,48}/[a-z0-9][a-z0-9._:-]{0,48}$"
)

_CODEX_JUDGE_MODEL = re.compile(CODEX_JUDGE_MODEL_PATTERN)
_OPENROUTER_JUDGE_ROUTE = re.compile(OPENROUTER_JUDGE_ROUTE_PATTERN)


def is_codex_judge_model(value: str) -> bool:
    """Admissible codex judge model by reviewed shape. ``fullmatch``: Python's
    ``$`` admits a trailing newline the DB CHECK refuses (Devin, PR 101)."""
    return bool(_CODEX_JUDGE_MODEL.fullmatch(value)) and "sk-" not in value


def is_openrouter_judge_route(value: str) -> bool:
    """OpenRouter LLM-judge route by reviewed shape. ``fullmatch`` for DB
    CHECK parity on trailing newlines (see ``is_codex_judge_model``)."""
    return bool(_OPENROUTER_JUDGE_ROUTE.fullmatch(value)) and "sk-" not in value

"""Compaction: an agent is told to compact at one fraction of its run's context
window, through templates its registry row names (2026-10-06)."""

from __future__ import annotations

from collections.abc import Mapping
from math import floor
from string import Formatter
from typing import Any

__all__ = [
    "COMPACT_FRACTION",
    "compaction_values",
    "fill_compaction",
    "names_compaction_blank",
]

#: The share of a model's context window at which an agent is told to compact.
COMPACT_FRACTION = 0.9


def compaction_values(context_length: int) -> dict[str, int | float]:
    """The blanks a template may name, computed from a run's context length."""
    compact_at = floor(COMPACT_FRACTION * context_length)
    return {
        "context_length": context_length,
        "compact_at": compact_at,
        "compact_reserve": context_length - compact_at,
        "compact_fraction": COMPACT_FRACTION,
    }


_BLANKS = frozenset(compaction_values(0))


def _named(template: Any) -> set[str]:
    """Every blank a template names, through nested mappings and lists, keys too."""
    if isinstance(template, str):
        return {name for _, name, _, _ in Formatter().parse(template) if name}
    named: set[str] = set()
    if isinstance(template, Mapping):
        for key, item in template.items():
            named |= _named(key) | _named(item)
    elif isinstance(template, list):
        for item in template:
            named |= _named(item)
    return named


def names_compaction_blank(template: Any) -> bool:
    """Whether a template names a compaction blank anywhere inside it."""
    return bool(_named(template) & _BLANKS)


def fill_compaction(
    templates: Mapping[str, Any], context_length: int | None, **values: str
) -> dict[str, Any]:
    """Fill a row's templates from *values* and the run's context length. An entry
    naming a compaction blank is left out with no length; a lone blank is its number."""
    numbers = compaction_values(context_length) if context_length is not None else {}
    known = {**values, **numbers}

    def fill(node: Any) -> Any:
        """One template node with every blank it names filled in."""
        if isinstance(node, str):
            lone = node[1:-1] if node.startswith("{") and node.endswith("}") else ""
            return numbers[lone] if lone in numbers else node.format_map(known)
        if isinstance(node, Mapping):
            return {fill(key): fill(item) for key, item in node.items()}
        if isinstance(node, list):
            return [fill(item) for item in node]
        return node

    return {
        fill(name): fill(item)
        for name, item in templates.items()
        if context_length is not None or not names_compaction_blank(item)
    }

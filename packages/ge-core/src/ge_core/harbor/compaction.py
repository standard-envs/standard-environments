"""Compaction: an agent is told to compact at one fraction of its run's context
window, through the setting its registry row names (2026-10-06)."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from math import ceil, floor
from string import Formatter
from typing import Any

__all__ = ["COMPACT_FRACTION", "CompactionSetting", "compaction_values"]

#: The share of a model's context window at which an agent is told to compact.
COMPACT_FRACTION = 0.9

#: Blanks a setting may name beside the compaction values, filled as a channel's are.
_ROUTE_BLANKS = frozenset({"base_url", "gateway_model"})


def compaction_values(
    context_length: int, *, reserve: int = 0, ratio: float = 1.0
) -> dict[str, int | float]:
    """The blanks a template may name, computed from a run's context length and
    the agent's own trigger arithmetic (its reserve and ratio)."""
    compact_at = floor(COMPACT_FRACTION * context_length)
    return {
        "context_length": context_length,
        "compact_at": compact_at,
        "compact_reserve": context_length - compact_at,
        "compact_fraction": COMPACT_FRACTION,
        # The window to tell an agent whose own rule fires below what it is told.
        "compact_window": max(compact_at + reserve, ceil(compact_at / ratio)),
    }


_BLANKS = frozenset(compaction_values(0))


def _named(template: Any) -> set[str]:
    """Every blank a template names, through nested mappings and lists, keys too."""
    if isinstance(template, str):
        return {name for _, name, _, _ in Formatter().parse(template) if name}
    if isinstance(template, Mapping):
        return set().union(*(_named(k) | _named(v) for k, v in template.items()))
    if isinstance(template, list):
        return set().union(*map(_named, template))
    return set()


def _fill(
    node: Any, numbers: Mapping[str, int | float], known: Mapping[str, Any]
) -> Any:
    """One template node filled in; a string that is one lone blank is its number."""
    if isinstance(node, str):
        lone = node[1:-1] if node.startswith("{") and node.endswith("}") else ""
        return numbers[lone] if lone in numbers else node.format_map(known)
    if isinstance(node, Mapping):
        return {
            _fill(key, numbers, known): _fill(item, numbers, known)
            for key, item in node.items()
        }
    if isinstance(node, list):
        return [_fill(item, numbers, known) for item in node]
    return node


@dataclass(frozen=True)
class CompactionSetting:
    """How one agent is told to compact: templates for its own variables and
    arguments, and its own trigger arithmetic as numbers."""

    #: Variables for this agent's entry; each value is a template.
    env: Mapping[str, str] = field(default_factory=dict)
    #: Harbor `agents[].kwargs` for this agent's entry; templates, nested allowed.
    kwargs: Mapping[str, Any] = field(default_factory=dict)
    #: Tokens the agent keeps free below the window it is told before it compacts.
    reserve: int = 0
    #: The share of the told window at which the agent also compacts; 1 for none.
    ratio: float = 1.0

    def __post_init__(self) -> None:
        """Refuse a setting that sends nothing, has impossible numbers, or names
        a blank the launch does not fill."""
        object.__setattr__(self, "env", dict(self.env))
        object.__setattr__(self, "kwargs", json.loads(json.dumps(dict(self.kwargs))))
        if not self.env and not self.kwargs:
            raise ValueError("compaction setting must name an env or a kwarg")
        if self.reserve < 0 or not 0 < self.ratio <= 1:
            raise ValueError("compaction reserve and ratio are out of range")
        unknown = _named([self.env, self.kwargs]) - _BLANKS - _ROUTE_BLANKS
        if unknown:
            raise ValueError(f"compaction setting names unknown blanks: {unknown}")

    def __hash__(self) -> int:
        """Hash by content, as `GatewayChannel` does, since the fields are mappings."""
        return hash(json.dumps(self.as_mapping(), sort_keys=True))

    def filled(
        self, context_length: int, **values: str
    ) -> tuple[dict[str, str], dict[str, Any]]:
        """This agent's env and kwargs for a run with that context length; kwargs
        keep numbers, env values are text."""
        numbers = compaction_values(
            context_length, reserve=self.reserve, ratio=self.ratio
        )
        known = {**values, **numbers}
        env = {
            name: str(_fill(item, numbers, known)) for name, item in self.env.items()
        }
        return env, _fill(self.kwargs, numbers, known)

    def as_mapping(self) -> dict[str, Any]:
        """The setting as the job config freezes it."""
        return {
            "env": dict(self.env),
            "kwargs": dict(self.kwargs),
            "reserve": self.reserve,
            "ratio": self.ratio,
        }

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> CompactionSetting:
        """Read a frozen setting back; a wrong shape raises ValueError."""
        env = value.get("env") or {}
        kwargs = value.get("kwargs") or {}
        if not isinstance(env, Mapping) or not isinstance(kwargs, Mapping):
            raise ValueError("compaction setting env and kwargs must be mappings")
        return cls(
            env={str(name): str(item) for name, item in env.items()},
            kwargs=dict(kwargs),
            reserve=int(value.get("reserve", 0)),
            ratio=float(value.get("ratio", 1.0)),
        )

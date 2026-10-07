"""Compaction: an agent is told to compact at one fraction of its run's context
window, through the setting its registry row names (2026-10-06)."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from math import floor
from string import Formatter
from typing import Any

__all__ = ["COMPACT_FRACTION", "CompactionSetting", "compaction_values"]

#: The share of a model's context window at which an agent is told to compact.
COMPACT_FRACTION = 0.9

#: Blanks a setting may name beside the compaction values, filled as a channel's are.
_ROUTE_BLANKS = frozenset({"base_url", "gateway_model"})


def compaction_values(
    context_length: int, *, reserve: int = 0, assumed_window: int | None = None
) -> dict[str, int | float]:
    """The blanks a template may name, computed from a run's context length and
    the agent's own numbers; no value here is a context size the agent is told."""
    compact_at = floor(COMPACT_FRACTION * context_length)
    values: dict[str, int | float] = {
        "compact_at": compact_at,
        # For a setting the agent triggers a fixed `reserve` below.
        "compact_window": compact_at + reserve,
    }
    if assumed_window is not None:
        # For a setting measured against the window the agent assumes by itself.
        values["compact_share"] = compact_at / assumed_window
        values["compact_percent"] = 100 * compact_at // assumed_window
        values["compact_free"] = assumed_window - compact_at
    return values


#: Blanks that need the row's `assumed_window`, and every blank a setting may name.
_ASSUMED_BLANKS = frozenset({"compact_share", "compact_percent", "compact_free"})
_BLANKS = frozenset({"compact_at", "compact_window"}) | _ASSUMED_BLANKS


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


def _whole(value: Any) -> int | None:
    """A frozen optional number read back as an int, None kept."""
    return None if value is None else int(value)


@dataclass(frozen=True)
class CompactionSetting:
    """How one agent is told to compact: templates for its own variables and
    arguments, and its own trigger arithmetic as numbers."""

    #: Variables for this agent's entry; each value is a template.
    env: Mapping[str, str] = field(default_factory=dict)
    #: Harbor `agents[].kwargs` for this agent's entry; templates, nested allowed.
    kwargs: Mapping[str, Any] = field(default_factory=dict)
    #: Tokens the agent keeps free below its compaction setting before it compacts.
    reserve: int = 0
    #: The window the agent assumes for a model it does not know; never sent.
    assumed_window: int | None = None
    #: The context lengths this setting lands on 90% for; outside them nothing is sent.
    least_context: int = 0
    most_context: int | None = None

    def __post_init__(self) -> None:
        """Refuse a setting that sends nothing, has impossible numbers, or names
        a blank the launch does not fill."""
        object.__setattr__(self, "env", dict(self.env))
        object.__setattr__(self, "kwargs", json.loads(json.dumps(dict(self.kwargs))))
        if not self.env and not self.kwargs:
            raise ValueError("compaction setting must name an env or a kwarg")
        if self.reserve < 0 or (
            self.assumed_window is not None and self.assumed_window < 1
        ):
            raise ValueError("compaction reserve and assumed window are out of range")
        named = _named([self.env, self.kwargs])
        unknown = named - _BLANKS - _ROUTE_BLANKS
        if unknown:
            raise ValueError(f"compaction setting names unknown blanks: {unknown}")
        if named & _ASSUMED_BLANKS and self.assumed_window is None:
            raise ValueError("compaction setting needs the agent's assumed window")

    def lands(self, context_length: int) -> bool:
        """Whether this setting makes the agent compact at 90% of that context
        length; outside the row's stated range it cannot, and nothing is sent."""
        return self.least_context <= context_length and (
            self.most_context is None or context_length <= self.most_context
        )

    def __hash__(self) -> int:
        """Hash by content, as `GatewayChannel` does, since the fields are mappings."""
        return hash(json.dumps(self.as_mapping(), sort_keys=True))

    def filled(
        self, context_length: int, **values: str
    ) -> tuple[dict[str, str], dict[str, Any]]:
        """This agent's env and kwargs for a run with that context length; kwargs
        keep numbers, env values are text."""
        numbers = compaction_values(
            context_length, reserve=self.reserve, assumed_window=self.assumed_window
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
            "assumed_window": self.assumed_window,
            "least_context": self.least_context,
            "most_context": self.most_context,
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
            assumed_window=_whole(value.get("assumed_window")),
            least_context=int(value.get("least_context", 0)),
            most_context=_whole(value.get("most_context")),
        )

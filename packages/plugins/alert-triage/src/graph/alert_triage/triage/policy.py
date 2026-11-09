"""The complexity policy as data, and the routing that reads it."""

import tomllib
from dataclasses import dataclass
from pathlib import Path

from .decision import TriageDecision


@dataclass(frozen=True)
class Level:
    """One row of the complexity scale."""

    name: str
    actor: str
    needs_you: bool
    signals: tuple[str, ...]


@dataclass(frozen=True)
class Floor:
    """A path prefix that raises the level to at least `level`."""

    path_prefix: str
    level: str


@dataclass(frozen=True)
class Policy:
    """The complexity scale and its floors, in level order."""

    levels: dict[str, Level]
    floors: tuple[Floor, ...]


@dataclass(frozen=True)
class Route:
    """The level and actor code settled on, and why."""

    level: str
    actor: str
    needs_you: bool
    why: str


def parse_policy(text: str) -> Policy:
    """Parse complexity.toml text into a Policy."""
    raw = tomllib.loads(text)
    levels = {
        key: Level(row["name"], row["actor"], bool(row.get("needs_you")), tuple(row["signals"]))
        for key, row in sorted(raw["levels"].items())
    }
    floors = tuple(Floor(row["path_prefix"], row["level"]) for row in raw.get("floors", []))
    return Policy(levels, floors)


def load_policy(path: Path) -> Policy:
    """Read and parse a complexity.toml file."""
    return parse_policy(path.read_text())


def route(decision: TriageDecision, policy: Policy) -> Route:
    """Pick the actor: no change unless the alert is real, else its level raised by any floor."""
    order = list(policy.levels)
    if decision.verdict != "real":
        lowest = policy.levels[order[0]]
        return Route(order[0], lowest.actor, lowest.needs_you, f"verdict {decision.verdict}: no change")
    level: str = decision.level
    why = f"triage placed it at {decision.level}"
    for floor in policy.floors:
        hit = next((p for p in decision.affected if p.startswith(floor.path_prefix)), None)
        if hit and order.index(floor.level) > order.index(level):
            level, why = (
                floor.level,
                f"{hit} is under {floor.path_prefix}, which sets {floor.level}",
            )
    row = policy.levels[level]
    if row.actor == "label":  # a real alert always gets a fix, so it never stays where nothing changes
        level = next(name for name in order if policy.levels[name].actor != "label")
        row, why = policy.levels[level], f"verdict real at {decision.level}, so raised to {level}"
    return Route(level, row.actor, row.needs_you, why)

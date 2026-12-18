"""Team Harness data shared by the publisher, importer and trial readers."""

from __future__ import annotations

import hashlib
import itertools
import json
import math
import re
import tomllib
from collections.abc import Iterator
from pathlib import Path, PurePosixPath
from typing import Any

from pydantic import BaseModel, Field, PositiveInt

TEAM_HARNESS = "team-harness"
SEAT_PATH = re.compile(r"agent/([A-Za-z0-9][A-Za-z0-9_.-]*)/trajectory\.json")


def workflow(task: bytes) -> dict[str, Any]:
    """Read the frozen team declaration from a task file."""
    metadata = tomllib.loads(task.decode("utf-8")).get("metadata")
    team = metadata.get("team") if isinstance(metadata, dict) else None
    return team if isinstance(team, dict) else {}


def linked_path(root: Path, relative: str) -> bool:
    """Match the repository walk, which never descends into a directory link."""
    current = root
    for part in Path(relative).parts:
        current = current / part
        if current.is_symlink():
            return True
    return False


def plugin_sources(task: bytes) -> tuple[str, ...]:
    """Return declared plugin trees outside Harbor's standard folders."""
    try:
        plugins = workflow(task).get("plugins")
    except (UnicodeDecodeError, tomllib.TOMLDecodeError):
        return ()
    if not isinstance(plugins, list):
        return ()
    sources: set[str] = set()
    for plugin in plugins:
        source = plugin.get("source") if isinstance(plugin, dict) else None
        if not isinstance(source, str):
            continue
        path = PurePosixPath(source)
        if (
            path.parts[:1] == ("team",)
            and len(path.parts) > 1
            and ".." not in path.parts
            and "\\" not in source
            and ":" not in source
            and "\x00" not in source
        ):
            sources.add(path.as_posix())
    return tuple(sorted(sources))


class Axis(BaseModel, extra="forbid"):
    """One choice shared by all seats on this grid axis."""

    seats: list[str] = Field(min_length=1)
    choices: list[str] = Field(min_length=1)


class Profile(BaseModel, extra="forbid"):
    """Reuse a CLI and command with optional model and effort changes."""

    source: str
    model: str | None = None
    reasoning: str | None = None


class LineupChoices(BaseModel, extra="forbid"):
    """A union of explicit configurations and a product of linked seat choices."""

    authored: bool | None = None
    profiles: dict[str, Profile] = Field(default_factory=dict)
    uniform: list[str] = Field(default_factory=list)
    mixed: list[dict[str, str]] = Field(default_factory=list)
    axes: list[Axis] = Field(default_factory=list)


class Experiment(LineupChoices):
    """Apply the trial settings to one task's lineup choices."""

    rounds: PositiveInt = 1
    concurrency: PositiveInt = 1

    def explicit(self, seats: set[str]) -> Iterator[dict[str, str]]:
        """Yield the selections outside the Cartesian grid in authored order."""
        if self.authored or (
            self.authored is None and not (self.uniform or self.mixed or self.axes)
        ):
            yield {}
        for choice in self.uniform:
            yield dict.fromkeys(seats, choice)
        yield from self.mixed


_RUNTIME = ("cli", "model", "reasoning", "command", "image", "dockerfile")
_PUBLIC = ("name", "role", "start", "cli", "model", "reasoning")


def _runtime(member: dict[str, Any]) -> dict[str, Any]:
    """Copy only fields that vary when a seat changes profile."""
    return {k: member[k] for k in _RUNTIME if k in member}


def command_inputs(member: dict[str, Any]) -> tuple[bool, bool]:
    """Return the direct model and reasoning inputs of a seat's command template."""
    if member["cli"] == "script":
        return False, False
    command = member.get("command")
    if not isinstance(command, str) or not command:
        return True, False
    return "{model}" in command, "{reasoning}" in command


def _profile_key(runtime: dict[str, Any]) -> str:
    """Count only bound inputs, including reasoning embedded in a model name."""
    model, reasoning = command_inputs(runtime)
    bound = runtime.copy()
    if not model:
        bound.pop("model", None)
    elif isinstance(value := bound.get("model"), str) and "{reasoning}" in value:
        bound["model"] = value.replace("{reasoning}", runtime.get("reasoning") or "")
    if not reasoning:
        bound.pop("reasoning", None)
    return json.dumps(bound, sort_keys=True, allow_nan=False)


def _public(member: dict[str, Any]) -> dict[str, Any]:
    """Keep commands, prompts and environment variables out of the preview."""
    return {k: member[k] for k in _PUBLIC if k in member}


def _profiles(
    members: list[dict[str, Any]], plan: Experiment
) -> dict[str, dict[str, Any]]:
    """Validate the roster and resolve named profiles against the original seats."""
    if (
        not isinstance(members, list)
        or not members
        or not all(
            isinstance(m, dict)
            and all(isinstance(m.get(k), str) and m[k] for k in ("name", "cli"))
            for m in members
        )
    ):
        raise ValueError("expected named metadata.team.members with a CLI")
    names = {m["name"] for m in members}
    if len(names) != len(members):
        raise ValueError("team member names must be unique")
    profiles = {m["name"]: _runtime(m) for m in members if m["cli"] != "script"}
    seats = set(profiles)
    for label, profile in plan.profiles.items():
        if label in names or profile.source not in seats:
            raise ValueError(
                f"profile {label!r} must have a new name and reference an agent seat"
            )
        profiles[label] = {
            **profiles[profile.source],
            **profile.model_dump(exclude={"source"}, exclude_none=True),
        }
    return profiles


class LineupPlan:
    """Count the union of explicit choices and a grid without expanding the grid."""

    def __init__(self, team: dict[str, Any], plan: Experiment) -> None:
        """Collapse identical runtimes before multiplying independent axes."""
        self.team = team
        members = team.get("members") or []
        self.profiles = _profiles(members, plan)
        seats = {m["name"] for m in members if m["cli"] != "script"}
        self.seats = sorted(seats)
        canonical: dict[str, str] = {}
        aliases = {}
        for name, runtime in self.profiles.items():
            key = _profile_key(runtime)
            aliases[name] = canonical.setdefault(key, name)

        def choice(name: str) -> str:
            """Look up a runtime before any output is emitted."""
            if name not in aliases:
                raise ValueError(f"unknown profile: {name!r}")
            return aliases[name]

        self.base = {seat: choice(seat) for seat in self.seats}
        self.axes: list[tuple[list[str], tuple[str, ...]]] = []
        fixed = seats.copy()
        for axis in sorted(plan.axes, key=lambda a: sorted(a.seats)):
            for seat in axis.seats:
                if seat not in fixed:
                    raise ValueError(
                        f"unknown, scripted or repeated grid seat: {seat!r}"
                    )
                fixed.remove(seat)
            self.axes.append(
                (axis.seats, tuple(dict.fromkeys(map(choice, axis.choices))))
            )

        self.count = (
            math.prod(len(options) for _, options in self.axes) if self.axes else 0
        )
        self.explicit: dict[tuple[str, ...], None] = {}
        for overrides in plan.explicit(seats):
            if unknown := overrides.keys() - seats:
                raise ValueError(f"unknown or scripted seats: {sorted(unknown)}")
            row = self.base | {k: choice(v) for k, v in overrides.items()}
            identity = tuple(row.values())
            if identity in self.explicit:
                continue
            self.explicit[identity] = None
            in_grid = (
                self.axes
                and all(row[s] == self.base[s] for s in fixed)
                and all(
                    row[group[0]] in options
                    and all(row[s] == row[group[0]] for s in group)
                    for group, options in self.axes
                )
            )
            if not in_grid:
                self.count += 1
        if not self.count:
            raise ValueError("the experiment must select at least one lineup")

    def assignments(self) -> Iterator[dict[str, str]]:
        """Only explicit targets can overlap the normalized grid."""
        for row in self.explicit:
            yield dict(zip(self.seats, row, strict=True))
        if self.axes:
            for values in itertools.product(*(options for _, options in self.axes)):
                assigned = self.base.copy()
                for (group, _), value in zip(self.axes, values, strict=True):
                    assigned.update(dict.fromkeys(group, value))
                if tuple(assigned.values()) not in self.explicit:
                    yield assigned

    def targets(self) -> Iterator[tuple[str, dict[str, Any]]]:
        """Produce one full roster at a time with the existing stable digest."""
        for assignment in self.assignments():
            resolved = []
            for member in self.team["members"]:
                name = member["name"]
                if name in assignment and assignment[name] != self.base[name]:
                    member = {
                        **{k: v for k, v in member.items() if k not in _RUNTIME},
                        **self.profiles[assignment[name]],
                    }
                resolved.append(member)
            identity = {m["name"]: _runtime(m) for m in resolved}
            raw = json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()
            yield (
                "sha256:" + hashlib.sha256(raw).hexdigest(),
                {**self.team, "members": resolved},
            )


def lineups(
    team: dict[str, Any], plan: Experiment
) -> Iterator[tuple[str, dict[str, Any]]]:
    """Iterate distinct effective rosters in experiment order."""
    yield from LineupPlan(team, plan).targets()


def preview(task: bytes, experiment: bytes, *, summary: bool = False) -> Iterator[str]:
    """Stream one JSON document. A summary never enters the product."""
    team = workflow(task)
    plan = Experiment.model_validate(tomllib.loads(experiment.decode()))
    grid = LineupPlan(team, plan)
    for member in team["members"]:
        json.dumps([_runtime(member), _public(member)], allow_nan=False)
    counts = {
        "lineups": grid.count,
        "rounds": plan.rounds,
        "concurrency": plan.concurrency,
        "trials": grid.count * plan.rounds,
    }
    if summary:
        yield json.dumps(counts)
        return
    yield json.dumps(counts)[:-1] + ', "targets": ['
    for index, (digest, effective) in enumerate(grid.targets()):
        target = {
            "digest": digest,
            "members": [_public(m) for m in effective["members"]],
        }
        yield ("," if index else "") + json.dumps(target)
    yield "]}"

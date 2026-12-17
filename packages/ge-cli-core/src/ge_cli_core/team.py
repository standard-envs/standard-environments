"""Team Harness data shared by the publisher, importer and trial readers."""

from __future__ import annotations

import hashlib
import itertools
import json
import re
import tomllib
from collections.abc import Iterator
from pathlib import Path, PurePosixPath
from typing import Any

from pydantic import BaseModel, Field, PositiveInt

TEAM_HARNESS = "team-harness"
SEAT_PATH = re.compile(r"agent/([A-Za-z0-9][A-Za-z0-9_.-]*)/trajectory\.json")


def _workflow(task: bytes) -> dict[str, Any]:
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
        plugins = _workflow(task).get("plugins")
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


class Experiment(BaseModel, extra="forbid"):
    """A union of explicit configurations and a product of linked seat choices."""

    rounds: PositiveInt = 1
    concurrency: PositiveInt = 1
    authored: bool | None = None
    profiles: dict[str, Profile] = Field(default_factory=dict)
    uniform: list[str] = Field(default_factory=list)
    mixed: list[dict[str, str]] = Field(default_factory=list)
    axes: list[Axis] = Field(default_factory=list)

    def assignments(self, seats: set[str]) -> Iterator[dict[str, str]]:
        """Yield sparse overrides in stable order."""
        if self.authored or (
            self.authored is None and not (self.uniform or self.mixed or self.axes)
        ):
            yield {}
        for choice in self.uniform:
            yield dict.fromkeys(seats, choice)
        yield from self.mixed
        if not self.axes:
            return
        axes = sorted(self.axes, key=lambda axis: sorted(axis.seats))
        names = [name for axis in axes for name in axis.seats]
        if len(names) != len(set(names)):
            raise ValueError("a seat can appear only once across grid axes")
        for choices in itertools.product(
            *(dict.fromkeys(axis.choices) for axis in axes)
        ):
            yield {
                name: choice
                for axis, choice in zip(axes, choices, strict=True)
                for name in axis.seats
            }


_RUNTIME = ("cli", "model", "reasoning", "command", "image", "dockerfile")


def lineups(
    team: dict[str, Any], plan: Experiment
) -> Iterator[tuple[str, dict[str, Any]]]:
    """Deduplicate by the effective runtime of every named seat."""
    members = team.get("members") or []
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
    profiles = {
        m["name"]: {k: m[k] for k in _RUNTIME if k in m}
        for m in members
        if m["cli"] != "script"
    }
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
    seen: set[str] = set()
    for overrides in plan.assignments(seats):
        if unknown := overrides.keys() - seats:
            raise ValueError(f"unknown or scripted seats: {sorted(unknown)}")
        if missing := set(overrides.values()) - profiles.keys():
            raise ValueError(f"unknown profiles: {sorted(missing)}")
        resolved = []
        for member in members:
            name = member["name"]
            if name in overrides:
                member = {
                    **{k: v for k, v in member.items() if k not in _RUNTIME},
                    **profiles[overrides[name]],
                }
            resolved.append(member)
        identity = {m["name"]: {k: m[k] for k in _RUNTIME if k in m} for m in resolved}
        digest = hashlib.sha256(
            json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        if digest not in seen:
            seen.add(digest)
            yield "sha256:" + digest, {**team, "members": resolved}
    if not seen:
        raise ValueError("the experiment must select at least one lineup")


def preview(task: bytes, experiment: bytes) -> dict[str, Any]:
    """List public fields only. Keep prompts, commands and env local."""
    team = _workflow(task)
    plan = Experiment.model_validate(tomllib.loads(experiment.decode()))
    targets = [
        {
            "digest": digest,
            "members": [
                {
                    k: m[k]
                    for k in ("name", "role", "start", "cli", "model", "reasoning")
                    if k in m
                }
                for m in effective["members"]
            ],
        }
        for digest, effective in lineups(team, plan)
    ]
    return {
        "targets": targets,
        "rounds": plan.rounds,
        "concurrency": plan.concurrency,
        "trials": len(targets) * plan.rounds,
    }

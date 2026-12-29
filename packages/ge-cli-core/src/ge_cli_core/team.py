"""Team Harness data shared by the publisher, importer and trial readers."""

from __future__ import annotations

import hashlib
import itertools
import json
import math
import re
import tomllib
from collections import Counter
from collections.abc import Iterator, Mapping
from pathlib import PurePosixPath
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, Field, FiniteFloat, PositiveInt, field_validator

from ge_cli_core.harbor.safe_read import linked_path as linked_path
from ge_cli_core.models.job_env import refused_job_env_selector_names
from ge_cli_core.models.model_shapes import (
    SELF_HOSTED_MODEL_PREFIX,
    is_self_hosted_alias,
)
from ge_cli_core.task_layout import STEPS_DIR, is_step_name

TEAM_HARNESS = "team-harness"
SEAT_PATH = re.compile(r"agent/([A-Za-z0-9][A-Za-z0-9_.-]*)/trajectory\.json")


def is_seat_trace(path: str) -> bool:
    """Whether *path* names a seat's trace, of a whole trial or of one of its steps."""
    if path.startswith(f"{STEPS_DIR}/"):
        step, _, path = path.removeprefix(f"{STEPS_DIR}/").partition("/")
        if not is_step_name(step):
            return False
    return SEAT_PATH.fullmatch(path) is not None


def team_model_is_self_hosted(model: str) -> bool:
    """Recognize an endpoint namespace or alias inside a provider or judge route."""
    parts = model.split("/")
    return SELF_HOSTED_MODEL_PREFIX in parts[:-1] or is_self_hosted_alias(parts[-1])


def workflow(task: bytes) -> dict[str, Any]:
    """Read the frozen team declaration from a task file."""
    metadata = tomllib.loads(task.decode("utf-8")).get("metadata")
    team = metadata.get("team") if isinstance(metadata, dict) else None
    return team if isinstance(team, dict) else {}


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


class ModelFields(BaseModel, extra="forbid"):
    """Model and reasoning inputs a command can inherit independently."""

    model: str | None = None
    reasoning: str | None = None

    def apply(self, member: dict[str, Any]) -> dict[str, Any]:
        """Keep the source runtime except for explicitly named inputs."""
        return {**member, **self.model_dump(exclude={"source"}, exclude_none=True)}


class Profile(ModelFields):
    """Reuse a CLI and command with optional model and effort changes."""

    source: str


class SeatOverride(BaseModel, extra="forbid"):
    """Change inputs on the named seat's own runtime with an optional saved key."""

    override: ModelFields
    credential_id: UUID | None = None

    @field_validator("override")
    @classmethod
    def selected(cls, fields: ModelFields) -> ModelFields:
        """An omitted field inherits, and resetting both removes the override."""
        if fields.model is None and fields.reasoning is None:
            raise ValueError("choose a model or reasoning effort")
        if fields.model == "" or fields.reasoning == "":
            raise ValueError("expected a nonempty model or reasoning effort")
        return fields


class SeatCredential(BaseModel, extra="forbid"):
    """Use a saved credential with the task's own runtime."""

    credential_id: UUID


class SeatTarget(BaseModel, extra="forbid"):
    """One catalog selection, including only references to credentials."""

    harness: str = Field(min_length=1)
    provider_model_id: str | None = None
    credential_id: UUID | None = None
    gateway: Literal["litellm"] | None = None
    options: dict[str, str | bool | int | FiniteFloat] = Field(default_factory=dict)
    compaction: bool | None = None

    def runtime(self) -> dict[str, Any]:
        """Replace the authored executable, model and reasoning together."""
        return {
            "cli": self.harness,
            "model": self.provider_model_id,
            "reasoning": self.options.get("reasoning_effort"),
        }


SeatChoice = SeatCredential | SeatTarget | SeatOverride


class SeatChoices(BaseModel, extra="forbid"):
    """One configuration per named seat. Omitted seats keep their defaults."""

    seats: dict[str, SeatChoice] = Field(default_factory=dict)


class LineupChoices(SeatChoices):
    """The CLI can also compare explicit configurations or linked groups."""

    authored: bool | None = None
    profiles: dict[str, Profile] = Field(default_factory=dict)
    uniform: list[str] = Field(default_factory=list)
    mixed: list[dict[str, str]] = Field(default_factory=list)
    axes: list[Axis] = Field(default_factory=list)


class TeamJudge(BaseModel, extra="forbid"):
    """A verifier selection shared by every lineup in an experiment."""

    env: dict[str, str]
    credential_id: UUID | None = None

    @field_validator("env")
    @classmethod
    def reviewed_selectors(cls, env: dict[str, str]) -> dict[str, str]:
        """Keep only the judge selectors admitted by the normal run contract."""
        if not env.get("REWARDKIT_JUDGE") or refused_job_env_selector_names(env):
            raise ValueError("Expected a supported judge and its selectors")
        return env


class Experiment(LineupChoices):
    """Apply the trial settings to one task's lineup choices."""

    rounds: PositiveInt = 1
    concurrency: PositiveInt = 1
    judge: TeamJudge | None = None

    def explicit(self) -> Iterator[str | dict[str, str]]:
        """Yield the selections outside the Cartesian grid in authored order."""
        if self.authored or (
            self.authored is None and not (self.uniform or self.mixed or self.axes)
        ):
            yield {}
        yield from self.uniform
        yield from self.mixed


_RUNTIME = ("cli", "model", "reasoning", "command", "image", "dockerfile")
_PUBLIC = ("name", "role", "labels", "start", "cli", "model", "reasoning")
# The CLIs that team-harness always starts headless, never on the task's own command
# (its `group/spec.py` NATIVE).
_HEADLESS = frozenset({"claude", "codex", "agy", "gemini", "script"})


def normalize_member_labels(raw: object, *, strict: bool = False) -> dict[str, str]:
    """Validate and trim a flat string-to-string member label map."""
    if not isinstance(raw, Mapping):
        if strict:
            raise ValueError("member labels must be a mapping of strings")
        return {}
    labels: dict[str, str] = {}
    for raw_key, raw_value in raw.items():
        if not isinstance(raw_key, str) or not isinstance(raw_value, str):
            if strict:
                raise ValueError("member labels keys and values must be strings")
            continue
        if "\x00" in raw_key or "\x00" in raw_value:
            if strict:
                raise ValueError("member labels may not contain NUL bytes")
            continue
        key, value = raw_key.strip(), raw_value.strip()
        if not key or not value:
            if strict:
                raise ValueError("member labels keys and values must be non-empty")
            continue
        if strict and key in labels:
            raise ValueError("duplicate member label key after trimming")
        labels[key] = value
    return labels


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


def used_reasoning(member: dict[str, Any]) -> str | None:
    """The effort a member runs with: none when its own command has no place for the
    one it names and its model's name does not end in it."""
    binds_model, binds_effort = command_inputs(member)
    model, effort = member.get("model") or "", member.get("reasoning")
    named = "{reasoning}" in model or model.endswith(f"-{effort}")
    if member.get("command") and not (binds_effort or (binds_model and named)):
        return None
    return effort


def planned_reasoning(member: dict[str, Any], choice: SeatChoice | None) -> str | None:
    """Keep an explicit effort for admission even when the command omits it."""
    if isinstance(choice, SeatOverride) and choice.override.reasoning is not None:
        return choice.override.reasoning
    return used_reasoning(member)


def admitted_model(model: str, ran: str) -> tuple[str, str | None]:
    """The model that *ran* as *model* writes it, provider prefix kept, and the level
    written after it; a name listed whole has none."""
    prefix, slash, name = model.rpartition("/")
    ran = ran.rpartition("/")[2]
    if not name.startswith(f"{ran}-"):
        return model, None
    return f"{prefix}{slash}{ran}", name.removeprefix(f"{ran}-")


def runs_own_command(member: dict[str, Any]) -> bool:
    """Whether a member's CLI starts on the command its task gives it."""
    return bool(member.get("command")) and member["cli"] not in _HEADLESS


def launched_reasoning(
    member: dict[str, Any], ran: str, passed: str | None, *, served: bool = False
) -> str | None:
    """The effort a member's CLI starts with on the model that *ran*: what Harbor
    *passed*, or what its own command passes, given the model's *served* name or not."""
    if not runs_own_command(member):
        return passed
    # Review finding (an admitted effort with no place hides the name's level) shown
    # invalid: a seat is admitted with `used_reasoning`, which drops that effort first.
    level = passed or used_reasoning(member) or admitted_model(member["model"], ran)[1]
    model = ran if served else member["model"]
    return used_reasoning({**member, "model": model, "reasoning": level})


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
        profiles[label] = profile.apply(profiles[profile.source])
    return profiles


_Row = str | frozenset[tuple[str, str]]


class _Grid:
    """Index linked groups once so overlap checks visit only changed seats."""

    def __init__(
        self,
        base: dict[str, str],
        axes: list[tuple[list[str], tuple[str, ...]]],
        fixed: set[str],
    ) -> None:
        """Record how many overrides each group needs to reach each option."""
        self.groups: dict[str, int] = {}
        self.needed: dict[tuple[int, str], int] = {}
        self.invalid: set[int] = set()
        self.uniform = Counter(base[s] for s in fixed)
        self.required = len(axes) + len(fixed)
        for index, (seats, options) in enumerate(axes):
            self.groups.update(dict.fromkeys(seats, index))
            counts = Counter(base[s] for s in seats)
            self.uniform.update(options)
            if not any(counts[v] == len(seats) for v in options):
                self.invalid.add(index)
            for v in options:
                self.needed[index, v] = len(seats) - counts[v]

    def contains(self, row: _Row) -> bool:
        """Changed groups must agree and cover every invalid group."""
        if isinstance(row, str):
            return self.uniform[row] == self.required
        choices: dict[int, str] = {}
        counts: Counter[int] = Counter()
        for seat, value in row:
            group = self.groups.get(seat)
            if group is None or choices.setdefault(group, value) != value:
                return False
            counts[group] += 1
        return self.invalid.issubset(choices.keys()) and all(
            self.needed.get((group, value)) == counts[group]
            for group, value in choices.items()
        )


def canonical_team_bytes(snapshot: dict[str, Any]) -> bytes:
    """Encode a team identity with stable key ordering and the original CLI escaping."""
    return json.dumps(snapshot, sort_keys=True, separators=(",", ":")).encode()


def team_digest(snapshot: dict[str, Any]) -> str:
    """Address a lineup or execution snapshot by its canonical JSON bytes."""
    return "sha256:" + hashlib.sha256(canonical_team_bytes(snapshot)).hexdigest()


class LineupPlan:
    """Count the union of explicit choices and a grid without expanding the grid."""

    def __init__(self, team: dict[str, Any], plan: Experiment) -> None:
        """Collapse identical runtimes before multiplying independent axes."""
        self.team = team
        members = team.get("members") or []
        self.profiles = _profiles(members, plan)
        seats = {m["name"] for m in members if m["cli"] != "script"}
        if unknown := plan.seats.keys() - seats:
            raise ValueError(f"unknown or scripted seats: {sorted(unknown)}")
        if plan.seats and (plan.axes or plan.mixed or plan.uniform or plan.profiles):
            raise ValueError("use seat selections or a profile experiment separately")
        # A cohort rebuild drops named keys and catalog compaction from this base.
        fields = {
            name: pick.override
            for name, pick in plan.seats.items()
            if isinstance(pick, SeatOverride)
        }
        if fields:
            self.team = {
                **team,
                "members": [
                    change.apply(member)
                    if (change := fields.get(member["name"]))
                    else member
                    for member in members
                ],
            }
        self.bindings = plan.model_dump(
            mode="json", include={"seats"}, exclude_defaults=True, exclude_none=True
        ).get("seats", {})
        self.overrides = {
            name: target
            for name, target in plan.seats.items()
            if isinstance(target, SeatTarget)
        }
        self.seats = sorted(seats)
        canonical: dict[str, str] = {}
        #: Each runtime label's canonical label once identical runtimes collapse.
        self.aliases: dict[str, str] = {}
        compare = plan.axes or plan.uniform or plan.mixed
        for name, runtime in self.profiles.items():
            self.aliases[name] = (
                canonical.setdefault(_profile_key(runtime), name) if compare else name
            )

        def choice(name: str) -> str:
            """Look up a runtime before any output is emitted."""
            if name not in self.aliases:
                raise ValueError(f"unknown profile: {name!r}")
            return self.aliases[name]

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
        self.base_counts = Counter(self.base.values())
        grid = _Grid(self.base, self.axes, fixed) if self.axes else None
        self.explicit: dict[_Row, None] = {}
        for overrides in plan.explicit():
            if isinstance(overrides, str):
                identity: _Row = choice(overrides)
            else:
                if unknown := overrides.keys() - seats:
                    raise ValueError(f"unknown or scripted seats: {sorted(unknown)}")
                identity = self._identity({k: choice(v) for k, v in overrides.items()})
            if identity in self.explicit:
                continue
            self.explicit[identity] = None
            if not grid or not grid.contains(identity):
                self.count += 1
        if not self.count:
            raise ValueError("the experiment must select at least one lineup")

    def _identity(self, row: dict[str, str]) -> _Row:
        """Use one profile for a uniform lineup or just the changed seats."""
        changes = frozenset((s, v) for s, v in row.items() if self.base[s] != v)
        if not changes:
            return (
                next(iter(self.base_counts)) if len(self.base_counts) == 1 else changes
            )
        value = next(iter(changes))[1]
        if self.base_counts[value] + len(changes) == len(self.base) and all(
            v == value for _, v in changes
        ):
            return value
        return changes

    def assignments(self) -> Iterator[dict[str, str]]:
        """Only explicit targets can overlap the normalized grid."""
        for row in self.explicit:
            yield (
                dict.fromkeys(self.seats, row)
                if isinstance(row, str)
                else self.base | dict(row)
            )
        if self.axes:
            for values in itertools.product(*(options for _, options in self.axes)):
                assigned = self.base.copy()
                for (group, _), value in zip(self.axes, values, strict=True):
                    assigned.update(dict.fromkeys(group, value))
                if self._identity(assigned) not in self.explicit:
                    yield assigned

    def targets(self) -> Iterator[tuple[str, dict[str, Any]]]:
        """Produce one full roster at a time with the existing stable digest."""
        for assignment in self.assignments():
            resolved = []
            for member in self.team["members"]:
                name = member["name"]
                if target := self.overrides.get(name):
                    member = {
                        **{k: v for k, v in member.items() if k not in _RUNTIME},
                        **target.runtime(),
                    }
                elif name in assignment and assignment[name] != self.base[name]:
                    member = {
                        **{k: v for k, v in member.items() if k not in _RUNTIME},
                        **self.profiles[assignment[name]],
                    }
                resolved.append(member)
            identity = {m["name"]: _runtime(m) for m in resolved}
            if self.bindings:
                for name, binding in self.bindings.items():
                    identity[name]["selection"] = binding
            yield team_digest(identity), {**self.team, "members": resolved}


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
    counts: dict[str, Any] = {
        "lineups": grid.count,
        "rounds": plan.rounds,
        "concurrency": plan.concurrency,
        "trials": grid.count * plan.rounds,
    }
    if plan.judge:
        counts["judge"] = plan.judge.model_dump(mode="json", exclude_none=True)
    if summary:
        yield json.dumps(counts)
        return
    yield json.dumps(counts)[:-1] + ', "targets": ['
    for index, (digest, effective) in enumerate(grid.targets()):
        target = {
            "digest": digest,
            "members": [_public(m) for m in effective["members"]],
            **({"seats": grid.bindings} if grid.bindings else {}),
        }
        yield ("," if index else "") + json.dumps(target)
    yield "]}"

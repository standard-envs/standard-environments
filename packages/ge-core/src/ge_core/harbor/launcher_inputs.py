"""Resolve named launcher fields and prepare a private package copy."""

from __future__ import annotations

import dataclasses
import json
import re
import shutil
import stat
import tomllib
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Annotated, Any, Self, TypedDict, cast
from uuid import UUID

import tomlkit
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
    with_config,
)

from ge_cli_core.harbor.safe_read import read_confined_bytes
from ge_cli_core.repo_manifest import relative_repo_path
from ge_cli_core.team import command_inputs, workflow
from ge_core.harbor.launch_options import LaunchOption, LaunchOptionKind, Scalar
from ge_core.models.common import Digest
from ge_core.task_tree import LazyFiles, ManifestPath, NotFetched

_TASK_FILE = "task.toml"
_TEAM_MEMBERS = ("metadata", "team", "members")
_MEMBER_FIELDS: dict[str, type[Scalar]] = {"cli": str, "model": str, "reasoning": str}
_OPTION_TYPES: dict[LaunchOptionKind, type[Scalar]] = {
    "bool": bool,
    "int": int,
    "enum": str,
    "str": str,
}


class LauncherInputError(ValueError):
    """The selected set cannot be resolved against the declared inputs."""


def _input_path(value: str) -> str:
    """Require one canonical archive-relative JSON or TOML filename."""
    path = PurePosixPath(relative_repo_path(value))
    if (
        "\\" in value
        or path.as_posix() != value
        or path.suffix not in {".json", ".toml"}
    ):
        raise ValueError("expected a canonical archive-relative JSON or TOML filename")
    return value


_PathName = Annotated[str, AfterValidator(_input_path)]
_Name = Annotated[str, StringConstraints(min_length=1)]


class _DeclarationModel(BaseModel):
    """A closed record from the platform's external input declaration."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class InputMember(_DeclarationModel):
    """An authored row name and the declared fields for one platform member."""

    name: _Name
    fields: tuple[_Name, ...] = Field(min_length=1)


class InputRoster(_DeclarationModel):
    """Named member bindings at one literal location in an archive file."""

    location: tuple[_Name, ...] = ()
    name_key: _Name | None = None
    members: dict[_Name, InputMember] = Field(min_length=1)

    @model_validator(mode="after")
    def _unambiguous_members(self) -> Self:
        """Give each row one owner and keep its identifying key separate."""
        names = {member.name for member in self.members.values()}
        if len(names) != len(self.members):
            raise ValueError("launcher input members cannot share a row name")
        if any(self.name_key in member.fields for member in self.members.values()):
            raise ValueError("a list member's name key cannot be a selected field")
        return self


class LauncherInput(_DeclarationModel):
    """One archive file with named roster locations and exact copies."""

    path: _PathName
    rosters: tuple[InputRoster, ...] = Field(min_length=1)
    mirrors: tuple[_PathName, ...] = ()

    @model_validator(mode="after")
    def _unambiguous_rosters(self) -> Self:
        """Bind each member once per file and protect paths to other rows."""
        if len({roster.location for roster in self.rosters}) != len(self.rosters):
            raise ValueError("roster locations must be unique within an input")
        names = [name for roster in self.rosters for name in roster.members]
        if len(set(names)) != len(names):
            raise ValueError("a platform member must bind to one roster per input")
        # Literal object paths can reach map rows, while list rows use resolved indices.
        map_rows = [
            ((*roster.location, member.name), member.fields)
            for roster in self.rosters
            if roster.name_key is None
            for member in roster.members.values()
        ]
        occupied = {
            roster.location[:end]
            for roster in self.rosters
            for end in range(1, len(roster.location) + 1)
        }
        occupied.update(row for row, _ in map_rows)
        if any(
            (*row, field) in occupied for row, fields in map_rows for field in fields
        ):
            raise ValueError("a declared field overlaps another roster or member row")
        return self

    @model_validator(mode="after")
    def _file_layout(self) -> Self:
        """Keep the ordinary team in task.toml and mirrors in the source format."""
        ordinary = self.rosters[0]
        if self.path == _TASK_FILE and (
            len(self.rosters) != 1
            or ordinary.location != _TEAM_MEMBERS
            or ordinary.name_key != "name"
            or any(name != member.name for name, member in ordinary.members.items())
        ):
            raise ValueError("task.toml uses the ordinary named team members")
        if any(
            PurePosixPath(mirror).suffix != PurePosixPath(self.path).suffix
            for mirror in self.mirrors
        ):
            raise ValueError("launcher input mirrors must share the source format")
        return self


class LauncherInputDeclaration(_DeclarationModel):
    """An external input declaration for one task version and archive address."""

    task_id: UUID
    archive_digest: Digest
    inputs: tuple[LauncherInput, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _unique_paths(self) -> Self:
        """Give each source and mirror one declaration."""
        paths = [
            path for source in self.inputs for path in (source.path, *source.mirrors)
        ]
        if len(set(paths)) != len(paths):
            raise ValueError("launcher input source and mirror paths must be unique")
        if any(_TASK_FILE in source.mirrors for source in self.inputs):
            raise ValueError("task.toml must use the ordinary roster declaration")
        return self


@dataclass(frozen=True, slots=True)
class MemberPick:
    """The fields to resolve for a named member and its selected registry harness."""

    fields: frozenset[str]
    harness: str | None = None


@dataclass(frozen=True, slots=True)
class MemberValues:
    """One named member's admitted values and its selected registry harness.
    A None value clears reasoning."""

    values: Mapping[str, Scalar | None]
    harness: str | None = None
    model_tiers: Mapping[str, str] = dataclasses.field(default_factory=dict)


@with_config(ConfigDict(extra="forbid", strict=True))
class _FrozenMemberValues(TypedDict, total=False):
    """The model and reasoning values admitted for a native launcher row."""

    model: str
    reasoning: str | None


class FrozenLauncherInputs(_DeclarationModel):
    """Native launcher inputs and named selections kept in an admitted job config."""

    declaration: LauncherInputDeclaration
    members: dict[_Name, _FrozenMemberValues]
    model_tiers: dict[_Name, dict[_PathName, _Name]] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _native_sources(self) -> Self:
        """Keep the ordinary task.toml source with the existing member writer."""
        if any(source.path == _TASK_FILE for source in self.declaration.inputs):
            raise ValueError("frozen launcher inputs require native roster sources")
        return self

    def member_values(self) -> dict[str, MemberValues]:
        """Give the shared renderer the admitted fields, including null reasoning."""
        return {
            name: MemberValues(
                cast(Mapping[str, Scalar | None], values),
                model_tiers=self.model_tiers.get(name, {}),
            )
            for name, values in self.members.items()
        }


@dataclass(frozen=True, slots=True)
class ModelTemplate:
    """A declared model that consumes its own row's reasoning through the model slot."""

    cli: str
    reasoning: str


def _model_template(row: dict[str, Any], member: InputMember) -> ModelTemplate | None:
    """Recognize a single terminal tier with no separate command effort."""
    cli, model = row.get("cli"), row.get("model")
    effort, command = row.get("reasoning"), row.get("command")
    if (
        "reasoning" in member.fields
        and isinstance(cli, str)
        and isinstance(effort, str)
        and effort
        and isinstance(model, str)
        and re.fullmatch(r"[^{}]+-\{reasoning\}", model)
        and isinstance(command, str)
        and command.count("{model}") == 1
        and re.search(r"(?<!\{)\{model\}(?!\})", command)
        and command_inputs(row) == (True, False)
    ):
        return ModelTemplate(cli, effort)
    return None


@dataclass(frozen=True, slots=True)
class ResolvedField:
    """A declared current value and its exact location, including any mirrors."""

    member: str
    field: str
    path: str
    location: tuple[str | int, ...]
    mirrors: tuple[str, ...]
    present: bool
    value: Scalar | None
    template: ModelTemplate | None = None


def _read(root: Path | ManifestPath, relative: str) -> bytes:
    """Read an archived regular file from disk or a prefetched manifest."""
    path = root / relative
    if isinstance(path, ManifestPath):
        entry = path.tree.entry(path.as_posix())
        if entry is None or entry.link is not None or entry.directory:
            raise LauncherInputError(f"{relative}: expected an archived regular file")
        if isinstance(path.tree.files, LazyFiles) or path.as_posix() in path.tree.edits:
            raise LauncherInputError(f"{relative}: expected prefetched archive bytes")
    try:
        return read_confined_bytes(path, root=root)
    except (OSError, NotFetched):
        raise LauncherInputError(
            f"{relative}: cannot read the archived input"
        ) from None


def _unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Reject duplicate JSON keys before a named member can be overwritten."""
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON key")
    return result


def _document(relative: str, raw: bytes) -> object:
    """Parse one structured file and reuse the ordinary task roster reader."""
    try:
        if relative == _TASK_FILE:
            return {"metadata": {"team": workflow(raw)}}
        text = raw.decode("utf-8")
        if relative.endswith(".json"):
            return json.loads(text, object_pairs_hook=_unique_json_object)
        return tomllib.loads(text)
    except (ValueError, RecursionError):
        raise LauncherInputError(f"{relative}: invalid or ambiguous input") from None


def _roster(document: object, keys: tuple[str, ...]) -> object:
    """Walk literal table keys to the declared roster container."""
    for key in keys:
        if not isinstance(document, dict) or key not in document:
            return None
        document = document[key]
    return document


def _named_row(
    roster: object, name_key: str | None, name: str, path: str
) -> tuple[str | int, dict[str, Any]]:
    """Locate exactly the selected row by map key or list name."""
    if name_key is None and isinstance(roster, dict):
        row = roster.get(name)
        if isinstance(row, dict):
            return name, row
    elif name_key is not None and isinstance(roster, list):
        matches = [
            (idx, row)
            for idx, row in enumerate(roster)
            if isinstance(row, dict) and row.get(name_key) == name
        ]
        if len(matches) > 1:
            raise LauncherInputError(f"{path}: member {name!r} is ambiguous")
        if matches:
            return matches[0]
    raise LauncherInputError(f"{path}: member {name!r} is missing")


def _field_types(
    name: str, pick: MemberPick, registry: Mapping[str, tuple[LaunchOption, ...]]
) -> dict[str, type[Scalar]]:
    """Use the registered options for the harness explicitly chosen by the caller."""
    options = pick.fields - _MEMBER_FIELDS.keys()
    if not options:
        return _MEMBER_FIELDS
    registered = registry.get(pick.harness) if pick.harness is not None else None
    if registered is None:
        raise LauncherInputError(
            f"member {name!r}: supply registered options for the selected harness"
        )
    kinds = {option.name: _OPTION_TYPES[option.kind] for option in registered}
    if unsupported := options - kinds.keys():
        raise LauncherInputError(
            f"member {name!r}: unsupported fields {', '.join(sorted(unsupported))}"
        )
    return kinds | _MEMBER_FIELDS


def _resolve_input(
    root: Path | ManifestPath,
    source: LauncherInput,
    selected: Mapping[str, MemberPick],
    kinds: Mapping[str, dict[str, type[Scalar]]],
    ordinary: tuple[bytes, object],
) -> list[ResolvedField]:
    """Resolve fields for selected members and verify every declared mirror."""
    requested = [
        (roster, name, member, fields)
        for roster in source.rosters
        for name, member in roster.members.items()
        if name in selected
        and (fields := selected[name].fields.intersection(member.fields))
    ]
    if not requested:
        return []
    if source.path == _TASK_FILE:
        raw, document = ordinary
    else:
        raw = _read(root, source.path)
        document = _document(source.path, raw)
    for mirror in source.mirrors:
        if _read(root, mirror) != raw:
            raise LauncherInputError(f"{mirror}: mirror differs from {source.path}")
    resolved = []
    for roster, name, member, fields in requested:
        container = _roster(document, roster.location)
        key, row = _named_row(container, roster.name_key, member.name, source.path)
        for field in sorted(fields):
            value = row.get(field)
            if value is not None and type(value) is not kinds[name][field]:
                raise LauncherInputError(
                    f"{source.path}: member {name!r} has invalid field {field!r}"
                )
            resolved.append(
                ResolvedField(
                    name,
                    field,
                    source.path,
                    (*roster.location, key, field),
                    source.mirrors,
                    field in row,
                    cast(Scalar | None, value),
                    _model_template(row, member) if field == "model" else None,
                )
            )
    return resolved


def resolve_launcher_inputs(
    root: Path | ManifestPath,
    declaration: LauncherInputDeclaration | None,
    *,
    task_id: UUID,
    archive_digest: str,
    picks: Mapping[str, MemberPick],
    registry_options: Mapping[str, tuple[LaunchOption, ...]] | None = None,
) -> tuple[ResolvedField, ...] | None:
    """Resolve selected fields, empty for no picks and None without a declaration.
    Supply the verified archive root, version identity and selected harness options."""
    selected = {name: pick for name, pick in picks.items() if pick.fields}
    if not selected:
        return ()
    if declaration is None:
        return None
    if declaration.task_id != task_id or declaration.archive_digest != archive_digest:
        raise LauncherInputError(
            "launcher input declaration is for a different task version or archive"
        )

    ordinary_raw = _read(root, _TASK_FILE)
    ordinary = _document(_TASK_FILE, ordinary_raw)
    members = _roster(ordinary, _TEAM_MEMBERS)
    registry = registry_options or {}
    kinds = {}
    for name, pick in selected.items():
        _named_row(members, "name", name, _TASK_FILE)
        kinds[name] = _field_types(name, pick, registry)
    # A field can have distinct locations in the ordinary and native inputs.
    # Each result names its input file and row so both locations are retained.
    resolved = tuple(
        field
        for source in declaration.inputs
        for field in _resolve_input(
            root, source, selected, kinds, (ordinary_raw, ordinary)
        )
    )
    found = {(field.member, field.field) for field in resolved}
    for name, pick in selected.items():
        if missing := pick.fields - {
            field for member, field in found if member == name
        }:
            raise LauncherInputError(
                f"member {name!r}: undeclared fields {', '.join(sorted(missing))}"
            )
    return resolved


class _JSONToken(str):
    """A JSON number or delimiter that can be emitted verbatim."""


def _render_json(value: object) -> str:
    """Encode JSON while preserving the original number tokens."""
    pending = [value]
    rendered: list[str] = []
    while pending:
        item = pending.pop()
        if isinstance(item, _JSONToken):
            rendered.append(item)
        elif isinstance(item, dict):
            rendered.append("{")
            pending.append(_JSONToken("}"))
            for index, (key, child) in enumerate(reversed(item.items())):
                if index:
                    pending.append(_JSONToken(", "))
                pending.extend((child, _JSONToken(": "), key))
        elif isinstance(item, list):
            rendered.append("[")
            pending.append(_JSONToken("]"))
            for index, child in enumerate(reversed(item)):
                if index:
                    pending.append(_JSONToken(", "))
                pending.append(child)
        else:
            rendered.append(json.dumps(item))
    return "".join(rendered)


def _updated_input(
    root: Path | ManifestPath,
    relative: str,
    changes: list[tuple[ResolvedField, Scalar | None]],
) -> bytes:
    """Render selected fields at their resolved locations in one source."""
    raw = _read(root, relative)
    is_json = relative.endswith(".json")
    document: Any
    if is_json:
        document = json.loads(
            raw,
            object_pairs_hook=_unique_json_object,
            parse_float=_JSONToken,
            parse_int=_JSONToken,
            parse_constant=_JSONToken,
        )
    else:
        document = tomlkit.parse(raw.decode("utf-8"))
    for field, value in changes:
        row: Any = document
        for key in field.location[:-1]:
            row = row[key]
        if value is None:
            del row[field.field]
        else:
            row[field.field] = value
    text = _render_json(document) + "\n" if is_json else tomlkit.dumps(document)
    return text.encode("utf-8")


def render_launcher_inputs(
    root: Path | ManifestPath,
    declaration: LauncherInputDeclaration,
    *,
    task_id: UUID,
    archive_digest: str,
    members: Mapping[str, MemberValues],
    registry_options: Mapping[str, tuple[LaunchOption, ...]] | None = None,
) -> dict[str, bytes]:
    """Render admitted values as changed archive-relative files and their mirrors.
    Read from a verified archive directory or prefetched manifest without writing."""
    picks = {
        name: MemberPick(frozenset(member.values), member.harness)
        for name, member in members.items()
        if member.values
    }
    registry = registry_options or {}
    resolved = resolve_launcher_inputs(
        root,
        declaration,
        task_id=task_id,
        archive_digest=archive_digest,
        picks=picks,
        registry_options=registry,
    )
    if resolved is None:
        raise LauncherInputError("selected members require an input declaration")
    for name, pick in picks.items():
        if "command" in pick.fields:
            raise LauncherInputError(f"member {name!r}: cannot select command")
        kinds = _field_types(name, pick, registry)
        for option, value in members[name].values.items():
            if option == "reasoning" and value is None:
                continue
            if type(value) is not kinds[option]:
                raise LauncherInputError(
                    f"member {name!r}: invalid selected field {option!r}"
                )
    changes: dict[str, list[tuple[ResolvedField, Scalar | None]]] = defaultdict(list)
    for field in resolved:
        member = members[field.member]
        value = member.values[field.field]
        tier = member.model_tiers.get(field.path)
        if (
            field.template
            and tier
            and isinstance(value, str)
            and value.endswith(f"-{tier}")
            and member.values.get("reasoning", tier) == tier
        ):
            value = value.removesuffix(tier) + "{reasoning}"
            if "reasoning" not in member.values and field.template.reasoning != tier:
                sibling = dataclasses.replace(
                    field,
                    field="reasoning",
                    location=(*field.location[:-1], "reasoning"),
                    value=field.template.reasoning,
                    template=None,
                )
                changes[field.path].append((sibling, tier))
        if (
            field.present != (value is not None)
            or type(value) is not type(field.value)
            or value != field.value
        ):
            changes[field.path].append((field, value))

    rendered = {}
    for relative, fields in changes.items():
        updated = _updated_input(root, relative, fields)
        for path in (relative, *fields[0][0].mirrors):
            rendered[path] = updated
    return rendered


def prepare_launcher_inputs(
    bundle: Path,
    private: Path,
    declaration: LauncherInputDeclaration,
    *,
    task_id: UUID,
    archive_digest: str,
    members: Mapping[str, MemberValues],
    registry_options: Mapping[str, tuple[LaunchOption, ...]] | None = None,
) -> Path:
    """Prepare private/content from the verified bundle for later restoration.
    The caller owns the private directory and supplies already admitted values."""
    from tempfile import TemporaryDirectory

    if private.resolve().is_relative_to(bundle.resolve()):
        raise ValueError("the private directory must be outside the verified archive")
    content = private / "content"
    if content.exists() or content.is_symlink():
        raise FileExistsError(content)

    with TemporaryDirectory(dir=private) as directory:
        staging = Path(directory)
        copy = staging / "content"
        shutil.copytree(bundle, copy, symlinks=True)
        rendered = render_launcher_inputs(
            copy,
            declaration,
            task_id=task_id,
            archive_digest=archive_digest,
            members=members,
            registry_options=registry_options,
        )
        temporary = staging / "roster"
        for path, updated in rendered.items():
            target = copy / path
            temporary.write_bytes(updated)
            temporary.chmod(stat.S_IMODE(target.stat().st_mode))
            temporary.replace(target)
        copy.rename(content)
    return content

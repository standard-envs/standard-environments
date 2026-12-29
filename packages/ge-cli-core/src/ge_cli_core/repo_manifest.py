"""`se.toml`: what a connected repository declares so the platform can build its evals,
read the same way by the API and by a lane's regeneration job."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import tomllib
from collections.abc import Iterable, Mapping
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Annotated, Any, Literal, cast

from pydantic import (
    AfterValidator,
    BaseModel,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from ge_cli_core.human_review import ReviewSettings
from ge_cli_core.secret_scan import allow_limits_refusal
from ge_cli_core.task_layout import REQUIRED_TASK_FILES

#: The manifest's name prefixes, newest first: a set is keyed by the first and read
#: under any, so a repository still on an older name keeps importing.
MANIFEST_PREFIXES = ("se", "ge")
#: Where a repository keeps its manifest unless its source names another path.
DEFAULT_MANIFEST_PATH = f"{MANIFEST_PREFIXES[0]}.toml"
#: The default manifest under each name a repository may use, newest first.
MANIFEST_NAMES = tuple(f"{prefix}.toml" for prefix in MANIFEST_PREFIXES)
_PREFIXED_NAME = re.compile(rf"^(?:{'|'.join(MANIFEST_PREFIXES)})((?:\.[^/]+)?\.toml)$")
#: Where committed tasks are looked for when a repository has no manifest.
DEFAULT_TASKS_ROOT = "evals"
#: A task folder's local gate result file, unless `[gate]` names another.
DEFAULT_GATE_EVIDENCE = "gate.json"
#: A manifest larger than this is refused unread.
MAX_MANIFEST_BYTES = 64 * 1024
#: The longest manifest path the `manifest_path` columns' CHECK and request models take.
MAX_MANIFEST_PATH = 255


class ManifestInvalid(ValueError):
    """The manifest is not TOML, or does not describe a v1 repository."""


def relative_repo_path(value: str) -> str:
    """*value* as a relative path inside the repository, or ValueError."""
    # Beyond the database CHECK, reject NUL and Windows drives and roots.
    # A Windows join can discard the repository even for a drive-relative path.
    if (
        not value
        or PurePosixPath(value).is_absolute()
        or PureWindowsPath(value).anchor
        or ".." in value
        or "\x00" in value
    ):
        raise ValueError("must be a relative path inside the repository")
    return value


def manifest_candidates(path: str) -> tuple[str, ...]:
    """The files the manifest at *path* may be read from, newest name first; any path
    not named `se.toml`, `se.<name>.toml` or an older prefix's form is read as given."""
    folder, _, name = path.rpartition("/")
    match = _PREFIXED_NAME.match(name)
    if match is None:
        return (path,)
    head = f"{folder}/" if folder else ""
    return tuple(f"{head}{prefix}{match.group(1)}" for prefix in MANIFEST_PREFIXES)


def canonical_manifest_path(path: str) -> str:
    """The path an eval set is keyed by: its manifest under the newest name."""
    return manifest_candidates(path)[0]


def manifest_path(value: str) -> str:
    """A requested manifest path: relative to the repository, under the newest name."""
    return canonical_manifest_path(relative_repo_path(value))


def nameable_manifest_path(value: str) -> bool:
    """Whether *value* is a manifest path imports and links can name and store."""
    try:
        relative_repo_path(value)
    except ValueError:
        return False
    return len(value) <= MAX_MANIFEST_PATH


class Generate(BaseModel):
    """The command that writes the task tree, and the folder it writes it to."""

    command: list[str] = Field(min_length=1)
    output: str

    _output = field_validator("output")(relative_repo_path)


class Image(BaseModel):
    """One image the tasks run in, built from the repository."""

    name: str = Field(pattern=r"^[a-z0-9][a-z0-9._-]{0,63}$")
    dockerfile: str
    context: str = "."

    _paths = field_validator("dockerfile", "context")(relative_repo_path)


class Arm(BaseModel):
    """One arm of the evals; a heavy arm needs more than a lane VM holds by default."""

    name: str = Field(pattern=r"^[a-z0-9][a-z0-9._-]{0,63}$")
    weight: Literal["light", "heavy"] = "light"


class Pipeline(BaseModel):
    """The command that prints the pipeline digest; regeneration runs when it moves."""

    digest_command: list[str] = Field(min_length=1)


class Gate(BaseModel):
    """The local gate result each task folder carries, in `se push --trust`'s shape."""

    evidence: str = Field(
        default=DEFAULT_GATE_EVIDENCE, pattern=r"^[A-Za-z0-9_.-]{1,128}$"
    )

    @field_validator("evidence")
    @classmethod
    def _not_the_task_file(cls, value: str) -> str:
        """The gate file is kept out of each version, so it is none of the files every
        task needs."""
        if value in REQUIRED_TASK_FILES:
            raise ValueError(f"{value} is part of the task, not its gate result")
        return value


def _normalised_repo_path(value: str) -> str:
    """*value* as a relative repository path with no trailing slash."""
    return PurePosixPath(relative_repo_path(value)).as_posix()


#: A repository path or glob, held to the relative-path rule.
PromptPath = Annotated[str, AfterValidator(_normalised_repo_path)]
#: Most entries in one prompts list, declared or picked; bounds a listing's match work.
MAX_PROMPT_PATHS = 200


class Prompts(BaseModel):
    """Where a repository keeps prompts: folders whose children are skill folders, and
    other prompt files by path or glob (a generator template)."""

    skills: list[PromptPath] = Field(default_factory=list, max_length=MAX_PROMPT_PATHS)
    files: list[PromptPath] = Field(default_factory=list, max_length=MAX_PROMPT_PATHS)
    #: Folder globs each baked with a copy of every skill folder, by the skill's name; a
    #: skill edit's pull request writes the same file there too.
    mirrors: list[PromptPath] = Field(default_factory=list, max_length=MAX_PROMPT_PATHS)


class Scan(BaseModel):
    """Paths the repository's owner checked: `se push --allow` globs against a task
    folder's files, so a credential finding on one does not refuse its import."""

    allow: list[str] = Field(default_factory=list)

    @field_validator("allow")
    @classmethod
    def _within_the_push_limits(cls, value: list[str]) -> list[str]:
        """The limits the server holds `se push --allow` to."""
        if refusal := allow_limits_refusal(value):
            raise ValueError(refusal)
        return value


LAUNCHER = "team/launcher"
#: Who starts a task's agents: Harbor its one, the platform the roster, or the
#: package's own start.sh.
Launcher = Literal["agent", "team", "package"]
#: The `[metadata.ge]` key; a version without it runs as what it holds says.
LAUNCHER_KEY = "launcher"
#: The tag of a version with no team whose `start.sh` starts its agent.
PACKAGE_TAG = "start-sh"
#: The tag of a task that declares `[[steps]]`.
MULTI_STEP_TAG = "multi-step"
#: The heading of the start sheet's line on a `start.sh`.
LAUNCHER_HEADING = "Launcher"


def has_team(raw: Mapping[str, Any]) -> bool:
    """Discover a team by its frozen roster in task.toml."""
    metadata = raw.get("metadata")
    team = metadata.get("team") if isinstance(metadata, dict) else None
    return isinstance(team, dict) and bool(team.get("members"))


def task_workflow_tags(raw: Mapping[str, Any], *, has_start_sh: bool) -> list[str]:
    """The workflow tags a task.toml earns: a team whose launcher is not `agent`,
    a `package` launcher that holds its `start.sh`, and a task with `[[steps]]`."""
    tags: list[str] = []
    launcher = task_launcher(raw, holds_start_sh=has_start_sh)
    # Imported here: ge_cli_core.team must not import this module at load time.
    from ge_cli_core.team import TEAM_HARNESS

    # A team that holds start.sh is the team, so start-sh never joins team-harness.
    if has_team(raw) and launcher != "agent":
        tags.append(TEAM_HARNESS)
    elif has_start_sh and launcher == "package":
        tags.append(PACKAGE_TAG)
    steps = raw.get("steps")
    if isinstance(steps, list) and steps:
        tags.append(MULTI_STEP_TAG)
    return tags


def task_launcher(raw: Mapping[str, Any], *, holds_start_sh: bool) -> Launcher:
    """The launcher a parsed task.toml names, else the one its files call for: a team
    with a start.sh runs that, and the platform starts a team without one."""
    metadata = raw.get("metadata")
    table = metadata.get("ge") if isinstance(metadata, Mapping) else None
    named = table.get(LAUNCHER_KEY) if isinstance(table, Mapping) else None
    if named in ("agent", "team", "package"):
        return cast(Launcher, named)
    if not has_team(raw):
        return "agent"
    return "package" if holds_start_sh else "team"


def launcher_line(raw: Mapping[str, Any]) -> dict[str, Any]:
    """The start sheet's line for a task beside a `start.sh`, said by the server and by
    `se` for a file not sent."""
    if task_launcher(raw, holds_start_sh=True) == "package":
        text = (
            "A launch runs this version's own `start.sh`, which starts the agents. "
            "Only the person who added the version can launch it."
        )
        return {"heading": LAUNCHER_HEADING, "text": text, "fix": None}
    return {
        "heading": LAUNCHER_HEADING,
        "text": "A launch does not run `start.sh`.",
        "fix": f'To run it, set `{LAUNCHER_KEY} = "package"` under [metadata.ge] in '
        "task.toml, and push the folder that holds `start.sh` and `task/`.",
    }


def authored_package_task(task: bytes) -> bytes:
    """Remove the generated package and optional plugin stamps on pull."""
    return re.sub(
        rb"\n# se-team-package-sha256=[a-f0-9]{64}\n"
        rb"(?:\n# se-team-plugins-sha256=[a-f0-9]{64}\n)?\Z",
        b"",
        task,
    )


def restore_package(content: Path) -> Path:
    """Put the launcher back around its task beside *content*, and return the package;
    *content* itself when it holds no launcher. ValueError names a file held twice."""
    launcher = content / LAUNCHER
    if not (launcher / "start.sh").is_file():
        return content
    package = content.parent / "package"
    launcher.rename(package)
    declaration = content / "task.toml"
    raw = declaration.read_bytes()
    authored = authored_package_task(raw)
    if authored != raw:
        declaration.write_bytes(authored)
    task = package / "task"
    if task.exists():
        for override in task.rglob("*"):
            if override.is_file():
                target = content / override.relative_to(task)
                target.parent.mkdir(parents=True, exist_ok=True)
                if target.exists():
                    raise ValueError(f"duplicate launcher file: {override.name}")
                override.rename(target)
        shutil.rmtree(task)
    content.rename(task)
    return package


def package_version(task: bytes, files: Iterable[tuple[str, str]]) -> bytes:
    """Bind committed files outside Harbor's digest to the CLI and importer version."""
    content = json.dumps(sorted(files), separators=(",", ":")).encode()
    fingerprint = hashlib.sha256(content).hexdigest()
    return (
        authored_package_task(task)
        + f"\n# se-team-package-sha256={fingerprint}\n".encode()
    )


def package_names(paths: set[str]) -> list[str]:
    """Find direct children with both a launcher and a nested Harbor task."""
    return sorted(
        path.split("/", 1)[0]
        for path in paths
        if path.count("/") == 1
        and path.endswith("/start.sh")
        and f"{path.removesuffix('start.sh')}task/task.toml" in paths
    )


class CommittedTasks(BaseModel):
    """A collection of already authored Harbor tasks."""

    root: str
    kind: Literal["team", "team-package"]
    launcher_files: list[PromptPath] = Field(default_factory=list)

    def package_path(self, path: str) -> str | None:
        """Keep launcher files separate from the Harbor task they prepare."""
        parts = PurePosixPath(path).parts
        if parts[0] == "jobs" or ".env" in parts or ".eval-venv" in parts:
            return None
        if path.startswith("task/"):
            relative = path.removeprefix("task/")
            if relative.startswith(f"{LAUNCHER}/"):
                raise ValueError(f"{LAUNCHER} is reserved for the launcher")
            if relative not in self.launcher_files:
                return relative
        # Listed overrides keep their task/ prefix so pull can restore them.
        return f"{LAUNCHER}/{path}"

    @field_validator("root")
    @classmethod
    def _root(cls, value: str) -> str:
        """Compare the same repository-relative path on disk and in Git trees."""
        return _normalised_repo_path(value.replace("\\", "/"))


class RepoManifest(BaseModel):
    """`se.toml` v1. Keys this version does not name are ignored, so a newer manifest
    still reads on an older platform."""

    schema_version: Literal[1] = Field(alias="schema")
    generate: Generate | None = None
    pipeline: Pipeline | None = None
    tasks: CommittedTasks | None = None
    images: list[Image] = Field(default_factory=list)
    arms: list[Arm] = Field(default_factory=list)
    gate: Gate = Field(default_factory=Gate)
    prompts: Prompts = Field(default_factory=Prompts)
    review: ReviewSettings | None = None
    scan: Scan = Field(default_factory=Scan)

    @model_validator(mode="after")
    def one_source(self) -> RepoManifest:
        """Keep committed collections distinct from regenerating pipelines."""
        if self.tasks is None:
            if self.generate is None or self.pipeline is None:
                raise ValueError("provide generate and pipeline, or tasks")
        elif self.generate is not None or self.pipeline is not None:
            raise ValueError("tasks cannot be combined with generate or pipeline")
        return self

    @property
    def tasks_root(self) -> str:
        """The common discovery root for repository and local imports."""
        if self.tasks is not None:
            return self.tasks.root
        assert self.generate is not None
        return self.generate.output


class WorkflowManifest(ManifestInvalid):
    """A workflow declaration that eval discovery skips."""


class SandboxOnlyManifest(WorkflowManifest):
    """A sandbox definition without an evaluation source."""


def parse_manifest(raw: bytes) -> RepoManifest:
    """The manifest in *raw*, or `ManifestInvalid` naming what is wrong."""
    if len(raw) > MAX_MANIFEST_BYTES:
        raise ManifestInvalid(f"the manifest is over {MAX_MANIFEST_BYTES} bytes")
    try:
        document = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ManifestInvalid(f"not TOML: {exc}") from None
    schema = document.get("schema")
    if (
        isinstance(schema, int)
        and schema == 2
        and isinstance(document.get("team"), dict)
    ):
        raise WorkflowManifest("schema 2 describes a team plugin")
    if isinstance(document.get("sandbox"), dict) and document.keys().isdisjoint(
        {"generate", "pipeline", "tasks"}
    ):
        raise SandboxOnlyManifest("sandbox manifest only, not an eval set")
    try:
        return RepoManifest.model_validate(document)
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(part) for part in error['loc'])}: {error['msg']}"
            for error in exc.errors()
        )
        raise ManifestInvalid(problems) from None

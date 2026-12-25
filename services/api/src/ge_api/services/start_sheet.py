"""A task's start sheet: what will start on the site and what is missing (ADR-0096).

Read from its files on each request; it is stored nowhere and refuses nothing.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import re
import tomllib
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any, cast

from harbor.models.task.config import ArtifactConfig, TaskConfig
from harbor.utils.env import get_required_host_vars
from harbor.utils.env import is_sensitive_env_key as sensitive
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.schemas import StartLine
from ge_api.services.bundle_stream import store_streamed_bundle
from ge_api.services.credentials import (
    TaskSecretMissing,
    list_credentials,
    task_secret_choice,
)
from ge_api.services.image_bindings import registry_image_map
from ge_api.services.jobs import JobSubmissionRefused
from ge_api.services.sandbox import (
    GCPBATCH,
    _admission_images,
    _approved_sources,
    local_only_image_reason,
)
from ge_api.services.task_runtime import inspect_image_references
from ge_api.services.team_submission import unusable_team_fields
from ge_cli_core.repo_manifest import LAUNCHER, LAUNCHER_LINE
from ge_cli_core.task_layout import feeds_verifier, step_verifier_separate
from ge_core.bundle import LegacyTarballBundle, admission_view
from ge_core.gcp_batch.shape import ENVIRONMENT_COMPOSE
from ge_core.harbor.image_sources import (
    ImageSourceError,
    ImageSources,
    parse_compose,
)
from ge_core.harbor.source_approval import pinned_image
from ge_core.harbor.source_network import read_build_network_policy
from ge_core.harbor.task_env import SERVICE_CHANNEL_NAMES, required_host_vars
from ge_core.harbor.team_contract import authored_workflow
from ge_core.models.review import ReviewState
from ge_core.models.task_secrets import TaskSecretProvider, provider_for_env
from ge_core.ports.storage import ObjectStorage, StoredObject
from ge_core.task_resources import compose_demand
from ge_core.task_tree import (
    MAX_EXPANDED_VIEW_BYTES,
    ManifestPath,
    ManifestTree,
    TaskPath,
)

logger = logging.getLogger(__name__)

CONTAINERS = "Containers"
BEFORE_AGENTS = "Before the agents"
AGENTS = "Agents"
IMAGES = "Images"
GRADER = "Files for the grader"
KEYS = "Keys"

#: Where a launcher script sits: beside the task's files, or in its stored package.
_LAUNCHERS = ("start.sh", f"{LAUNCHER}/start.sh")
#: A Compose interpolation (`$$` is a literal dollar; `-` or `+` lets it stay unset).
#: Nothing after the name can fail, so no uploaded text makes it backtrack.
_COMPOSE_VAR = re.compile(r"\$\$|\$(?:\{([A-Za-z_]\w*)(:?[-+])?[^}]*|([A-Za-z_]\w*))")


@dataclass(frozen=True)
class _Named:
    """One naming of a host variable, and whether a Compose service is where."""

    var: str
    default: str | None
    service: bool


@dataclass(frozen=True)
class _Files:
    """What the files alone say; images and keys still need the catalog."""

    lines: list[StartLine]
    local_images: list[str]
    grader: list[StartLine]
    #: None when task.toml could not be read, so nothing is said about keys.
    named: list[_Named] | None
    #: The names a saved token can fill, from launch's own `required_host_vars`.
    fillable: set[str]


async def stored_start_sheet(
    session: AsyncSession, user_id: str, storage: ObjectStorage, archive_digest: str
) -> list[StartLine]:
    """The sheet of a stored task for one reader; a sheet that fails is one line."""
    try:
        async with admission_view(storage, archive_digest) as root:
            return await start_sheet(session, user_id, root)
    except LegacyTarballBundle:
        text = "This version is stored as one archive, so its files cannot be read."
        return [_line(CONTAINERS, text)]
    except Exception as exc:
        # Nothing here may fail an upload over an advisory sheet.
        return _unread(type(exc).__name__)


class _Held:
    """What the upload reader stores, held in memory: never a disk or the bucket."""

    def __init__(self) -> None:
        """Nothing held yet."""
        self.blobs: dict[str, bytes] = {}
        self.size = 0

    async def put_bytes(
        self, data: bytes, content_type: str | None = None
    ) -> StoredObject:
        """Keep a file's bytes up to a view's own limit; the manifest is not needed."""
        digest = f"sha256:{hashlib.sha256(data).hexdigest()}"
        if content_type is None and digest not in self.blobs:
            self.size += len(data)
            if self.size <= MAX_EXPANDED_VIEW_BYTES:
                self.blobs[digest] = data
        return StoredObject(digest=digest, size_bytes=len(data))

    async def put_stream(
        self,
        reader: io.BufferedIOBase,
        *,
        size: int,
        content_type: str | None = None,
    ) -> StoredObject:
        """A file past 2 MiB, which no view loads: read through, never kept."""
        read = await asyncio.to_thread(hashlib.file_digest, reader, "sha256")
        return StoredObject(digest=f"sha256:{read.hexdigest()}", size_bytes=size)


async def unsent_sheet(
    session: AsyncSession, user_id: str, body: AsyncIterator[bytes]
) -> list[StartLine]:
    """The sheet of a `.tar.gz` that is not uploaded, under an upload's own limits and
    path checks; its files are held for this one answer."""
    held = _Held()
    sent = await store_streamed_bundle(cast(ObjectStorage, held), body)
    if held.size > MAX_EXPANDED_VIEW_BYTES:
        return _unread("TooLarge")
    files = {
        entry.path: held.blobs[entry.digest]
        for entry in sent.entries
        if entry.digest in held.blobs
    }
    try:
        root = ManifestPath(ManifestTree(sent.entries, files), "")
        return await start_sheet(session, user_id, root)
    except Exception as exc:
        return _unread(type(exc).__name__)


def _unread(error: str) -> list[StartLine]:
    """The one line of a sheet that failed; only the error's type is logged, since a
    message can quote the task's files."""
    logger.warning("start sheet failed: %s", error)
    return [_line(CONTAINERS, "The start sheet could not be read from these files.")]


async def start_sheet(
    session: AsyncSession, user_id: str, root: TaskPath
) -> list[StartLine]:
    """The sheet of the task at *root*; key state is *user_id*'s own."""
    files = await asyncio.to_thread(_read, root)
    published: list[StartLine] = []
    if files.local_images:
        _, unmapped = await registry_image_map(session, files.local_images)
        published = [
            _line(
                IMAGES,
                local_only_image_reason(ref),
                "Push it to a registry and name it there by digest.",
            )
            for ref in unmapped
        ]
    keys: list[StartLine] = []
    if files.named is not None:
        saved, problems = await _saved(session, user_id, files.fillable)
        keys = _keys(files.named, saved, problems)
    return [*files.lines, *published, *files.grader, *keys]


def _line(heading: str, text: str, fix: str | None = None) -> StartLine:
    """One line of the sheet."""
    return StartLine(heading=heading, text=text, fix=fix)


def _read(root: TaskPath) -> _Files:
    """Everything the task's files say; CPU-bound, so callers run it in a thread."""
    launcher = any((root / path).is_file() for path in _LAUNCHERS)
    try:
        text = (root / "task.toml").read_text(encoding="utf-8")
        raw = tomllib.loads(text)
        config = TaskConfig.model_validate(raw)
    except ValueError as exc:
        lines = [_line(CONTAINERS, "Harbor cannot read task.toml.", _where(exc))]
        return _Files(lines + _launcher(launcher), [], [], None, set())
    services = _services(root)
    images, local_images = _images(root, config)
    return _Files(
        [
            *_containers(root, config, services),
            *_before_agents(config, launcher),
            *_launcher(launcher),
            *_agents(config),
            *images,
        ],
        local_images,
        _grader(raw, config),
        _named(config, services),
        {item.var for item in required_host_vars(text)},
    )


def _where(exc: ValueError) -> str:
    """Where task.toml is wrong: field names for a schema fault, else the parser's."""
    if isinstance(exc, ValidationError):
        fields = {".".join(map(str, error["loc"])) for error in exc.errors()}
        return f"Correct {', '.join(sorted(fields))}."
    return f"Correct the file: {exc}."


def _services(root: TaskPath) -> dict[str, dict[str, Any]]:
    """The environment Compose file's services; none without the file."""
    path = root / ENVIRONMENT_COMPOSE
    if not path.is_file():
        return {}
    document = parse_compose(path.read_text(encoding="utf-8", errors="replace"))
    services = document.get("services")
    if not isinstance(services, dict):
        return {}
    return {str(k): v for k, v in services.items() if isinstance(v, dict)}


def _built(service: dict[str, Any]) -> str | None:
    """What a Compose service runs: its build, else its image."""
    if (build := service.get("build")) is not None:
        spec = build if isinstance(build, dict) else {"context": build}
        context = str(spec.get("context") or ".").replace(
            "${CONTEXT_DIR}", "environment"
        )
        return f"built from {spec.get('dockerfile') or 'Dockerfile'} in {context}"
    return f"image {service['image']}" if service.get("image") else None


def _size(cpus: object, memory: object) -> str:
    """A container's declared size in words."""
    parts = [f"{cpus} CPUs" if cpus else None, f"{memory}" if memory else None]
    return ", ".join(part for part in parts if part) or "no size set"


def _health(present: object) -> str:
    """Whether a container has a health check, in words."""
    return "health check" if present else "no health check"


def _checked(service: dict[str, Any]) -> bool:
    """Whether a Compose service declares a health check that is not switched off."""
    check = service.get("healthcheck")
    return isinstance(check, dict) and not check.get("disable")


def _containers(
    root: TaskPath, config: TaskConfig, services: dict[str, dict[str, Any]]
) -> list[StartLine]:
    """One line per container; only a service beside `main` is asked for anything."""
    env = config.environment
    main = services.get("main", {})
    source = f"image {env.docker_image}" if env.docker_image else _built(main)
    if source is None:
        source = (
            "built from environment/Dockerfile"
            if (root / "environment/Dockerfile").is_file()
            else "no image and no Dockerfile"
        )
    memory = f"{env.memory_mb} MB" if env.memory_mb else None
    checked = env.healthcheck or _checked(main)
    lines = [
        _line(
            CONTAINERS,
            f"main: {source}; {_size(env.cpus, memory)}; {_health(checked)}.",
        )
    ]
    unbounded = _unbounded(services)
    for name, service in services.items():
        if name == "main":
            continue
        limits = ((service.get("deploy") or {}).get("resources") or {}).get(
            "limits"
        ) or {}
        size = _size(
            service.get("cpus", limits.get("cpus")),
            service.get("mem_limit", limits.get("memory")),
        )
        checked = _checked(service)
        fixes = []
        if name in unbounded:
            fixes.append(
                f"Set `cpus` and `mem_limit` on {name}, so the machine is sized for it."
            )
        if not checked:
            fixes.append(
                f"Add a `healthcheck` to {name}, so the agents wait until it is ready."
            )
        lines.append(
            _line(
                CONTAINERS,
                f"{name}: {_built(service) or 'no image and no build'}; {size}; "
                f"{_health(checked)}.",
                " ".join(fixes) or None,
            )
        )
    return lines


def _unbounded(services: dict[str, dict[str, Any]]) -> set[str]:
    """The services the machine's sizing finds without a CPU or memory limit."""
    names: set[str] = set()
    try:
        compose_demand(
            {"services": services},
            0,
            0,
            unlimited=(0.0, 0),
            unreadable=lambda *_: None,
            unbounded=names.add,
        )
    except ValueError:
        return set()
    return names


def _before_agents(config: TaskConfig, launcher: bool) -> list[StartLine]:
    """The start-up step, the task's and each step's."""
    checks = [("", config.environment.healthcheck)]
    checks += [(f"Step {s.name}: ", s.healthcheck) for s in config.steps or ()]
    lines = [
        _line(BEFORE_AGENTS, f"{prefix}`{check.command}` must pass first.")
        for prefix, check in checks
        if check
    ]
    if lines:
        return lines
    # A task with a launcher does its preparation there, which the site never runs.
    fix = "Put the preparation in [environment.healthcheck] in task.toml."
    return [
        _line(
            BEFORE_AGENTS,
            "No start-up step is set ([environment.healthcheck]). Work a launcher "
            "script such as `start.sh` would do does not happen here.",
            fix if launcher else None,
        )
    ]


def _launcher(present: bool) -> list[StartLine]:
    """Say a launcher script is not run, and where its work goes."""
    return [_line(**LAUNCHER_LINE)] if present else []


def _agents(config: TaskConfig) -> list[StartLine]:
    """Who starts and when; a member's prompt and command are never printed."""
    limit = config.agent.timeout_sec
    stop = (
        f" They are stopped after {limit:g} s ([agent].timeout_sec)." if limit else ""
    )
    team = config.metadata.get("team")
    if not isinstance(team, dict) or not team:
        return [_line(AGENTS, "One agent, picked at launch." + stop)]
    members = team.get("members")
    members = [m for m in members if isinstance(m, dict)] if members else []
    now = [str(m.get("name")) for m in members if m.get("start") != "on_message"]
    later = [str(m.get("name")) for m in members if m.get("start") == "on_message"]
    text = f"{len(members)} agent{'' if len(members) == 1 else 's'}."
    if team.get("terminal"):
        # STA-1565: a task's own terminal opens every CLI at once, prompted or not.
        text += " Every CLI starts at once, through the task's `terminal` program."
        if later:
            text += f" Opened without a prompt (on_message): {', '.join(later)}."
    else:
        if now:
            text += f" Start now: {', '.join(now)}."
        if later:
            text += f" Start on their first message: {', '.join(later)}."
    if isinstance(ends := team.get("ends_when"), list) and ends:
        text += f" ends_when: {', '.join(map(str, ends))}."
    lines = [_line(AGENTS, text + stop)]
    try:
        authored_workflow(team)
    except ValidationError as exc:
        lines.append(
            _line(
                AGENTS,
                unusable_team_fields(exc),
                "Remove or correct those fields in [metadata.team].",
            )
        )
    return lines


def _images(root: TaskPath, config: TaskConfig) -> tuple[list[StartLine], list[str]]:
    """What launch's image checks say, and the images that still need a copy."""
    try:
        # An author's own version builds unreviewed, so it is checked as trusted.
        sources, local_images = _admission_images(root, GCPBATCH, True)
        images = sorted(
            {*sources.base_images, *sources.external_images}
            if sources
            else inspect_image_references(root, include_pinned=True)
        )
    except (JobSubmissionRefused, ImageSourceError) as exc:
        fix = "Correct the image or Compose declaration it names."
        return [_line(IMAGES, str(exc), fix)], []
    lines = [_line(IMAGES, f"Uses {', '.join(images)}.")] if images else []
    if unpinned := [ref for ref in images if "@sha256:" not in ref]:
        text = "No digest, so a later start can get a different image: "
        lines.append(_line(IMAGES, f"{text}{', '.join(unpinned)}."))
    if sources is None:
        return lines, local_images
    policy = read_build_network_policy(root)
    lines.append(
        _line(
            IMAGES,
            "Image builds have no network."
            if policy.mode == "none"
            else f"Image builds name these hosts: {', '.join(policy.allowed_hosts)}.",
        )
    )
    try:
        _approved_sources(
            root, sources, ReviewState.DRAFT, GCPBATCH, trusted_runtime=True
        )
    except JobSubmissionRefused as exc:
        lines.append(_line(IMAGES, str(exc), _approval_fix(config, sources)))
    return lines, local_images


def _approval_fix(config: TaskConfig, sources: ImageSources) -> str:
    """The approval rows to add, ready to paste, and the rows to remove."""
    declared = (config.metadata.get("ge") or {}).get("source_images")
    declared = declared if isinstance(declared, dict) else {}
    required = {*sources.base_images, *sources.external_images}
    missing = sorted(required - declared.keys())
    parts = []
    if rows := [f'"{r}" = "{pinned_image(r)}"' for r in missing if "@sha256:" in r]:
        parts.append("Add under [metadata.ge.source_images]:\n" + "\n".join(rows))
    if unpinned := [r for r in missing if "@sha256:" not in r]:
        parts.append(f"Name by digest, then approve: {', '.join(unpinned)}.")
    if foreign := sorted(declared.keys() - required):
        parts.append(f"Remove the rows the task does not use: {', '.join(foreign)}.")
    return "\n".join(parts) or "Correct the recipe or the approval it names."


def _artifact(artifact: str | ArtifactConfig) -> str:
    """One declared artifact in words."""
    if isinstance(artifact, str):
        return artifact
    source = f" from {artifact.service}" if artifact.service else ""
    return f"{artifact.source}{source}"


def _grader(raw: dict[str, Any], config: TaskConfig) -> list[StartLine]:
    """Where grading runs and which files it is handed."""
    verifier = raw.get("verifier") or {}
    steps = raw.get("steps") or []
    separate = [
        step
        for step in steps or [{}]
        if step_verifier_separate(verifier, step.get("verifier", {}))
    ]
    if not separate:
        text = "The grader runs in the agents' container and reads their files there."
        return [_line(GRADER, text)]
    fix = "Add `artifacts` to task.toml, naming the files the grader reads."
    if steps:
        if empty := [s["name"] for s in separate if not feeds_verifier(raw, s)]:
            text = f"No files are handed to the grader of: {', '.join(empty)}."
            return [_line(GRADER, text, fix)]
        return [_line(GRADER, "Each separate grader is handed its step's files.")]
    handed = [_artifact(a) for a in config.artifacts]
    handed += [
        f"what `{c.command}` collects in {c.service}" for c in config.verifier.collect
    ]
    if not handed:
        return [_line(GRADER, "No files are handed to the grader.", fix)]
    return [_line(GRADER, f"A separate grader is handed: {'; '.join(handed)}.")]


def _strings(value: object) -> list[str]:
    """Every string inside a parsed Compose value."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        value = list(value.values())
    if not isinstance(value, list):
        return []
    return [text for item in value for text in _strings(item)]


def _named(config: TaskConfig, services: dict[str, dict[str, Any]]) -> list[_Named]:
    """The host variables task.toml's env tables and the Compose services name."""
    grader = config.verifier.environment
    tables = [config.environment.env, config.verifier.env, grader.env if grader else {}]
    named = [
        _Named(var, default, False)
        for table in tables
        for var, default in get_required_host_vars(table)
    ]
    for text in _strings(services):
        for match in _COMPOSE_VAR.finditer(text):
            var = match[1] or match[3]
            # Only a secret: Compose also interpolates paths and Harbor's own names.
            if var and sensitive(var):
                named.append(_Named(var, match[2], True))
    return named


async def _saved(
    session: AsyncSession, user_id: str, fillable: set[str]
) -> tuple[set[str], dict[str, str]]:
    """The task-secret names the reader has saved, and why each other one is not."""
    wanted: dict[str, TaskSecretProvider] = {
        var: row for var in fillable if (row := provider_for_env(var))
    }
    saved: set[str] = set()
    problems: dict[str, str] = {}
    if not wanted:
        return saved, problems
    credentials = await list_credentials(session, user_id=user_id)
    for var, row in wanted.items():
        try:
            task_secret_choice(credentials, var, row)
            saved.add(var)
        except TaskSecretMissing as exc:
            problems[var] = str(exc)
    return saved, problems


def _keys(
    named: list[_Named], saved: set[str], problems: dict[str, str]
) -> list[StartLine]:
    """The names the files use, grouped by where each value comes from."""
    by_var: dict[str, list[_Named]] = {}
    for item in named:
        by_var.setdefault(item.var, []).append(item)
    launch, filled, optional, missing = [], [], [], []
    for var, uses in sorted(by_var.items()):
        if var in SERVICE_CHANNEL_NAMES:
            launch.append(var)
        elif var in saved:
            filled.append(var)
        elif any(use.default is None for use in uses):
            missing.append((var, all(use.service for use in uses)))
        elif sensitive(var):
            optional.append(var)
    lines = []
    if launch:
        text = "Set by the run from your logins and judge, blank when it has none: "
        lines.append(_line(KEYS, f"{text}{', '.join(launch)}."))
    if filled:
        text = "Saved, filled from your Credentials: "
        lines.append(_line(KEYS, f"{text}{', '.join(filled)}."))
    if optional:
        text = "Optional, left at their default when not set: "
        if any(provider_for_env(var) for var in optional):
            text = "Optional (a saved token fills only a name with no default): "
        lines.append(_line(KEYS, f"{text}{', '.join(optional)}."))
    for var, service in missing:
        if problem := problems.get(var):
            fix = problem
        elif service:
            fix = (
                "A Compose service is given only the judge's login; give it a default."
            )
        else:
            fix = "The site cannot fill this name; give it a default in task.toml."
        lines.append(_line(KEYS, f"Missing: {var}.", fix))
    return lines or [_line(KEYS, "No key is named.")]

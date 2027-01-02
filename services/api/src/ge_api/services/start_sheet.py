"""A task's start sheet: what will start on the site and what is missing (ADR-0100).

Read from its files on each request; it is stored nowhere and refuses nothing.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import tomllib
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass
from typing import Any, cast
from uuid import UUID

import sqlalchemy as sa
from harbor.models.task.config import ArtifactConfig, TaskConfig
from harbor.utils.env import get_required_host_vars
from harbor.utils.env import is_sensitive_env_key as sensitive
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import Task
from ge_api.db.tables.jobs import HARBOR_RUN_KIND
from ge_api.schemas import StartLine
from ge_api.services.bundle_stream import store_streamed_bundle
from ge_api.services.credentials import (
    TaskSecretMissing,
    list_credentials,
    task_secret_choice,
)
from ge_api.services.image_bindings import registry_image_map
from ge_api.services.jobs import JobSubmissionRefused
from ge_api.services.owner_trust import (
    TASK_SECRET_REFUSAL,
    contributor_authored_lineage,
    raw_judge_credential_admitted_for_job,
)
from ge_api.services.sandbox import (
    GCPBATCH,
    _admission_images,
    _approved_sources,
    local_only_image_reason,
)
from ge_api.services.task_runtime import inspect_image_references
from ge_api.services.team_submission import unusable_team_fields
from ge_cli_core.harbor.task_identity import qualified_upload_toml
from ge_cli_core.models.job_env import JOB_ENV_SELECTOR_NAMES
from ge_cli_core.repo_manifest import (
    LAUNCHER,
    has_team,
    launcher_line,
    task_launcher,
)
from ge_cli_core.task_layout import feeds_verifier, step_verifier_separate
from ge_core.bundle import LegacyTarballBundle, admission_view, named_files
from ge_core.gcp_batch.runner import _resolve_compose_image_interpolation
from ge_core.gcp_batch.shape import ENVIRONMENT_COMPOSE, declared_task
from ge_core.harbor.image_sources import (
    ImageSourceError,
    ImageSources,
    declared_compose_builds,
    parse_compose,
)
from ge_core.harbor.source_approval import approval_difference, pinned_image
from ge_core.harbor.source_network import read_build_network_policy
from ge_core.harbor.task_env import (
    JUDGE_SELECTOR,
    SERVICE_CHANNEL_NAMES,
    RequiredVar,
    environment_fills,
    required_host_vars,
    verifier_fills,
)
from ge_core.harbor.team_contract import authored_workflow
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskVisibility
from ge_core.models.task_secrets import TaskSecretProvider, provider_for_env
from ge_core.ports.identity import Principal
from ge_core.ports.storage import ObjectStorage, StoredObject
from ge_core.task_resources import compose_demand, service_limits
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

#: The task.toml tables that name host variables, as a line says them.
_ENVIRONMENT = "[environment.env]"
_VERIFIER = "[verifier.env]"
_GRADER = "[verifier.environment.env]"


@dataclass(frozen=True)
class _Tables:
    """Every place a task names host variables, and the names launch must fill."""

    environment: dict[str, str]
    verifier: dict[str, str]
    grader: dict[str, str]
    services: dict[str, dict[str, Any]]
    required: tuple[RequiredVar, ...]


@dataclass(frozen=True)
class _Files:
    """What the files alone say; images and keys still need the catalog."""

    lines: list[StartLine]
    local_images: list[str]
    grader: list[StartLine]
    #: None when task.toml could not be read, so nothing is said about keys.
    tables: _Tables | None
    #: Qualified `(org, name)` from `task.toml`, or None when absent or invalid.
    task_identity: tuple[str, str] | None = None


async def stored_start_sheet(
    session: AsyncSession,
    user_id: str,
    storage: ObjectStorage,
    archive_digest: str,
    *,
    task_id: UUID,
) -> list[StartLine]:
    """The sheet of a stored task for one reader; a sheet that fails is one line."""
    try:
        async with admission_view(storage, archive_digest) as root:
            return await start_sheet(session, user_id, root, task_id=task_id)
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
    session: AsyncSession, principal: Principal, body: AsyncIterator[bytes]
) -> tuple[list[StartLine], list[str]]:
    """The sheet of a `.tar.gz` that is not uploaded, under an upload's own limits and
    path checks, and the files a stored copy's sheet reads that came empty."""
    held = _Held()
    sent = await store_streamed_bundle(cast(ObjectStorage, held), body)
    if held.size > MAX_EXPANDED_VIEW_BYTES:
        return _unread("TooLarge"), []
    files = {
        entry.path: held.blobs[entry.digest]
        for entry in sent.entries
        if entry.digest in held.blobs
    }
    try:
        root = ManifestPath(ManifestTree(sent.entries, files), "")
        named = await asyncio.to_thread(named_files, files)
        empty = sorted(name for name in named if files.get(name) == b"")
        return (
            await start_sheet(
                session,
                principal.user_id,
                root,
                uploader_id=principal.user_id,
                is_admin=principal.is_admin,
            ),
            empty,
        )
    except Exception as exc:
        return _unread(type(exc).__name__), []


def _unread(error: str) -> list[StartLine]:
    """The one line of a sheet that failed; only the error's type is logged, since a
    message can quote the task's files."""
    logger.warning("start sheet failed: %s", error)
    return [_line(CONTAINERS, "The start sheet could not be read from these files.")]


async def start_sheet(
    session: AsyncSession,
    user_id: str,
    root: TaskPath,
    *,
    uploader_id: str | None = None,
    task_id: UUID | None = None,
    is_admin: bool = False,
) -> list[StartLine]:
    """The sheet of the task at *root*; key state is *user_id*'s own."""
    files = await asyncio.to_thread(_read, root, uploader_id=uploader_id)
    published: list[StartLine] = []
    if files.local_images:
        # Review finding shown invalid (pass the task's id): both site launch paths
        # map images with no task id (`sandbox.py`, `registry_image_map`), so a
        # task-scoped lookup would name an image missing that launch finds.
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
    if files.tables is not None:
        fillable = {item.var for item in files.tables.required}
        unsent_identity = files.task_identity if uploader_id is not None else None
        saved, problems = await _saved(
            session,
            user_id,
            fillable,
            task_id=task_id,
            unsent_identity=unsent_identity,
            is_admin=is_admin,
        )
        keys = await asyncio.to_thread(_keys, files.tables, saved, problems)
    return [*files.lines, *published, *files.grader, *keys]


def _task_identity(raw: Mapping[str, Any]) -> tuple[str, str] | None:
    """Qualified `(org, name)` from parsed `task.toml`, or None when absent."""
    task = raw.get("task")
    qualified = task.get("name") if isinstance(task, Mapping) else None
    if not isinstance(qualified, str) or "/" not in qualified:
        return None
    org, _, name = qualified.partition("/")
    return (org, name) if org and name else None


def _line(heading: str, text: str, fix: str | None = None) -> StartLine:
    """One line of the sheet."""
    return StartLine(heading=heading, text=text, fix=fix)


def _read(root: TaskPath, *, uploader_id: str | None = None) -> _Files:
    """Everything the task's files say; CPU-bound, so callers run it in a thread."""
    launcher = (root / LAUNCHER / "start.sh").is_file()
    raw: dict[str, Any] = {}
    try:
        declaration = root / "task.toml"
        if uploader_id is not None:
            original = declaration.read_bytes()
            qualified = qualified_upload_toml(original, uploader_id)
            if qualified != original:
                declaration.write_bytes(qualified)
        text = declaration.read_text(encoding="utf-8")
        raw = tomllib.loads(text)
        config = TaskConfig.model_validate(raw)
    except ValueError as exc:
        lines = [_line(CONTAINERS, "Harbor cannot read task.toml.", _where(exc))]
        if launcher:
            lines.append(_line(**launcher_line(raw)))
        return _Files(lines, [], [], None)
    services = _services(root)
    images, local_images, sources = _images(root, config)
    grader = config.verifier.environment
    return _Files(
        [
            *_containers(root, config, services, sources),
            *_before_agents(
                config,
                launcher and task_launcher(raw, holds_start_sh=True) != "package",
            ),
            *([_line(**launcher_line(raw))] if launcher else []),
            *_agents(raw),
            *images,
        ],
        local_images,
        _grader(raw, config),
        _Tables(
            config.environment.env,
            config.verifier.env,
            grader.env if grader else {},
            services,
            required_host_vars(text),
        ),
        _task_identity(raw),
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


def _source(
    root: TaskPath, service: dict[str, Any], recipe: str | None
) -> tuple[str, str | None]:
    """What a Compose service runs, its build at *recipe* or its image, and the fix for
    a recipe the task does not hold."""
    if service.get("build") is None:
        image = service.get("image")
        return (f"image {image}" if image else "no image and no build"), None
    if recipe is None:
        text = "built from outside environment/"
        return text, "Move what it builds from into environment/."
    if (root / recipe).is_file():
        return f"built from {recipe}", None
    return f"built from {recipe}", f"{recipe} is not among the task's files; add it."


def _main_source(
    root: TaskPath,
    config: TaskConfig,
    main: dict[str, Any],
    recipe: str | None,
    sources: ImageSources | None,
) -> tuple[str, str | None]:
    """What `main` runs: on demand what launch read. Else, with `docker_image` set, a
    Compose image or that one, and Harbor builds nothing; without it, a build."""
    image = config.environment.docker_image
    if sources is not None:
        image = sources.image_services.get("environment/main")
    elif image:
        image = main.get("image") or image
    if image:
        return f"image {image}", None
    if main.get("build") is not None:
        return _source(root, main, recipe)
    if (root / "environment/Dockerfile").is_file():
        return "built from environment/Dockerfile", None
    return (
        "no docker_image and no environment/Dockerfile",
        "Set docker_image in [environment], or add environment/Dockerfile.",
    )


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
    if not isinstance(check, dict) or check.get("disable"):
        return False
    return check.get("test") != ["NONE"]


def _limits(name: str, service: dict[str, Any]) -> tuple[dict[str, object], list[str]]:
    """The limits Compose sets on a service, and the fix for ones launch cannot read."""
    try:
        return service_limits(service), []
    except ValueError as exc:
        return {}, [f"Correct {name}'s size: {exc}."]


def _containers(
    root: TaskPath,
    config: TaskConfig,
    services: dict[str, dict[str, Any]],
    sources: ImageSources | None,
) -> list[StartLine]:
    """One line per container; only a service beside `main` is asked for a size or a
    health check."""
    env = config.environment
    main = services.get("main", {})
    builds = declared_compose_builds({"environment": {"services": services}})
    recipes = {build.service: build.path for build in builds}
    source, fix = _main_source(root, config, main, recipes.get("main"), sources)
    limits, unread = _limits("main", main)
    fixes = [fix, *unread] if fix else unread
    # Harbor puts the task's Compose file after the sizes of task.toml.
    size = _size(
        limits.get("cpus", env.cpus),
        limits.get("memory", f"{env.memory_mb} MB" if env.memory_mb else None),
    )
    checked = env.healthcheck or _checked(main)
    lines = [
        _line(
            CONTAINERS,
            f"main: {source}; {size}; {_health(checked)}.",
            " ".join(fixes) or None,
        )
    ]
    unbounded = _unbounded(services)
    for name, service in services.items():
        if name == "main":
            continue
        source, fix = _source(root, service, recipes.get(name))
        limits, unread = _limits(name, service)
        fixes = [fix, *unread] if fix else unread
        checked = _checked(service)
        if name in unbounded:
            fixes.append(
                f"Set `cpus` and `mem_limit` on {name}, so the machine is sized for it."
            )
        if not checked:
            fixes.append(
                f"Add a `healthcheck` to {name}, so the agents wait until it is ready."
            )
        size = _size(limits.get("cpus"), limits.get("memory"))
        lines.append(
            _line(
                CONTAINERS,
                f"{name}: {source}; {size}; {_health(checked)}.",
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
    except (ValueError, OverflowError):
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
    text = "No start-up step is set ([environment.healthcheck])."
    fix = (
        "Put the preparation `start.sh` does in [environment.healthcheck] in task.toml."
    )
    return [_line(BEFORE_AGENTS, text, fix if launcher else None)]


def _agents(raw: dict[str, Any]) -> list[StartLine]:
    """Who starts and when; a member's prompt and command are never printed."""
    limit = declared_task(raw).agent_sec
    stop = ""
    if limit and raw.get("steps"):
        stop = f" The steps' agent time limits add up to {limit:g} s."
    elif limit:
        stop = f" They are stopped after {limit:g} s ([agent].timeout_sec)."
    if not has_team(raw):
        return [_line(AGENTS, "One agent, picked at launch." + stop)]
    try:
        team = authored_workflow(raw["metadata"]["team"])
    except ValidationError as exc:
        fix = "Remove or correct those fields in [metadata.team]."
        return [_line(AGENTS, unusable_team_fields(exc), fix)]
    members = team["members"]
    later = [m["name"] for m in members if m.get("start") == "on_message"]
    now = [m["name"] for m in members if m.get("start") != "on_message"]
    text = f"{len(members)} agent{'' if len(members) == 1 else 's'}."
    if now:
        text += f" Start now: {', '.join(now)}."
    if later:
        text += f" Start on their first message: {', '.join(later)}."
    if ends := team.get("ends_when"):
        text += f" ends_when: {', '.join(ends)}."
    return [_line(AGENTS, text + stop)]


def _images(
    root: TaskPath, config: TaskConfig
) -> tuple[list[StartLine], list[str], ImageSources | None]:
    """What launch's image checks say, the images that still need a copy, and the
    sources of a task built on demand."""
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
        return [_line(IMAGES, str(exc), fix)], [], None
    lines = [_line(IMAGES, f"Uses {', '.join(images)}.")] if images else []
    # On demand, launch pins each name with an approval row to that row's digest.
    pinned = _approvals(config) if sources else {}
    if unpinned := [r for r in images if "@sha256:" not in r and r not in pinned]:
        text = "No digest, so a later start can get a different image: "
        lines.append(_line(IMAGES, f"{text}{', '.join(unpinned)}."))
    if sources is None:
        return lines, local_images, None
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
    return lines, local_images, sources


def _approvals(config: TaskConfig) -> dict[str, Any]:
    """The rows of [metadata.ge.source_images], or none for a table that is no table."""
    declared = (config.metadata.get("ge") or {}).get("source_images")
    return declared if isinstance(declared, dict) else {}


def _approval_fix(config: TaskConfig, sources: ImageSources) -> str:
    """The approval rows to add, ready to paste, and the rows to remove."""
    missing, foreign = approval_difference(_approvals(config), sources)
    parts = []
    if rows := [f'"{r}" = "{pinned_image(r)}"' for r in missing if "@sha256:" in r]:
        parts.append("Add under [metadata.ge.source_images]:\n" + "\n".join(rows))
    if unpinned := [r for r in missing if "@sha256:" not in r]:
        parts.append(f"Name by digest, then approve: {', '.join(unpinned)}.")
    if foreign:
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


async def _task_secret_admitted(
    session: AsyncSession,
    user_id: str,
    *,
    task_id: UUID | None,
    unsent_identity: tuple[str, str] | None,
    is_admin: bool,
) -> bool:
    """Whether *user_id*'s saved task secrets may reach this stored or unsent task."""
    if task_id is not None:
        return await raw_judge_credential_admitted_for_job(
            session,
            submitted_by=user_id,
            kind=HARBOR_RUN_KIND,
            task_id=task_id,
        )
    if unsent_identity is None:
        return True
    org, name = unsent_identity
    stmt = sa.select(Task.forked_from_digest).where(Task.org == org, Task.name == name)
    if not is_admin:
        # Match `orgs.org_refusals`: non-admins only version their own fork lines.
        stmt = stmt.where(Task.contributor_id == user_id)
    parent = await session.scalar(stmt.order_by(Task.version.desc()).limit(1))
    return await contributor_authored_lineage(
        session,
        user_id=user_id,
        contributor_id=user_id,
        state=ReviewState.DRAFT,
        visibility=TaskVisibility.PRIVATE,
        forked_from_digest=parent,
    )


async def _saved(
    session: AsyncSession,
    user_id: str,
    fillable: set[str],
    *,
    task_id: UUID | None = None,
    unsent_identity: tuple[str, str] | None = None,
    is_admin: bool = False,
) -> tuple[set[str], dict[str, str]]:
    """The task-secret names the reader has saved, and why each other one is not."""
    wanted: dict[str, TaskSecretProvider] = {
        var: row for var in fillable if (row := provider_for_env(var))
    }
    saved: set[str] = set()
    problems: dict[str, str] = {}
    if not wanted:
        return saved, problems
    if not await _task_secret_admitted(
        session,
        user_id,
        task_id=task_id,
        unsent_identity=unsent_identity,
        is_admin=is_admin,
    ):
        return saved, dict.fromkeys(wanted, TASK_SECRET_REFUSAL)
    credentials = await list_credentials(session, user_id=user_id)
    for var, row in wanted.items():
        try:
            task_secret_choice(credentials, var, row)
            saved.add(var)
        except TaskSecretMissing as exc:
            problems[var] = str(exc)
    return saved, problems


class _Uses:
    """Each named variable by the state of each place that names it: one name can be
    saved for the grader and missing in Compose."""

    def __init__(self) -> None:
        """Nothing named yet."""
        self.run: dict[str, list[str]] = {}
        self.saved: dict[str, list[str]] = {}
        self.optional: dict[str, list[str]] = {}
        self.missing: dict[str, list[str]] = {}

    def add(self, state: dict[str, list[str]], var: str, place: str) -> None:
        """Put *var*, as *place* names it, under one of the four states."""
        places = state.setdefault(var, [])
        if place not in places:
            places.append(place)

    def unset(self, var: str, place: str, optional: bool) -> None:
        """A name nothing fills: missing, or optional, said only of a secret."""
        if not optional:
            self.add(self.missing, var, place)
        elif sensitive(var):
            self.add(self.optional, var, place)

    def names(self, state: dict[str, list[str]]) -> str:
        """The names under *state*, with their places for one that has two states."""
        states = (self.run, self.saved, self.optional, self.missing)
        return ", ".join(
            f"{var} (in {' and '.join(places)})"
            if sum(var in other for other in states) > 1
            else var
            for var, places in sorted(state.items())
        )


def _table_uses(uses: _Uses, tables: _Tables, process: Mapping[str, str]) -> None:
    """The names of task.toml's three env tables; *process* is what Harbor's own
    process gets from the reader's saved tokens."""
    for place, table in (
        (_ENVIRONMENT, tables.environment),
        (_GRADER, tables.grader),
    ):
        for var, default in get_required_host_vars(table):
            if var in process:
                uses.add(uses.saved, var, place)
            # Any other selector is set only by a run that picks it.
            elif var == JUDGE_SELECTOR or (
                default is not None and var in JOB_ENV_SELECTOR_NAMES
            ):
                uses.add(uses.run, var, place)
            else:
                uses.unset(var, place, default is not None)


def _verifier_uses(
    uses: _Uses,
    tables: _Tables,
    process: Mapping[str, str],
    secrets: Mapping[str, str],
) -> None:
    """The names of `[verifier.env]`, which `verifier_fills` fills by key."""
    fills, blank = verifier_fills(tables.required, {}, secrets)
    for key, value in tables.verifier.items():
        for var, default in get_required_host_vars({key: value}):
            if default is None:
                if key in fills:
                    uses.add(uses.saved, var, _VERIFIER)
                elif key in blank or var == JUDGE_SELECTOR:
                    uses.add(uses.run, var, _VERIFIER)
                else:
                    uses.unset(var, _VERIFIER, False)
            elif key in SERVICE_CHANNEL_NAMES or var in JOB_ENV_SELECTOR_NAMES:
                uses.add(uses.run, var, _VERIFIER)
            elif var in process:
                uses.add(uses.saved, var, _VERIFIER)
            else:
                uses.unset(var, _VERIFIER, True)


def _compose_uses(uses: _Uses, tables: _Tables, process: Mapping[str, str]) -> None:
    """The secrets environment/docker-compose.yaml names, looked up as launch does: the
    judge's names, then the process, then `[environment.env]`'s keys."""
    known = {
        key: _resolve_compose_image_interpolation(value, process)
        for key, value in tables.environment.items()
    }
    known.update(process)

    def report(var: str, operator: str | None) -> None:
        """Place one name Compose looks up."""
        # Only a secret: Compose also interpolates paths and Harbor's own names.
        if not sensitive(var):
            return
        if var in SERVICE_CHANNEL_NAMES:
            uses.add(uses.run, var, ENVIRONMENT_COMPOSE)
        elif known.get(var) or (var in known and operator != ":?"):
            return  # [environment.env] sets it, or its line there says Saved
        else:
            required = operator in (None, "?", ":?")
            uses.unset(var, ENVIRONMENT_COMPOSE, not required)

    for text in _strings(tables.services):
        _resolve_compose_image_interpolation(text, known, report)


def _missing_fix(var: str, place: str, problems: dict[str, str]) -> str:
    """What fills *var* where *place* names it."""
    if place == ENVIRONMENT_COMPOSE:
        return (
            "A Compose service gets only the judge's login and what [environment.env] "
            "sets; set it there or give it a default."
        )
    if place != _GRADER and var in problems:
        return problems[var]
    return "The site cannot fill this name here; give it a default in task.toml."


def _keys(
    tables: _Tables, saved: set[str], problems: dict[str, str]
) -> list[StartLine]:
    """The names the files use, grouped by where each value comes from."""
    secrets = dict.fromkeys(saved, "saved")
    process = environment_fills(tables.required, secrets)
    uses = _Uses()
    _table_uses(uses, tables, process)
    _verifier_uses(uses, tables, process, secrets)
    _compose_uses(uses, tables, process)
    lines = []
    if uses.run:
        text = "Set by the run from its judge, blank or at the default if it has none: "
        lines.append(_line(KEYS, f"{text}{uses.names(uses.run)}."))
    if uses.saved:
        text = "Saved, filled from your Credentials: "
        lines.append(_line(KEYS, f"{text}{uses.names(uses.saved)}."))
    if uses.optional:
        text = "Optional, left at their default when not set: "
        if any(provider_for_env(var) for var in uses.optional):
            text = "Optional (a saved token fills only a name with no default): "
        lines.append(_line(KEYS, f"{text}{uses.names(uses.optional)}."))
    for var, places in sorted(uses.missing.items()):
        fixes: dict[str, list[str]] = {}
        for place in places:
            fixes.setdefault(_missing_fix(var, place, problems), []).append(place)
        for fix, named in fixes.items():
            text = f"Missing: {var}, named in {' and '.join(named)}."
            lines.append(_line(KEYS, text, fix))
    return lines or [_line(KEYS, "No key is named.")]

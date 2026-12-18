"""Immutable execution requirements promoted from a task bundle."""

from __future__ import annotations

import re
import tomllib
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, field, replace
from typing import Any

from harbor.models.task.config import TaskConfig
from pydantic import ValidationError

from ge_cli_core.harbor.task_instruction import resolve_instruction_path
from ge_core.bundle import COMPOSE_FILENAMES, COMPOSE_FILES
from ge_core.gcp_batch.shape import declared_task
from ge_core.harbor.image_sources import (
    EXECUTED_COMPOSE_FILE,
    MAX_IMAGE_REFS,
    ImageReferenceBudgetError,
    ImageSourceError,
    UnresolvedComposeBuildArgument,
    charge_image_candidate,
    declared_compose_builds,
    dockerfile_bases,
    dockerfile_dependencies,
    dockerfile_from_instructions,
    image_policy,
    image_work_budget,
    inspect_image_sources,
    parse_compose,
    prebuilt_role_images,
    step_verifier_roles,
)
from ge_core.harbor.task_env import user_required_vars
from ge_core.task_tree import TaskPath


@dataclass(frozen=True, slots=True)
class DeclaredLimits:
    """What a bundle asks of a run, named for the `tasks` columns that hold it."""

    declared_agent_timeout_sec: float | None = None
    declared_cpus: int | None = None
    declared_memory_mb: int | None = None
    declared_gpus: int | None = None
    declared_mcp_servers: int | None = None
    declared_env_names: list[str] | None = None
    declared_instruction_bytes: int | None = None

    def retain(self, task: Any) -> None:
        """Write these limits onto *task*'s columns."""
        for column, value in asdict(self).items():
            setattr(task, column, value)


@dataclass(frozen=True, slots=True)
class TaskRuntimeRequirements:
    """What a bundle needs to run: its verifier mode, images and declared limits."""

    verifier_environment_mode: str
    has_explicit_steps: bool
    image_references: tuple[str, ...]
    image_policy: str | None = None
    declared_limits: DeclaredLimits = field(default_factory=DeclaredLimits)
    has_team: bool = False


@dataclass(frozen=True, slots=True)
class ComposeDockerfile:
    """Recipe text with the build options of one executing service."""

    text: str
    args: dict[str, str] | None
    target: Any
    path: TaskPath | None = None
    unset_args: frozenset[str] = frozenset()


#: Bumped when inspection learns a new source or fact; the worker's runtime sweep
#: re-inspects any task indexed under an older value.
RUNTIME_INDEX_REVISION = 2


def registry_digest_reference(reference: str) -> bool:
    """Whether a reference names a registry image by digest."""
    head = reference.split("/", 1)[0]
    return "/" in reference and ("." in head or ":" in head) and "@sha256:" in reference


def inspect_image_references(
    root: TaskPath, raw: dict[str, Any] | None = None, *, include_pinned: bool = False
) -> tuple[str, ...]:
    """Collect mutable or local image names from a task directory."""
    with image_work_budget():
        return _inspect_image_references(root, raw, include_pinned=include_pinned)


def _inspect_image_references(
    root: TaskPath, raw: dict[str, Any] | None = None, *, include_pinned: bool = False
) -> tuple[str, ...]:
    """Inspect task references inside the current task budget."""
    if raw is None:
        try:
            raw = tomllib.loads((root / "task.toml").read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError):
            raw = {}
    sources = inspect_image_sources(root) if (root / "task.toml").is_file() else None
    if sources is not None:
        return tuple(
            ref
            for ref in sources.external_images
            if include_pinned or not registry_digest_reference(ref)
        )
    compose = _compose_documents(root, raw)
    return image_references(
        raw,
        _dockerfile_texts(root, raw, compose),
        (),
        include_pinned=include_pinned,
        compose_roles=(
            (path.rpartition("/")[0], document)
            for path, document in compose.items()
            if path.endswith(f"/{EXECUTED_COMPOSE_FILE}")
        ),
    )


def _dockerfile_texts(
    root: TaskPath, raw: dict[str, Any], compose: Mapping[str, Mapping[str, Any]]
) -> dict[str, str | ComposeDockerfile]:
    """Dockerfile text keyed by role or `compose/<role>/<service>`."""
    roles = ("tests", "environment", *(role for role, _ in step_verifier_roles(raw)))
    texts: dict[TaskPath, str] = {}
    prebuilt = frozenset(prebuilt_role_images(raw))

    def read_recipe(path: TaskPath) -> str:
        """Decode each resolved recipe once during this inspection."""
        resolved = path.resolve()
        if resolved not in texts:
            texts[resolved] = path.read_text(encoding="utf-8")
        return texts[resolved]

    dockerfiles: dict[str, str | ComposeDockerfile] = {
        role: read_recipe(path)
        for role in roles
        if role not in prebuilt and (path := root / role / "Dockerfile").is_file()
    }
    for role in roles:
        document = compose.get(f"{role}/{EXECUTED_COMPOSE_FILE}")
        if document is None:
            continue
        for build in declared_compose_builds(
            {role: document}, skip_main_roles=prebuilt
        ):
            path = root / build.path
            if path.is_file() and path.resolve().is_relative_to(
                (root / role).resolve()
            ):
                if build.service == "main":
                    dockerfiles.pop(role, None)
                dockerfiles[f"compose/{role}/{build.service}"] = ComposeDockerfile(
                    read_recipe(path),
                    build.args,
                    build.target,
                    path.resolve(),
                    build.unset_args,
                )
    return dockerfiles


def _compose_documents(
    root: TaskPath, raw: dict[str, Any]
) -> dict[str, Mapping[str, Any]]:
    """Read and parse each root and declared step Compose file once."""
    names = [
        *COMPOSE_FILES,
        *(
            f"{role}/{name}"
            for role, _ in step_verifier_roles(raw)
            for name in COMPOSE_FILENAMES
        ),
    ]
    return {
        name: parse_compose((root / name).read_text(encoding="utf-8"))
        for name in dict.fromkeys(names)
        if (root / name).is_file()
    }


def compose_image_references(
    compose_files: Iterable[str | Mapping[str, Any]],
    *,
    skip_built: bool = False,
) -> list[str]:
    """`services.*.image` values from compose documents; malformed YAML is no image."""
    with image_work_budget():
        references: list[str] = []
        seen: set[str] = set()
        for ref in _iter_compose_image_references(compose_files, skip_built=skip_built):
            if ref not in seen and len(seen) >= MAX_IMAGE_REFS:
                raise ImageReferenceBudgetError("image reference count budget exceeded")
            seen.add(ref)
            references.append(ref)
        return references


def _iter_compose_image_references(
    compose_files: Iterable[str | Mapping[str, Any]], *, skip_built: bool = False
) -> Iterable[str]:
    """Yield bounded image references for executing services."""
    for document in compose_files:
        services = parse_compose(document).get("services")
        if not isinstance(services, dict):
            continue
        for service in services.values():
            image = service.get("image") if isinstance(service, dict) else None
            if isinstance(image, str) and image and not image.startswith("$"):
                if skip_built and service.get("build") is not None:
                    continue
                charge_image_candidate(image)
                yield image


def _from_instructions(dockerfile: str) -> list[re.Match[str]]:
    """Use the shared bounded FROM scanner for ordinary build fallback."""
    return dockerfile_from_instructions(dockerfile)


def _legacy_dockerfile_references(dockerfile: str) -> tuple[str, ...]:
    """Preserve permissive FROM scanning when a Dockerfile cannot be analyzed."""
    matches = _from_instructions(dockerfile)
    stages = {match.group(2).lower() for match in matches if match.group(2)}
    return tuple(
        reference
        for match in matches
        if (reference := match.group(1)).lower() not in stages
        and reference.lower() != "scratch"
        and not reference.startswith("$")
    )


def _compose_dockerfile_references(dockerfile: ComposeDockerfile) -> tuple[str, ...]:
    """Analyze a service's build, retaining the ordinary-task parse fallback."""
    if dockerfile.args is not None:
        try:
            return dockerfile_dependencies(
                dockerfile.text,
                dockerfile.args,
                target=dockerfile.target,
                unset_args=dockerfile.unset_args,
            )
        except (ImageReferenceBudgetError, UnresolvedComposeBuildArgument):
            raise
        except (ImageSourceError, ValueError):
            pass
    return _legacy_dockerfile_references(dockerfile.text)


def image_references(
    raw: dict[str, Any],
    dockerfiles: Mapping[str, str | ComposeDockerfile],
    compose_files: Iterable[str | Mapping[str, Any]] = (),
    *,
    include_pinned: bool = False,
    compose_roles: Iterable[tuple[str, Mapping[str, Any]]] = (),
) -> tuple[str, ...]:
    """Collect references from role Dockerfiles and per-service Compose builds."""
    with image_work_budget():
        return _image_references(
            raw, dockerfiles, compose_files, include_pinned, compose_roles
        )


def _image_references(
    raw: dict[str, Any],
    dockerfiles: Mapping[str, str | ComposeDockerfile],
    compose_files: Iterable[str | Mapping[str, Any]],
    include_pinned: bool,
    compose_roles: Iterable[tuple[str, Mapping[str, Any]]],
) -> tuple[str, ...]:
    """Collect distinct references without retaining unbounded candidates."""
    prebuilt = prebuilt_role_images(raw)
    references: dict[str, None] = {}

    def add(items: Iterable[str]) -> None:
        """Charge candidates before retaining distinct references."""
        for reference in items:
            charge_image_candidate(reference)
            if include_pinned or not registry_digest_reference(reference):
                if reference not in references and len(references) >= MAX_IMAGE_REFS:
                    raise ImageReferenceBudgetError(
                        "image reference count budget exceeded"
                    )
                references[reference] = None

    add(prebuilt.values())
    analyses: dict[tuple[Any, ...], tuple[str, ...]] = {}
    invalid_target = object()
    for role, dockerfile in dockerfiles.items():
        # Harbor pulls a set docker_image and never builds this Dockerfile
        # (`should_use_prebuilt_docker_image`; GE never sets force_build).
        if role in prebuilt:
            continue
        if isinstance(dockerfile, ComposeDockerfile):
            if dockerfile.path is None:
                add(_compose_dockerfile_references(dockerfile))
                continue
            args = (
                tuple(sorted(dockerfile.args.items()))
                if dockerfile.args is not None
                else None
            )
            target = (
                dockerfile.target
                if isinstance(dockerfile.target, str) or dockerfile.target is None
                else invalid_target
            )
            key = (dockerfile.path, args, target, dockerfile.unset_args)
            if key not in analyses:
                analyses[key] = _compose_dockerfile_references(dockerfile)
            add(analyses[key])
            continue
        add(dockerfile_bases(dockerfile))
    add(_iter_compose_image_references(compose_files))
    # Prebuilt skips explicit build; Compose up may pull or build sidecars, so
    # retain both their image tags and separately inventoried build bases.
    for role, document in compose_roles:
        add(
            _iter_compose_image_references((document,), skip_built=role not in prebuilt)
        )
    return tuple(references)


def _has_team(raw: Mapping[str, Any]) -> bool:
    """Discover a team by its frozen roster in task.toml."""
    metadata = raw.get("metadata")
    team = metadata.get("team") if isinstance(metadata, dict) else None
    return isinstance(team, dict) and bool(team.get("members"))


def inspect_task_runtime(
    root: TaskPath, *, references: tuple[str, ...] | None = None
) -> TaskRuntimeRequirements:
    """Read the small task files needed to admit remote execution."""
    task_toml = (root / "task.toml").read_text(encoding="utf-8")
    raw = tomllib.loads(task_toml)
    return TaskRuntimeRequirements(
        verifier_environment_mode=verifier_environment_mode(raw),
        has_explicit_steps=bool(raw.get("steps")),
        has_team=_has_team(raw),
        image_references=(
            inspect_image_references(root, raw) if references is None else references
        ),
        image_policy=image_policy(raw),
        declared_limits=declared_limits(root, task_toml, raw),
    )


def declared_limits(
    root: TaskPath, task_toml: str, raw: Mapping[str, Any]
) -> DeclaredLimits:
    """Limits as Harbor reads them, and the instruction's size from its manifest entry,
    since a fetched instruction would count against the bundle read limit."""
    instruction = resolve_instruction_path(root)
    known = DeclaredLimits(
        declared_env_names=user_required_vars(task_toml),
        declared_instruction_bytes=(
            instruction.stat().st_size if instruction is not None else None
        ),
    )
    try:
        task = TaskConfig.model_validate(raw)
    except ValidationError:
        return known
    return replace(
        known,
        declared_agent_timeout_sec=declared_task(raw).agent_sec or None,
        declared_cpus=task.environment.cpus,
        declared_memory_mb=task.environment.memory_mb,
        declared_gpus=task.environment.gpus,
        declared_mcp_servers=len(task.environment.mcp_servers),
    )


def verifier_environment_mode(raw: Mapping[str, Any]) -> str:
    """`separate` when task.toml asks for it or gives the verifier its own
    environment, else `shared`: where Harbor runs the task's verifier."""
    verifier = raw.get("verifier") or {}
    mode = verifier.get("environment_mode")
    if mode is None and verifier.get("environment") is not None:
        mode = "separate"
    return "separate" if mode == "separate" else "shared"


def inspect_task_runtime_files(
    task_toml: str,
    dockerfiles: Mapping[str, str | ComposeDockerfile],
    compose_files: Iterable[str] = (),
) -> TaskRuntimeRequirements:
    """Derive runtime requirements from the three small admission files."""
    raw = tomllib.loads(task_toml)
    return TaskRuntimeRequirements(
        verifier_environment_mode=verifier_environment_mode(raw),
        has_explicit_steps=bool(raw.get("steps")),
        has_team=_has_team(raw),
        image_references=image_references(raw, dockerfiles, compose_files),
        image_policy=image_policy(raw),
    )

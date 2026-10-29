"""Immutable execution requirements promoted from a task bundle."""

from __future__ import annotations

import re
import tomllib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from ge_core.bundle import COMPOSE_FILENAMES, COMPOSE_FILES
from ge_core.harbor.image_sources import (
    EXECUTED_COMPOSE_FILE,
    MAX_IMAGE_REFS,
    ImageReferenceBudgetError,
    ImageSourceError,
    declared_compose_builds,
    dockerfile_dependencies,
    dockerfile_instructions,
    image_policy,
    image_work_budget,
    inspect_image_sources,
    parse_compose,
    prebuilt_role_images,
    step_verifier_roles,
)
from ge_core.task_tree import TaskPath

_FROM = re.compile(
    r"^\s*FROM\s+(?:--platform=\S+\s+)?(\S+)(?:\s+AS\s+(\S+))?",
    re.IGNORECASE | re.MULTILINE,
)


@dataclass(frozen=True, slots=True)
class TaskRuntimeRequirements:
    verifier_environment_mode: str
    has_explicit_steps: bool
    image_references: tuple[str, ...]
    image_policy: str | None = None


@dataclass(frozen=True, slots=True)
class ComposeDockerfile:
    """Recipe text with the build options of one executing service."""

    text: str
    args: dict[str, str] | None
    target: Any
    path: TaskPath | None = None


def _registry_digest_reference(reference: str) -> bool:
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
            if include_pinned or not _registry_digest_reference(ref)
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

    def read_recipe(path: TaskPath) -> str:
        """Decode each resolved recipe once during this inspection."""
        resolved = path.resolve()
        if resolved not in texts:
            texts[resolved] = path.read_text(encoding="utf-8")
        return texts[resolved]

    dockerfiles: dict[str, str | ComposeDockerfile] = {
        role: read_recipe(path)
        for role in roles
        if (path := root / role / "Dockerfile").is_file()
    }
    prebuilt = frozenset(prebuilt_role_images(raw))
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
                    read_recipe(path), build.args, build.target, path.resolve()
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
                from ge_core.harbor.image_sources import _budget

                _budget().candidate(image)
                yield image


def _from_instructions(dockerfile: str) -> list[re.Match[str]]:
    """The `FROM` instructions; a heredoc body's `from pkg import name` or `FROM table`
    belongs to its RUN, and a Dockerfile that will not parse is read line by line."""
    try:
        matches = []
        for line in dockerfile_instructions(dockerfile):
            if match := _FROM.match(line):
                from ge_core.harbor.image_sources import _budget

                _budget().candidate(match.group(1))
                if match.group(2):
                    _budget().candidate(match.group(2))
                matches.append(match)
        return matches
    except ImageReferenceBudgetError:
        raise
    except (ImageSourceError, ValueError):
        matches = []
        for match in _FROM.finditer(dockerfile):
            from ge_core.harbor.image_sources import _budget

            _budget().candidate(match.group(1))
            if match.group(2):
                _budget().candidate(match.group(2))
            matches.append(match)
        return matches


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
                dockerfile.text, dockerfile.args, target=dockerfile.target
            )
        except ImageReferenceBudgetError:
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
    from ge_core.harbor.image_sources import _budget

    references: dict[str, None] = {}

    def add(items: Iterable[str]) -> None:
        """Charge candidates before retaining distinct references."""
        for reference in items:
            _budget().candidate(reference)
            if include_pinned or not _registry_digest_reference(reference):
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
            key = (dockerfile.path, args, target)
            if key not in analyses:
                analyses[key] = _compose_dockerfile_references(dockerfile)
            add(analyses[key])
            continue
        add(_legacy_dockerfile_references(dockerfile))
    add(_iter_compose_image_references(compose_files))
    for role, document in compose_roles:
        add(
            _iter_compose_image_references((document,), skip_built=role not in prebuilt)
        )
    return tuple(references)


def inspect_task_runtime(root: TaskPath) -> TaskRuntimeRequirements:
    """Read the small task files needed to admit remote execution."""
    task_toml = (root / "task.toml").read_text(encoding="utf-8")
    raw = tomllib.loads(task_toml)
    return TaskRuntimeRequirements(
        verifier_environment_mode=verifier_environment_mode(raw),
        has_explicit_steps=bool(raw.get("steps")),
        image_references=inspect_image_references(root, raw),
        image_policy=image_policy(raw),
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
        image_references=image_references(raw, dockerfiles, compose_files),
        image_policy=image_policy(raw),
    )

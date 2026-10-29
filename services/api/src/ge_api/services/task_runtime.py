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
    ImageSourceError,
    declared_compose_builds,
    dockerfile_dependencies,
    dockerfile_instructions,
    image_policy,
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
        (
            document
            for path, document in compose.items()
            if path.endswith(f"/{EXECUTED_COMPOSE_FILE}")
        ),
        include_pinned=include_pinned,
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
) -> list[str]:
    """`services.*.image` values from compose documents; malformed YAML is no image."""
    references: list[str] = []
    for document in compose_files:
        services = parse_compose(document).get("services")
        if not isinstance(services, dict):
            continue
        for service in services.values():
            image = service.get("image") if isinstance(service, dict) else None
            if isinstance(image, str) and image and not image.startswith("$"):
                references.append(image)
    return references


def _from_instructions(dockerfile: str) -> list[re.Match[str]]:
    """The `FROM` instructions; a heredoc body's `from pkg import name` or `FROM table`
    belongs to its RUN, and a Dockerfile that will not parse is read line by line."""
    try:
        return [
            m
            for line in dockerfile_instructions(dockerfile)
            if (m := _FROM.match(line))
        ]
    except (ImageSourceError, ValueError):
        return list(_FROM.finditer(dockerfile))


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
        except (ImageSourceError, ValueError):
            pass
    return _legacy_dockerfile_references(dockerfile.text)


def image_references(
    raw: dict[str, Any],
    dockerfiles: Mapping[str, str | ComposeDockerfile],
    compose_files: Iterable[str | Mapping[str, Any]] = (),
    *,
    include_pinned: bool = False,
) -> tuple[str, ...]:
    """Collect references from role Dockerfiles and per-service Compose builds."""
    prebuilt = prebuilt_role_images(raw)
    references = list(prebuilt.values())
    analyses: dict[tuple[Any, ...], tuple[str, ...]] = {}
    invalid_target = object()
    for role, dockerfile in dockerfiles.items():
        # Harbor pulls a set docker_image and never builds this Dockerfile
        # (`should_use_prebuilt_docker_image`; GE never sets force_build).
        if role in prebuilt:
            continue
        if isinstance(dockerfile, ComposeDockerfile):
            if dockerfile.path is None:
                references.extend(_compose_dockerfile_references(dockerfile))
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
            references.extend(analyses[key])
            continue
        references.extend(_legacy_dockerfile_references(dockerfile))
    references.extend(compose_image_references(compose_files))
    return tuple(
        reference
        for reference in dict.fromkeys(references)
        if include_pinned or not _registry_digest_reference(reference)
    )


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

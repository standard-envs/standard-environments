"""Immutable execution requirements promoted from a task bundle."""

from __future__ import annotations

import tomllib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from typing import Any

from ge_core.bundle import COMPOSE_FILES
from ge_core.harbor.image_sources import (
    ComposeBuild,
    compose_builds,
    dockerfile_bases,
    image_policy,
    inspect_image_sources,
    step_verifier_roles,
)
from ge_core.task_tree import TaskPath


@dataclass(frozen=True, slots=True)
class TaskRuntimeRequirements:
    verifier_environment_mode: str
    has_explicit_steps: bool
    image_references: tuple[str, ...]
    image_policy: str | None = None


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
    compose = _compose_files(root)
    return image_references(
        raw,
        _dockerfile_texts(root),
        compose.values(),
        built=_built_dockerfiles(root, compose),
        include_pinned=include_pinned,
    )


def _dockerfile_texts(root: TaskPath) -> dict[str, str]:
    """Each role's Dockerfile, keyed by the directory Harbor builds it from, a separate
    step verifier's `steps/<name>/tests` included."""
    try:
        raw = tomllib.loads((root / "task.toml").read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        raw = {}
    roles = ("tests", "environment", *(role for role, _ in step_verifier_roles(raw)))
    return {
        role: path.read_text(encoding="utf-8")
        for role in roles
        if (path := root / role / "Dockerfile").is_file()
    }


def _compose_files(root: TaskPath) -> dict[str, str]:
    """Each Compose file at the task root, by bundle path."""
    # Review (#1263): step verifiers' compose files are not read; no non-on_demand
    # catalog bundle has one (0 of 14,255 with a compose, 2026-10-28).
    return {
        name: (root / name).read_text(encoding="utf-8")
        for name in COMPOSE_FILES
        if (root / name).is_file()
    }


def _built_dockerfiles(
    root: TaskPath, compose: Mapping[str, str]
) -> list[tuple[ComposeBuild, str]]:
    """Each compose `build:` service with the text of the Dockerfile it builds."""
    built = []
    for path, text in compose.items():
        for build in compose_builds({path.split("/", 1)[0]: text}):
            dockerfile = root / build.dockerfile
            if dockerfile.is_file():
                built.append((build, dockerfile.read_text(encoding="utf-8")))
    return built


def compose_image_references(compose_files: Iterable[str]) -> list[str]:
    """`services.*.image` values from compose documents; malformed YAML is no image."""
    import yaml

    references: list[str] = []
    for text in compose_files:
        try:
            document = yaml.safe_load(text)
        except yaml.YAMLError:
            continue
        services = document.get("services") if isinstance(document, dict) else None
        if not isinstance(services, dict):
            continue
        for service in services.values():
            image = service.get("image") if isinstance(service, dict) else None
            if isinstance(image, str) and image and not image.startswith("$"):
                references.append(image)
    return references


def image_references(
    raw: dict[str, Any],
    dockerfiles: Mapping[str, str],
    compose_files: Iterable[str] = (),
    *,
    built: Iterable[tuple[ComposeBuild, str]] = (),
    include_pinned: bool = False,
) -> tuple[str, ...]:
    """Runtime image references from already-read task files: role `dockerfiles` by
    directory, and `built` (a compose build and its Dockerfile), always built."""
    references: list[str] = []
    verifier = raw.get("verifier")
    verifier_environment = (
        verifier.get("environment") if isinstance(verifier, dict) else None
    )
    prebuilt: set[str] = set()
    for role, environment in (
        ("environment", raw.get("environment")),
        ("tests", verifier_environment),
        *step_verifier_roles(raw),
    ):
        if isinstance(environment, dict):
            image = environment.get("docker_image")
            if isinstance(image, str) and image:
                references.append(image)
                prebuilt.add(role)
    for role, dockerfile in dockerfiles.items():
        # Harbor pulls a set docker_image and never builds this Dockerfile
        # (`should_use_prebuilt_docker_image`; GE never sets force_build).
        if role in prebuilt:
            continue
        references.extend(dockerfile_bases(dockerfile))
    for build, dockerfile in built:
        references.extend(dockerfile_bases(dockerfile, build.args, build.target))
    references.extend(compose_image_references(compose_files))
    return tuple(
        reference
        for reference in dict.fromkeys(references)
        if include_pinned or not _registry_digest_reference(reference)
    )


def inspect_task_runtime(root: TaskPath) -> TaskRuntimeRequirements:
    """Read the small task files needed to admit remote execution."""
    task_toml = (root / "task.toml").read_text(encoding="utf-8")
    compose = _compose_files(root)
    requirements = inspect_task_runtime_files(
        task_toml, _dockerfile_texts(root), compose.values()
    )
    return replace(requirements, image_references=inspect_image_references(root))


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
    dockerfiles: Mapping[str, str],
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

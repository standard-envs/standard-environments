"""Immutable execution requirements promoted from a task bundle."""

from __future__ import annotations

import re
import tomllib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from typing import Any

from ge_core.bundle import COMPOSE_FILES
from ge_core.harbor.image_sources import image_policy, inspect_image_sources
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
    return image_references(
        raw,
        _dockerfile_texts(root),
        _compose_texts(root),
        include_pinned=include_pinned,
    )


def _dockerfile_texts(root: TaskPath) -> dict[str, str]:
    """Each role's Dockerfile, keyed by the directory Harbor builds it from."""
    return {
        role: path.read_text(encoding="utf-8")
        for role in ("tests", "environment")
        if (path := root / role / "Dockerfile").is_file()
    }


def _compose_texts(root: TaskPath) -> list[str]:
    """The text of each Compose file at the task root."""
    return [
        (root / name).read_text(encoding="utf-8")
        for name in COMPOSE_FILES
        if (root / name).is_file()
    ]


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


def harbor_built_images(root: TaskPath) -> list[str]:
    """What Harbor itself would build for this task: each role's Dockerfile with no
    `docker_image` set, and each compose service with a `build` key."""
    import yaml

    try:
        raw = tomllib.loads((root / "task.toml").read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        raw = {}
    verifier = raw.get("verifier")
    sections = {
        "environment": raw.get("environment"),
        "tests": verifier.get("environment") if isinstance(verifier, dict) else None,
    }
    built = [
        f"{role}/Dockerfile"
        for role in _dockerfile_texts(root)
        if not (
            isinstance(section := sections.get(role), dict)
            and isinstance(section.get("docker_image"), str)
            and section["docker_image"]
        )
    ]
    for text in _compose_texts(root):
        try:
            document = yaml.safe_load(text)
        except yaml.YAMLError:
            continue
        services = document.get("services") if isinstance(document, dict) else None
        for name, service in (
            (services or {}).items() if isinstance(services, dict) else ()
        ):
            if isinstance(service, dict) and "build" in service:
                built.append(f"compose service {name}")
    return built


def image_references(
    raw: dict[str, Any],
    dockerfiles: Mapping[str, str],
    compose_files: Iterable[str] = (),
    *,
    include_pinned: bool = False,
) -> tuple[str, ...]:
    """Collect runtime image references from already-read task files.
    `dockerfiles` maps a role directory (`tests`, `environment`) to its Dockerfile."""
    references: list[str] = []
    verifier = raw.get("verifier")
    verifier_environment = (
        verifier.get("environment") if isinstance(verifier, dict) else None
    )
    prebuilt: set[str] = set()
    for role, environment in (
        ("environment", raw.get("environment")),
        ("tests", verifier_environment),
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
        matches = list(_FROM.finditer(dockerfile))
        stages = {match.group(2).lower() for match in matches if match.group(2)}
        references.extend(
            reference
            for match in matches
            if (reference := match.group(1)).lower() not in stages
            and reference.lower() != "scratch"
            and not reference.startswith("$")
        )
    references.extend(compose_image_references(compose_files))
    return tuple(
        reference
        for reference in dict.fromkeys(references)
        if include_pinned or not _registry_digest_reference(reference)
    )


def inspect_task_runtime(root: TaskPath) -> TaskRuntimeRequirements:
    """Read the small task files needed to admit remote execution."""
    task_toml = (root / "task.toml").read_text(encoding="utf-8")
    requirements = inspect_task_runtime_files(
        task_toml, _dockerfile_texts(root), _compose_texts(root)
    )
    return replace(requirements, image_references=inspect_image_references(root))


def inspect_task_runtime_files(
    task_toml: str, dockerfiles: Mapping[str, str], compose_files: Iterable[str] = ()
) -> TaskRuntimeRequirements:
    """Derive runtime requirements from the three small admission files."""
    raw = tomllib.loads(task_toml)
    verifier = raw.get("verifier") or {}
    mode = verifier.get("environment_mode")
    if mode is None and verifier.get("environment") is not None:
        mode = "separate"
    return TaskRuntimeRequirements(
        verifier_environment_mode="separate" if mode == "separate" else "shared",
        has_explicit_steps=bool(raw.get("steps")),
        image_references=image_references(raw, dockerfiles, compose_files),
        image_policy=image_policy(raw),
    )

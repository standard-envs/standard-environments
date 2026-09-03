"""Immutable execution requirements promoted from a task bundle."""

from __future__ import annotations

import re
import tomllib
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_FROM = re.compile(
    r"^\s*FROM\s+(?:--platform=\S+\s+)?(\S+)(?:\s+AS\s+(\S+))?",
    re.IGNORECASE | re.MULTILINE,
)


@dataclass(frozen=True, slots=True)
class TaskRuntimeRequirements:
    verifier_environment_mode: str
    has_explicit_steps: bool
    image_references: tuple[str, ...]


def _registry_digest_reference(reference: str) -> bool:
    head = reference.split("/", 1)[0]
    return "/" in reference and ("." in head or ":" in head) and "@sha256:" in reference


def inspect_image_references(
    root: Path, raw: dict[str, Any] | None = None
) -> tuple[str, ...]:
    """Collect mutable or local image names from a task directory."""
    if raw is None:
        try:
            raw = tomllib.loads((root / "task.toml").read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError):
            raw = {}
    dockerfiles = (
        path.read_text(encoding="utf-8")
        for path in (root / "tests" / "Dockerfile", root / "environment" / "Dockerfile")
        if path.is_file()
    )
    return image_references(raw, dockerfiles)


def image_references(
    raw: dict[str, Any], dockerfiles: Iterable[str]
) -> tuple[str, ...]:
    """Collect runtime image references from already-read task files."""
    references: list[str] = []
    verifier = raw.get("verifier")
    verifier_environment = (
        verifier.get("environment") if isinstance(verifier, dict) else None
    )
    for environment in (raw.get("environment"), verifier_environment):
        if isinstance(environment, dict):
            image = environment.get("docker_image")
            if isinstance(image, str) and image:
                references.append(image)
    for dockerfile in dockerfiles:
        matches = list(_FROM.finditer(dockerfile))
        stages = {match.group(2).lower() for match in matches if match.group(2)}
        references.extend(
            reference
            for match in matches
            if (reference := match.group(1)).lower() not in stages
            and reference.lower() != "scratch"
            and not reference.startswith("$")
        )
    return tuple(
        reference
        for reference in dict.fromkeys(references)
        if not _registry_digest_reference(reference)
    )


def inspect_task_runtime(root: Path) -> TaskRuntimeRequirements:
    """Read the small task files needed to admit remote execution."""
    task_toml = (root / "task.toml").read_text(encoding="utf-8")
    dockerfiles = [
        path.read_text(encoding="utf-8")
        for path in (root / "tests" / "Dockerfile", root / "environment" / "Dockerfile")
        if path.is_file()
    ]
    return inspect_task_runtime_files(task_toml, dockerfiles)


def inspect_task_runtime_files(
    task_toml: str, dockerfiles: Iterable[str]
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
        image_references=image_references(raw, dockerfiles),
    )

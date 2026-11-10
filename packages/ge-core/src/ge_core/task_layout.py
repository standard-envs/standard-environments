"""Shared task paths and bounded step-file enumeration."""

from __future__ import annotations

import tomllib
from collections.abc import Iterable, Mapping
from pathlib import Path, PurePosixPath
from typing import Any

STEPS_DIR = "steps"
MAX_DECLARED_STEPS = 256
COMPOSE_FILES: tuple[str, ...] = (
    "environment/docker-compose.yaml",
    "environment/docker-compose.yml",
    "tests/docker-compose.yaml",
    "tests/docker-compose.yml",
)
COMPOSE_FILENAMES: tuple[str, ...] = tuple(
    dict.fromkeys(PurePosixPath(path).name for path in COMPOSE_FILES)
)
STEP_COMPOSE_FILES: tuple[str, ...] = tuple(
    f"steps/*/tests/{name}" for name in COMPOSE_FILENAMES
)
STEP_BUILD_FILES: tuple[str, ...] = ("steps/*/tests/Dockerfile",)
MAX_STEP_COMPOSE_BYTES = 64 * 1024


def declared_step_names(task_toml: Mapping[str, Any]) -> list[str]:
    """Return declared step names, or a malformed marker for invalid input."""
    if STEPS_DIR not in task_toml:
        return []
    steps = task_toml[STEPS_DIR]
    if not isinstance(steps, list) or len(steps) > MAX_DECLARED_STEPS:
        return [""]
    names = [
        s["name"] if isinstance(s, Mapping) and isinstance(s.get("name"), str) else ""
        for s in steps
    ]
    return names if len(set(names)) == len(names) else [""]


def is_step_name(name: str) -> bool:
    """Accept one bounded path component within the steps directory."""
    return (
        name not in {"", ".", ".."}
        and "\0" not in name
        and len(name.encode("utf-8", errors="replace")) <= 255
        and Path(name).parts == (name,)
    )


def step_verifier_separate(
    task_verifier: Mapping[str, Any], step_verifier: Mapping[str, Any]
) -> bool:
    """Whether a step's verifier runs in its own environment, as Harbor resolves
    it: the step's mode or environment, then the task's."""
    for verifier in (step_verifier, task_verifier):
        mode = verifier.get("environment_mode")
        if mode is not None:
            return mode == "separate"
        if verifier.get("environment") is not None:
            return True
    return False


def step_files(task_toml: bytes, patterns: Iterable[str]) -> tuple[str, ...] | None:
    """Each declared step's paths: None for a malformed list, () for unreadable TOML."""
    try:
        names = declared_step_names(tomllib.loads(task_toml.decode("utf-8")))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError):
        return ()
    # Findings shown invalid (PR 1700): no step cap here; files keep their 64 KiB cap
    # and MAX_DECLARED_STEPS bounds the list. A view passes 1,024 files only if ~250
    # steps each ship both Compose names or their own recipe; no stored task has step
    # Compose (refused past 32 steps until PR 1700); the 177-step OCR task reads 182.
    if not all(map(is_step_name, names)):
        return None
    return tuple(pattern.replace("*", name) for name in names for pattern in patterns)


def step_compose_files(task_toml: bytes) -> tuple[str, ...] | None:
    """Return Compose paths for every declared step; None for a malformed step list."""
    return step_files(task_toml, STEP_COMPOSE_FILES)

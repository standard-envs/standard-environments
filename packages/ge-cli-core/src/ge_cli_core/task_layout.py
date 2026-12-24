"""Shared task paths and bounded step-file enumeration."""

from __future__ import annotations

import re
import tomllib
from collections.abc import Iterable, Mapping
from pathlib import Path, PurePosixPath
from typing import Any

#: The `[metadata.ge] image_policy` that builds each image from its recipe per trial.
IMAGE_POLICY_ON_DEMAND = "on_demand"

STEPS_DIR = "steps"
#: Reject oversized bundles before reading them into memory; shared by API and CLI.
MAX_BUNDLE_BYTES = 256 * 1024 * 1024
#: The most an upload may unpack to; a gzip bomb stops here.
MAX_BUNDLE_DECOMPRESSED_BYTES = 2 * 1024**3
#: The most entries an upload may hold, the per-task limit dataset import applies;
#: every step ships its own instruction.md, so no valid task declares more steps.
MAX_BUNDLE_ENTRIES = 100_000
#: Files stock Harbor requires of every task folder.
REQUIRED_TASK_FILES: tuple[str, ...] = ("task.toml", "instruction.md")
#: Harbor injects a folder only when it holds this file (`harbor/skills.py`).
SKILL_FILE = "SKILL.md"
#: An overlay's cap, packed or unpacked; a code-review plugin's nine folders are 2 MiB.
MAX_SKILL_OVERLAY_BYTES = 64 * 1024 * 1024
#: One plain folder name of a skill overlay: no separators, no leading dot.
_SKILL_FOLDER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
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


def is_skill_folder(name: str) -> bool:
    """Whether *name* is one plain folder name a skill overlay may hold."""
    return _SKILL_FOLDER.fullmatch(name) is not None and ".." not in name


def declared_step_names(task_toml: Mapping[str, Any]) -> list[str]:
    """Return declared step names, or a malformed marker for invalid input, including
    a list longer than any bundle could hold (`MAX_BUNDLE_ENTRIES`)."""
    if STEPS_DIR not in task_toml:
        return []
    steps = task_toml[STEPS_DIR]
    # Review (PR 1712): uploads refuse a task.toml over 256 KiB (at most ~13,000
    # steps, 0.9 s in parse_bundle); dataset import, whose tasks may reach 8 GiB,
    # took 7.5 s for 100,000 steps with no step files, so no tighter bound is set.
    if not isinstance(steps, list) or len(steps) > MAX_BUNDLE_ENTRIES:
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


def feeds_verifier(config: Mapping[str, Any], step: Mapping[str, Any]) -> bool:
    """True when the task or step declares `artifacts` or a verifier collect hook."""
    return any(
        table.get("artifacts") or table.get("verifier", {}).get("collect")
        for table in (config, step)
    )


def step_files(task_toml: bytes, patterns: Iterable[str]) -> tuple[str, ...] | None:
    """Each declared step's paths: None for a malformed list, () for unreadable TOML."""
    try:
        names = declared_step_names(tomllib.loads(task_toml.decode("utf-8")))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError):
        return ()
    # Each file keeps 64 KiB and a view 64 MiB; declared_step_names bounds the list.
    if not all(map(is_step_name, names)):
        return None
    return tuple(pattern.replace("*", name) for name in names for pattern in patterns)


def step_compose_files(task_toml: bytes) -> tuple[str, ...] | None:
    """Return Compose paths for every declared step; None for a malformed step list."""
    return step_files(task_toml, STEP_COMPOSE_FILES)

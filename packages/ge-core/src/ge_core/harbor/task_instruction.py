"""Where a Harbor task keeps its instruction: the root file, or per declared step."""

from __future__ import annotations

import tomllib
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

ROOT_INSTRUCTION = "instruction.md"
STEPS_DIR = "steps"
MAX_DECLARED_STEPS = 256


def ordered_step_names(names: Iterable[str]) -> list[str]:
    """Step directory names in the order 'first step' is defined by.

    Mirrors build-admission-receipt (sorted); Harbor's declared [[steps]] order
    needs the producer changed in the same step, and aspi's two agree today.
    """
    return sorted(names)


def declared_step_names(task_toml: Mapping[str, Any]) -> list[str]:
    """Names of the `[[steps]]` a task.toml declares.

    A malformed declaration (not a list, nameless, duplicated, over the cap)
    yields "" so the instruction check fails instead of reading nothing.
    """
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
    """A single path component: nothing that could leave the steps directory."""
    return (
        name not in {"", ".", ".."} and "\0" not in name and Path(name).parts == (name,)
    )


def read_task_toml(task_dir: Path) -> dict[str, Any]:
    """The parsed task.toml, or {} when it is absent or unreadable."""
    try:
        return tomllib.loads((task_dir / "task.toml").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _regular(path: Path) -> Path | None:
    """The path when it is a regular file and not itself a symlink."""
    return path if path.is_file() and not path.is_symlink() else None


def _step_instruction(task_dir: Path, name: str) -> Path | None:
    """The step's instruction file, never through or as a symlink."""
    if not is_step_name(name):
        return None
    steps = task_dir / STEPS_DIR
    step = steps / name
    if steps.is_symlink() or step.is_symlink():
        return None
    path = step / ROOT_INSTRUCTION
    return _regular(path)


def declared_instruction_paths(
    task_dir: Path, task_toml: Mapping[str, Any] | None = None
) -> list[Path | None]:
    """What Harbor reads: every declared step's instruction, else the root file.

    A missing file is None so callers can tell which instruction is absent.
    """
    toml = read_task_toml(task_dir) if task_toml is None else task_toml
    names = declared_step_names(toml)
    if names:
        return [_step_instruction(task_dir, name) for name in names]
    root = task_dir / ROOT_INSTRUCTION
    return [_regular(root)]


def has_required_instruction(
    task_dir: Path, task_toml: Mapping[str, Any] | None = None
) -> bool:
    return all(
        path is not None for path in declared_instruction_paths(task_dir, task_toml)
    )


def resolve_instruction_path(task_dir: Path) -> Path | None:
    """The first declared step's instruction, else the root file; None if absent.

    Harbor ignores a root instruction.md once steps are declared.
    """
    names = ordered_step_names(declared_step_names(read_task_toml(task_dir)))
    if names:
        return _step_instruction(task_dir, names[0])
    root = task_dir / ROOT_INSTRUCTION
    return _regular(root)

"""Where a Harbor task keeps its instruction: the root file, or per declared step."""

from __future__ import annotations

import tomllib
from collections.abc import Iterable, Mapping
from typing import Any

from ge_core.task_layout import MAX_DECLARED_STEPS as MAX_DECLARED_STEPS
from ge_core.task_layout import STEPS_DIR as STEPS_DIR
from ge_core.task_layout import declared_step_names as declared_step_names
from ge_core.task_layout import is_step_name as is_step_name
from ge_core.task_tree import TaskPath

ROOT_INSTRUCTION = "instruction.md"
MAX_TASK_TOML_BYTES = 1024 * 1024


def ordered_step_names(names: Iterable[str]) -> list[str]:
    """Step directory names in the order 'first step' is defined by.

    Mirrors build-admission-receipt (sorted); Harbor's declared [[steps]] order
    needs the producer changed in the same step, and aspi's two agree today.
    """
    return sorted(names)


def read_task_toml(task_dir: TaskPath) -> dict[str, Any]:
    """The parsed task.toml; {} if absent, a malformed-steps marker if oversized."""
    try:
        with (task_dir / "task.toml").open("rb") as handle:
            raw = handle.read(MAX_TASK_TOML_BYTES + 1)
        if len(raw) > MAX_TASK_TOML_BYTES:
            return {STEPS_DIR: "task.toml exceeds the size cap"}
        return tomllib.loads(raw.decode("utf-8"))
    except (OSError, ValueError):
        return {}


def _regular[P: TaskPath](path: P) -> P | None:
    """The path when it is a regular file and not itself a symlink."""
    return path if path.is_file() and not path.is_symlink() else None


def _step_instruction[P: TaskPath](task_dir: P, name: str) -> P | None:
    """The step's instruction file, never through or as a symlink."""
    if not is_step_name(name):
        return None
    steps = task_dir / STEPS_DIR
    step = steps / name
    if steps.is_symlink() or step.is_symlink():
        return None
    path = step / ROOT_INSTRUCTION
    return _regular(path)


def declared_instruction_paths[P: TaskPath](
    task_dir: P, task_toml: Mapping[str, Any] | None = None
) -> list[P | None]:
    """Every declared step's instruction, else the root file; None if absent."""
    toml = read_task_toml(task_dir) if task_toml is None else task_toml
    names = declared_step_names(toml)
    if names:
        return [_step_instruction(task_dir, name) for name in names]
    root = task_dir / ROOT_INSTRUCTION
    return [_regular(root)]


def has_required_instruction(
    task_dir: TaskPath, task_toml: Mapping[str, Any] | None = None
) -> bool:
    """Whether every instruction the task declares exists in *task_dir*."""
    return all(
        path is not None for path in declared_instruction_paths(task_dir, task_toml)
    )


def resolve_instruction_path[P: TaskPath](task_dir: P) -> P | None:
    """The first declared step's instruction (the root only if none declared)."""
    names = ordered_step_names(declared_step_names(read_task_toml(task_dir)))
    if names:
        return _step_instruction(task_dir, names[0])
    root = task_dir / ROOT_INSTRUCTION
    return _regular(root)

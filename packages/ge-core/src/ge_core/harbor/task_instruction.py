"""Where a Harbor task keeps its instruction: the root file, or per step."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

ROOT_INSTRUCTION = "instruction.md"
STEPS_DIR = "steps"


def ordered_step_names(names: Iterable[str]) -> list[str]:
    """Step directory names in the order 'first step' is defined by.

    Mirrors build-admission-receipt (sorted); Harbor's declared [[steps]] order
    needs the producer changed in the same step, and aspi's two agree today.
    """
    return sorted(names)


def step_instruction_paths(task_dir: Path) -> list[Path]:
    """Every `steps/<name>/instruction.md` that is a file, first step first."""
    steps = task_dir / STEPS_DIR
    if not steps.is_dir():
        return []
    names = ordered_step_names(child.name for child in steps.iterdir())
    paths = (steps / name / ROOT_INSTRUCTION for name in names)
    return [path for path in paths if path.is_file()]


def resolve_instruction_path(task_dir: Path) -> Path | None:
    """The root `instruction.md`, else the first step's; None when neither exists."""
    root = task_dir / ROOT_INSTRUCTION
    if root.is_file():
        return root
    steps = step_instruction_paths(task_dir)
    return steps[0] if steps else None


def has_required_instruction(task_dir: Path, task_toml: Mapping[str, Any]) -> bool:
    """Harbor's rule: a root file, or an instruction for every declared `[[steps]]`."""
    if (task_dir / ROOT_INSTRUCTION).is_file():
        return True
    steps = task_toml.get(STEPS_DIR)
    names = (
        [s.get("name") for s in steps if isinstance(s, Mapping)]
        if isinstance(steps, list)
        else []
    )
    return bool(names) and all(
        isinstance(name, str)
        and (task_dir / STEPS_DIR / name / ROOT_INSTRUCTION).is_file()
        for name in names
    )

from __future__ import annotations

from pathlib import Path

import pytest

from ge_core.harbor.task_instruction import resolve_instruction_path
from ge_core.taxonomy_evidence import (
    TaxonomyEvidenceError,
    taxonomy_evidence_from_bundle,
)


def _task(root: Path, *, root_text: str | None, steps: dict[str, str]) -> Path:
    root.mkdir(parents=True)
    (root / "task.toml").write_text('[task]\nname = "o/t"\n')
    if root_text is not None:
        (root / "instruction.md").write_text(root_text)
    for name, text in steps.items():
        (root / "steps" / name).mkdir(parents=True)
        (root / "steps" / name / "instruction.md").write_text(text)
    return root


def _evidence(bundle: Path) -> str:
    return taxonomy_evidence_from_bundle(
        bundle, task_id="t", benchmark_id="b", title="T", summary="S"
    ).instructions


def test_single_step_task_resolves_its_root_instruction(tmp_path: Path) -> None:
    task = _task(tmp_path / "t", root_text="root", steps={"a": "step"})

    assert resolve_instruction_path(task) == task / "instruction.md"
    assert _evidence(task) == "root"


def test_multi_step_task_resolves_the_first_sorted_step(tmp_path: Path) -> None:
    task = _task(tmp_path / "t", root_text=None, steps={"b": "second", "a": "first"})

    assert resolve_instruction_path(task) == task / "steps" / "a" / "instruction.md"
    assert _evidence(task) == "first"


def test_a_task_with_no_instruction_resolves_nothing(tmp_path: Path) -> None:
    task = _task(tmp_path / "t", root_text=None, steps={})
    (task / "steps" / "a").mkdir(parents=True)

    assert resolve_instruction_path(task) is None
    with pytest.raises(TaxonomyEvidenceError):
        _evidence(task)

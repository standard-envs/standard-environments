from __future__ import annotations

from pathlib import Path

import pytest

from ge_cli_core.harbor.task_instruction import (
    declared_instruction_paths,
    has_required_instruction,
    resolve_instruction_path,
)
from ge_core.taxonomy_evidence import (
    TaxonomyEvidenceError,
    taxonomy_evidence_from_bundle,
)


def _task(root: Path, *, root_text: str | None, steps: dict[str, str]) -> Path:
    root.mkdir(parents=True)
    declared = "".join(f'[[steps]]\nname = "{name}"\n' for name in steps)
    (root / "task.toml").write_text('[task]\nname = "o/t"\n' + declared)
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
    task = _task(tmp_path / "t", root_text="root", steps={})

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


def test_undeclared_step_files_are_not_a_tasks_instruction(tmp_path: Path) -> None:
    task = _task(tmp_path / "t", root_text=None, steps={})
    (task / "steps" / "old").mkdir(parents=True)
    (task / "steps" / "old" / "instruction.md").write_text("stray")

    assert resolve_instruction_path(task) is None
    assert not has_required_instruction(task)


def test_a_root_file_does_not_stand_in_for_a_missing_declared_step(
    tmp_path: Path,
) -> None:
    task = _task(tmp_path / "t", root_text="leftover", steps={"a": "one", "b": "two"})
    assert has_required_instruction(task)

    (task / "steps" / "b" / "instruction.md").unlink()

    assert not has_required_instruction(task)


def test_a_symlinked_step_directory_is_not_followed(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "instruction.md").write_text("secret")
    task = _task(tmp_path / "t", root_text=None, steps={})
    (task / "task.toml").write_text('[[steps]]\nname = "a"\n')
    (task / "steps").mkdir()
    (task / "steps" / "a").symlink_to(outside, target_is_directory=True)

    assert resolve_instruction_path(task) is None
    assert not has_required_instruction(task)


@pytest.mark.parametrize("name", ["../outside", "ABS", "a/b", ".."])
def test_a_step_name_that_leaves_the_steps_directory_is_refused(
    tmp_path: Path, name: str
) -> None:
    task = _task(tmp_path / "t", root_text=None, steps={})
    for reachable in (task / "outside", tmp_path / "abs", task / "steps" / "a"):
        reachable.mkdir(parents=True)
        (reachable / "instruction.md").write_text("secret")
    (task / "instruction.md").write_text("root")
    name = str(tmp_path / "abs") if name == "ABS" else name
    (task / "task.toml").write_text(f'[[steps]]\nname = "{name}"\n')

    assert resolve_instruction_path(task) is None
    assert not has_required_instruction(task)


def test_a_stale_root_file_is_ignored_once_steps_are_declared(tmp_path: Path) -> None:
    task = _task(tmp_path / "t", root_text="stale", steps={"b": "two", "a": "one"})

    assert resolve_instruction_path(task) == task / "steps" / "a" / "instruction.md"
    assert _evidence(task) == "one"


def test_a_missing_first_declared_step_does_not_fall_through_to_the_next(
    tmp_path: Path,
) -> None:
    task = _task(tmp_path / "t", root_text=None, steps={"a": "one", "b": "two"})
    (task / "steps" / "a" / "instruction.md").unlink()

    assert resolve_instruction_path(task) is None


def test_a_nameless_declared_step_fails_the_instruction_check(tmp_path: Path) -> None:
    task = _task(tmp_path / "t", root_text=None, steps={"a": "one"})
    toml = task / "task.toml"
    toml.write_text(toml.read_text() + "\n[[steps]]\ntimeout_sec = 5\n")

    assert not has_required_instruction(task)


def test_a_symlinked_instruction_file_is_not_followed(tmp_path: Path) -> None:
    secret = tmp_path / "secret.md"
    secret.write_text("secret")
    multi = _task(tmp_path / "m", root_text=None, steps={"a": "x"})
    (multi / "steps" / "a" / "instruction.md").unlink()
    (multi / "steps" / "a" / "instruction.md").symlink_to(secret)
    single = _task(tmp_path / "s", root_text=None, steps={})
    (single / "instruction.md").symlink_to(secret)

    for task in (multi, single):
        assert resolve_instruction_path(task) is None
        assert not has_required_instruction(task)


@pytest.mark.parametrize(
    "toml",
    [
        "[steps]\nname = 'a'\n",
        '[[steps]]\nname = "a"\n[[steps]]\nname = "a"\n',
        '[[steps]]\nname = "a\\u0000b"\n',
    ],
    ids=["non-list", "duplicate", "nul"],
)
def test_a_malformed_steps_declaration_fails_even_with_a_root_file(
    tmp_path: Path, toml: str
) -> None:
    task = _task(tmp_path / "t", root_text="root", steps={})
    (task / "task.toml").write_text(toml)

    assert not has_required_instruction(task)
    assert resolve_instruction_path(task) is None


def test_a_task_past_256_steps_resolves_every_instruction(tmp_path: Path) -> None:
    """A 257-step task needs only each step's own instruction."""
    steps = {f"s{i}": f"step {i}" for i in range(257)}
    task = _task(tmp_path / "t", root_text=None, steps=steps)

    assert has_required_instruction(task)
    assert resolve_instruction_path(task) == task / "steps" / "s0" / "instruction.md"
    (task / "steps" / "s256" / "instruction.md").unlink()
    assert not has_required_instruction(task)


def test_taxonomy_evidence_refuses_a_stale_root_when_the_first_step_is_missing(
    tmp_path: Path,
) -> None:
    task = _task(tmp_path / "t", root_text="stale", steps={"a": "one"})
    (task / "steps" / "a" / "instruction.md").unlink()

    with pytest.raises(TaxonomyEvidenceError):
        _evidence(task)


def test_repeated_step_declarations_are_refused_not_rescanned(tmp_path: Path) -> None:
    task = _task(tmp_path / "t", root_text=None, steps={"a": "one"})
    toml = task / "task.toml"
    toml.write_text(toml.read_text() + '[[steps]]\nname = "a"\n' * 3)

    assert not has_required_instruction(task)
    assert len(declared_instruction_paths(task)) == 1


def test_an_oversized_task_toml_and_an_overlong_step_name_fail_closed(
    tmp_path: Path,
) -> None:
    big = _task(tmp_path / "big", root_text="root", steps={})
    (big / "task.toml").write_text("# pad\n" * 300_000)
    long_name = _task(tmp_path / "long", root_text=None, steps={})
    (long_name / "task.toml").write_text(f'[[steps]]\nname = "{"x" * 300}"\n')

    for task in (big, long_name):
        assert not has_required_instruction(task)
        assert resolve_instruction_path(task) is None

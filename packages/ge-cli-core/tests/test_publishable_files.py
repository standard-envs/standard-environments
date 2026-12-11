"""`collect_publishable_files` selects what the pinned Harbor's `Packager.collect_files`
selects, checked against Harbor itself, which the workspace installs."""

from __future__ import annotations

from pathlib import Path

import pytest
from harbor.publisher.packager import Packager

from ge_cli_core.harbor.publishable_files import collect_publishable_files

#: Every kind of entry Harbor's selector treats differently, under one task root.
_TREE = {
    "task.toml": '[task]\nname = "acme/widget"\n',
    "instruction.md": "Do the thing.\n",
    "README.md": "# Widget\n",
    "trajectory.json": "{}",
    ".harborignore": "*\n",
    "notes.txt": "",
    "environment/Dockerfile": "FROM python:3.13-slim\n",
    "environment/.harborignore": "*.log\n",
    "environment/keep.log": "",
    "environment/.DS_Store": "",
    "solution/solve.sh": "#!/bin/bash\ntrue\n",
    "solution/.harborignore": "draft/\n",
    "solution/draft/answer.txt": "",
    "tests/test.sh": "#!/bin/bash\ntrue\n",
    "tests/.harborignore": "*.log\nscratch/\n",
    "tests/ignored.log": "",
    "tests/scratch/draft.txt": "",
    "tests/nested/.harborignore": "!keep.log\n",
    "tests/nested/keep.log": "",
    "tests/nested/ignored.log": "",
    "tests/__pycache__/cache.pyc": "",
    "tests/edit.swp": "",
    "tests/backup~": "",
    "steps/solve/instruction.md": "Solve.\n",
    "steps/solve/workdir/input.txt": "",
    "steps/solve/tests/.harborignore": "*.log\n",
    "steps/solve/tests/ignored.log": "",
    "steps/solve/tests/test.sh": "exit 0\n",
    "steps/solve/solution/.harborignore": "private.txt\n",
    "steps/solve/solution/private.txt": "",
    "steps/solve/solution/solve.sh": "true\n",
}
#: Links, as (path, target, is a directory link).
_LINKS = (
    ("tests/kept-link", "nested/keep.log", False),
    ("tests/ignored-link", "ignored.log", False),
    ("tests/dir-link", "nested", True),
    ("environment/to-ignored", "../tests/ignored.log", False),
    ("solution/broken-link", "missing", False),
    ("solution/captured-link", "/nonexistent-ge-sta-802/bin/python", False),
)
#: What both selectors publish from `_TREE` with no task `.gitignore`.
_PUBLISHED = [
    "README.md",
    "environment/Dockerfile",
    "environment/keep.log",
    "instruction.md",
    "solution/broken-link",
    "solution/captured-link",
    "solution/solve.sh",
    "steps/solve/instruction.md",
    "steps/solve/solution/solve.sh",
    "steps/solve/tests/test.sh",
    "steps/solve/workdir/input.txt",
    "task.toml",
    "tests/dir-link",
    "tests/kept-link",
    "tests/nested/keep.log",
    "tests/test.sh",
    "trajectory.json",
]


def _write_tree(root: Path) -> Path:
    """Write `_TREE` and `_LINKS` under *root*."""
    for name, content in _TREE.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    for name, target, is_dir in _LINKS:
        (root / name).symlink_to(target, target_is_directory=is_dir)
    return root


def _relative(root: Path, paths: list[Path]) -> list[str]:
    """Each path relative to *root*, in the order given."""
    return [path.relative_to(root.resolve()).as_posix() for path in paths]


def test_default_ignores_and_harborignore_match_harbor(tmp_path: Path) -> None:
    """Without a `.gitignore`, Harbor's default ignores and scoped rules apply."""
    task = _write_tree(tmp_path / "task")

    published = collect_publishable_files(task)

    assert published == Packager.collect_files(task)
    assert _relative(task, published) == _PUBLISHED


def test_a_gitignore_replaces_the_default_ignores_as_harbor_does(
    tmp_path: Path,
) -> None:
    """A task `.gitignore` replaces the defaults: a cache file is kept unless listed."""
    task = _write_tree(tmp_path / "task")
    (task / ".gitignore").write_text("environment/*.log\nsteps/**/input.txt\n")

    published = collect_publishable_files(task)

    assert published == Packager.collect_files(task)
    expected = {*_PUBLISHED, "environment/.DS_Store", "tests/__pycache__/cache.pyc"}
    expected |= {"tests/backup~", "tests/edit.swp"}
    expected -= {"environment/keep.log", "steps/solve/workdir/input.txt"}
    assert _relative(task, published) == sorted(expected)


def test_a_negation_inside_an_ignored_folder_stays_ignored(tmp_path: Path) -> None:
    """An ancestor's folder rule wins over a negation within it, and rules outside the
    scoped folders (here `steps/solve/`) are never read, as in Harbor."""
    task = _write_tree(tmp_path / "task")
    (task / "tests" / "scratch" / ".harborignore").write_text("!draft.txt\n")
    (task / "steps" / "solve" / ".harborignore").write_text("*\n")

    published = collect_publishable_files(task)

    assert published == Packager.collect_files(task)
    assert _relative(task, published) == _PUBLISHED


def test_an_ignore_file_outside_the_task_is_refused_as_harbor_does(
    tmp_path: Path,
) -> None:
    """A `.harborignore` link that leaves the task fails both selectors the same way."""
    task = _write_tree(tmp_path / "task")
    (tmp_path / "outside").write_text("*\n")
    (task / "tests" / "nested" / ".harborignore").unlink()
    (task / "tests" / "nested" / ".harborignore").symlink_to(tmp_path / "outside")

    with pytest.raises(ValueError, match="must stay within the task") as harbor:
        Packager.collect_files(task)
    with pytest.raises(ValueError, match="must stay within the task") as ours:
        collect_publishable_files(task)
    assert type(ours.value) is type(harbor.value)


def test_an_ignore_folder_is_refused_as_harbor_does(tmp_path: Path) -> None:
    """A `.harborignore` that is a folder fails both selectors with one message."""
    task = _write_tree(tmp_path / "task")
    (task / "tests" / "nested" / ".harborignore").unlink()
    (task / "tests" / "nested" / ".harborignore").mkdir()

    with pytest.raises(ValueError, match="must be a regular file") as harbor:
        Packager.collect_files(task)
    with pytest.raises(ValueError, match="must be a regular file") as ours:
        collect_publishable_files(task)
    assert str(ours.value) == str(harbor.value)


def test_a_content_path_that_is_a_file_fails_as_harbor_does(tmp_path: Path) -> None:
    """`environment` as a regular file is a missing folder to both selectors."""
    task = _write_tree(tmp_path / "task")
    for path in sorted((task / "environment").rglob("*"), reverse=True):
        path.rmdir() if path.is_dir() and not path.is_symlink() else path.unlink()
    (task / "environment").rmdir()
    (task / "environment").write_text("FROM python:3.13-slim\n")

    with pytest.raises(FileNotFoundError) as harbor:
        Packager.collect_files(task)
    with pytest.raises(FileNotFoundError) as ours:
        collect_publishable_files(task)
    assert str(ours.value) == str(harbor.value)

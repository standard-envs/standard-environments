"""Impact on a branch stacked on another PR's branch, which carries that PR's stamps."""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

from ge_okf.attestations import attestation_path
from ge_okf.impact import check_impact

from .attestation_test_support import (
    DEPENDENCY,
    NOTE,
    PASS,
    _attest,
    _bundle,
    _commit,
)


def _git(root: Path, *args: str) -> None:
    """Run one git command in *root*."""
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)


def _stamp(root: Path, branch: str, text: str) -> None:
    """Write *text* to the file `ge-okf attest` keeps for *branch*."""
    okf = root / "okf"
    _attest(okf, text, name=attestation_path(okf, branch).name)


def _edit_note(root: Path) -> None:
    """Edit the note the parent stamped."""
    note = root / NOTE
    note.write_text(note.read_text() + "Edited.\n", encoding="utf-8")


@pytest.fixture
def stacked(tmp_path: Path) -> tuple[Path, str]:
    """`parent` edits a source the note covers and stamps the note dependency-only;
    `child` is checked out from it. Returns the repository and `main`'s commit."""
    _git(tmp_path, "init", "-q", "-b", "main")
    _bundle(tmp_path, "covers:\n  - services/api/src/**/*.py\n")
    source = tmp_path / "services/api/src/service.py"
    source.parent.mkdir(parents=True)
    source.write_text("before\n", encoding="utf-8")
    base = _commit(tmp_path)
    _git(tmp_path, "checkout", "-q", "-b", "parent")
    source.write_text("after\n", encoding="utf-8")
    _stamp(tmp_path, "parent", DEPENDENCY)
    _commit(tmp_path)
    _git(tmp_path, "checkout", "-q", "-b", "child")
    return tmp_path, base


@pytest.mark.parametrize("own_file", [False, True])
@pytest.mark.parametrize(
    "parent_ref", ["refs/heads/parent", "refs/remotes/origin/parent"]
)
def test_a_branch_stacked_on_a_parent_may_edit_a_note_the_parent_stamped(
    stacked: tuple[Path, str], own_file: bool, parent_ref: str
) -> None:
    """The parent's dependency-only record is the parent's claim, not the child's."""
    root, base = stacked
    if parent_ref != "refs/heads/parent":
        _git(root, "update-ref", parent_ref, "parent")
        _git(root, "branch", "-q", "-D", "parent")
    _edit_note(root)
    if own_file:
        _stamp(root, "child", PASS)
    _commit(root)

    report = check_impact(root / "okf", base=base, workspace_root=root)

    assert report.edited_dependency_only == ()
    assert report.is_current


def _child_stamps_its_own_file(root: Path) -> None:
    """The child's own file, also pushed as `origin/child`, stamps the note."""
    _stamp(root, "child", DEPENDENCY)
    _commit(root)
    _git(root, "update-ref", "refs/remotes/origin/child", "child")


def _child_stamps_a_custom_file(root: Path) -> None:
    """The child's stamp is in a file `--name` chose, which names no branch."""
    _attest(root / "okf", DEPENDENCY, name="2026-10-12-agent1-sta-1.yaml")
    _commit(root)


def _child_stamps_a_branch_that_lacks_the_file(root: Path) -> None:
    """The file is named for an existing branch that never held it."""
    _git(root, "branch", "other", "main")
    _stamp(root, "other", DEPENDENCY)
    _commit(root)


def _parent_on_a_detached_head(root: Path) -> None:
    """With no branch checked out, its own file cannot be told from another's."""
    _commit(root)
    _git(root, "checkout", "-q", "--detach", "child")


def _parent_ref_missing(root: Path) -> None:
    """A parent branch this clone lacks keeps its file judged."""
    _commit(root)
    _git(root, "branch", "-q", "-D", "parent")


@pytest.mark.parametrize(
    "setup",
    [
        _child_stamps_its_own_file,
        _child_stamps_a_custom_file,
        _child_stamps_a_branch_that_lacks_the_file,
        _parent_on_a_detached_head,
        _parent_ref_missing,
    ],
)
def test_a_dependency_only_record_not_shown_to_be_another_branchs_still_fails(
    stacked: tuple[Path, str], setup: Callable[[Path], None]
) -> None:
    """Only a file another branch here holds under its own name is left out."""
    root, base = stacked
    _edit_note(root)
    setup(root)

    report = check_impact(root / "okf", base=base, workspace_root=root)

    assert report.edited_dependency_only == (NOTE,)
    assert not report.is_current


def test_the_parent_stamp_still_covers_the_parent_source(
    stacked: tuple[Path, str],
) -> None:
    """A child that edits no note still has the parent's source covered by its stamp."""
    root, base = stacked

    report = check_impact(root / "okf", base=base, workspace_root=root)

    assert report.missing_updates == ()
    assert report.is_current

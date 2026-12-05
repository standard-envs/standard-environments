"""Impact on a branch stacked on another PR's branch, which carries that PR's stamps."""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

from ge_okf.attestations import attestation_path
from ge_okf.cli import app
from ge_okf.impact import check_impact

from .attestation_test_support import (
    DEPENDENCY,
    NOTE,
    PASS,
    _attest,
    _bundle,
    _commit,
    runner,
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


@pytest.mark.parametrize("detached", [False, True])
@pytest.mark.parametrize("own_file", [False, True])
@pytest.mark.parametrize(
    "parent_ref", ["refs/heads/parent", "refs/remotes/origin/parent"]
)
def test_a_branch_stacked_on_a_parent_may_edit_a_note_the_parent_stamped(
    stacked: tuple[Path, str], own_file: bool, parent_ref: str, detached: bool
) -> None:
    """The parent's dependency-only record is the parent's claim, not the child's,
    also in the detached tree the pre-push gate checks out at the branch's tip."""
    root, base = stacked
    if parent_ref != "refs/heads/parent":
        _git(root, "update-ref", parent_ref, "parent")
        _git(root, "branch", "-q", "-D", "parent")
    _edit_note(root)
    if own_file:
        _stamp(root, "child", PASS)
    _commit(root)
    if detached:
        _git(root, "checkout", "-q", "--detach", "child")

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


def _child_adds_to_the_parent_file(root: Path) -> None:
    """The child's own record, added to the parent's file, is not the parent's."""
    path = attestation_path(root / "okf", "parent")
    child = DEPENDENCY.replace("by: claude/b", "by: claude/child")
    path.write_text(path.read_text() + child, encoding="utf-8")
    _commit(root)


def _child_tracks_the_parent(root: Path) -> None:
    """A branch tracking the one it was cut from (as a renamed branch tracks its old
    name) may be that branch's PR, so that branch's file stays judged."""
    _commit(root)
    _git(root, "branch", "-q", "--set-upstream-to=parent")


def _detached_with_no_branch_at_head(root: Path) -> None:
    """With no branch to name the work, its own file cannot be told from another's."""
    _commit(root)
    _git(root, "checkout", "-q", "--detach", "child")
    _git(root, "branch", "-q", "-D", "child")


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
        _child_adds_to_the_parent_file,
        _child_tracks_the_parent,
        _detached_with_no_branch_at_head,
        _parent_ref_missing,
    ],
)
def test_a_dependency_only_record_not_shown_to_be_another_branchs_still_fails(
    stacked: tuple[Path, str], setup: Callable[[Path], None]
) -> None:
    """Only records another branch here holds, under its own name, are left out."""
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


def test_the_failure_says_how_to_clear_a_parent_record(
    stacked: tuple[Path, str],
) -> None:
    """A stacked branch that fails closed is told to fetch the parent, not delete it."""
    root, base = stacked
    _edit_note(root)
    _parent_ref_missing(root)

    shown = runner.invoke(
        app,
        ["impact", str(root / "okf"), "--base", base, "--workspace-root", str(root)],
        catch_exceptions=False,
        env={"COLUMNS": "400"},
    )

    assert shown.exit_code == 1
    assert "fetch that branch and stop tracking it as upstream" in shown.stdout

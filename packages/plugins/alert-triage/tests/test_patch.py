"""An actor's patch is data: where it writes is checked from git's own reading of it, and applying it runs nothing."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from step_world import git, make_world, step_module

patch = step_module("step.patch")


@pytest.fixture
def world(tmp_path):
    """A world: a local origin, the step's clone of it, the staged alert and the smoke target."""
    return make_world(tmp_path)


def apply(world, data):
    """Apply `data` as a patch in the world's clone on branch `bot/x` and return the new head."""
    return patch.apply_patch(world.clone, data, branch="bot/x", title="Fix: a", target=world.target)


def test_a_change_is_committed_on_the_bot_branch_as_the_targets_identity(world):
    """A change is committed on the bot branch as the targets identity."""
    head = apply(world, world.change())
    assert git(world.clone, "rev-parse", "HEAD") == head
    assert git(world.clone, "branch", "--show-current") == "bot/x"
    assert (
        git(world.clone, "log", "-1", "--format=%an <%ae>|%s")
        == "alert-triage <alert-triage@users.noreply.github.com>|Fix: a"
    )
    assert (world.clone / "a.txt").read_text() == "two\n"


def test_a_binary_file_survives_the_trip(world):
    """A binary file survives the trip."""
    blob = bytes(range(256)) * 4
    seed = world.tmp / "binary-seed"
    subprocess.run(["git", "clone", "-q", str(world.origin), str(seed)], check=True)
    (seed / "logo.bin").write_bytes(blob)
    git(seed, "add", "-A")
    diff = subprocess.run(["git", "-C", str(seed), "diff", "--cached", "--binary"], capture_output=True, check=True)
    apply(world, diff.stdout)
    assert (world.clone / "logo.bin").read_bytes() == blob


def test_a_rename_is_read_at_both_ends(world):
    """A rename is read at both ends."""
    rename = b"diff --git a/a.txt b/b.txt\nsimilarity index 100%\nrename from a.txt\nrename to b.txt\n"
    apply(world, rename)
    assert (world.clone / "b.txt").exists() and not (world.clone / "a.txt").exists()


def test_a_rename_out_of_a_workflow_is_a_change_to_it(world):
    """A rename out of a workflow is a change to it."""
    rename = (
        b"diff --git a/.github/workflows/ci.yml b/ci.yml\nsimilarity index 100%\n"
        b"rename from .github/workflows/ci.yml\nrename to ci.yml\n"
    )
    with pytest.raises(patch.PatchRefused, match="workflow"):
        apply(world, rename)


@pytest.mark.parametrize(
    "path", ["/etc/passwd", "../x", "a/../../x", ".git/config", "sub/.GIT/hooks/pre-commit", "a\\b"]
)
def test_a_path_outside_the_repository_or_inside_git_is_refused(path):
    """A path outside the repository or inside git is refused."""
    with pytest.raises(patch.PatchRefused):
        patch.check_paths([path], protected=())


def test_code_a_pull_requests_workflows_run_is_refused():
    """Code a pull requests workflows run is refused."""
    protected = (".github/workflows/", "packages/plugins/code-review/")
    for path in (".github/workflows/ci.yml", "packages/plugins/code-review/action.yml"):
        with pytest.raises(patch.PatchRefused, match="workflow"):
            patch.check_paths([path], protected=protected)
    patch.check_paths(["packages/plugins/code-review-notes.md"], protected=protected)


def test_the_secret_bearing_review_skips_the_bots_branches():
    """A reviewer holding secrets reads the PR's text, so a bot PR must not reach it."""
    from alert_triage.targets import load_target
    from at_support import GRAPH

    workflow = (Path(__file__).parents[4] / ".github/workflows/code-review.yml").read_text()
    prefix = load_target(GRAPH / "targets/general-environments.toml").branch_prefix
    assert f"!startsWith(github.event.pull_request.head.ref, '{prefix}')" in workflow


@pytest.mark.parametrize("name", ["general-environments", "ge-smoke-target"])
def test_every_target_protects_what_its_secret_bearing_workflows_run(name):
    """Every target protects what its secret bearing workflows run."""
    from alert_triage.targets import load_target
    from at_support import GRAPH

    protected = load_target(GRAPH / f"targets/{name}.toml").protected_paths
    assert {".github/workflows/", "packages/plugins/code-review/"} <= set(protected)


def test_a_patch_git_cannot_read_is_refused(world):
    """A patch git cannot read is refused."""
    with pytest.raises(patch.PatchRefused, match="does not apply"):
        apply(world, b"this is not a patch\n")


def test_git_itself_refuses_to_write_under_git_or_outside_the_repository(world):
    """Git itself refuses to write under git or outside the repository."""
    for path in (".git/hooks/pre-commit", "../escape.txt", str(world.tmp / "escape.txt")):
        header = f"diff --git a/{path} b/{path}\nnew file mode 100755\n--- /dev/null\n+++ b/{path}\n"
        with pytest.raises(patch.PatchRefused):
            apply(world, (header + "@@ -0,0 +1 @@\n+touch pwned\n").encode())
    assert not (world.clone / ".git/hooks/pre-commit").exists()
    assert not (world.tmp / "escape.txt").exists() and not (world.tmp.parent / "escape.txt").exists()


def test_a_patch_that_does_not_apply_is_refused_and_commits_nothing(world):
    """A patch that does not apply is refused and commits nothing."""
    stale = b"--- a/a.txt\n+++ b/a.txt\n@@ -1 +1 @@\n-different\n+two\n"
    with pytest.raises(patch.PatchRefused, match="does not apply"):
        apply(world, stale)
    assert git(world.clone, "log", "--oneline", "main") == git(world.origin, "log", "--oneline", "main")


def test_applying_runs_no_hook_of_the_repository(world):
    """Applying runs no hook of the repository."""
    marker = world.tmp / "ran"
    for hook in ("pre-commit", "commit-msg", "post-commit", "post-checkout", "post-merge"):
        path = world.clone / ".git/hooks" / hook
        path.write_text(f"#!/bin/sh\ntouch {marker}\n")
        path.chmod(0o755)
    apply(world, world.change())
    assert not marker.exists()

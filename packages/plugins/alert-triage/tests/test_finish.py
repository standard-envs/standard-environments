"""The end of an actor's work: its change committed, the gate run on it, a patch and an outcome left."""

from __future__ import annotations

import json
import subprocess
from dataclasses import replace

import pytest
from alert_triage.execute.finish import Outcome, finish, main
from alert_triage.execute.worktree import git
from alert_triage.targets import load_target
from at_support import GRAPH

TARGET = replace(load_target(GRAPH / "targets/general-environments.toml"), pre_push_hook="hook.sh")
BRANCH = "bot/aikido-1"


def finish_in(repo, run_dir, *, target=TARGET, note=""):
    """Run `finish` on the repo with the test branch and title, writing into the run folder's `out`."""
    return finish(
        repo, run_dir / "out", target=target, branch=BRANCH, title="Fix: a", note=note, log=run_dir / "work/gate.log"
    )


def outcome_file(run_dir) -> Outcome:
    """The outcome `finish` left in the run folder, parsed."""
    return Outcome.model_validate_json((run_dir / "out/outcome.json").read_text())


def test_a_change_is_committed_and_left_as_a_patch_that_applies_to_the_default_branch(repo, run_dir):
    """A change is committed and left as a patch that applies to the default branch."""
    (repo / "hook.sh").write_text("exit 0\n")
    (repo / "a.txt").write_text("fixed\n")
    outcome = finish_in(repo, run_dir)
    assert (outcome.changed, outcome.branch) == (True, BRANCH)
    assert git(repo, "branch", "--show-current") == BRANCH and outcome.head == git(repo, "rev-parse", "HEAD")
    fresh = run_dir / "fresh"
    subprocess.run(["git", "clone", "-q", git(repo, "remote", "get-url", "origin"), str(fresh)], check=True)
    patch = (run_dir / "out/patch.diff").read_bytes()
    subprocess.run(["git", "-C", str(fresh), "apply", "-"], input=patch, check=True)
    assert (fresh / "a.txt").read_text() == "fixed\n"


def test_the_patch_keeps_its_final_newline(repo, run_dir):
    """The patch keeps its final newline."""
    (repo / "hook.sh").write_text("exit 0\n")
    finish_in(repo, run_dir)
    assert (run_dir / "out/patch.diff").read_bytes().endswith(b"\n")


def test_a_passing_gate_is_reported_with_the_tail_of_its_log(repo, run_dir):
    """A passing gate is reported with the tail of its log."""
    (repo / "hook.sh").write_text("cat; echo selected a.txt\n")
    outcome = finish_in(repo, run_dir)
    assert (outcome.gate_ran, outcome.gate_passed) == (True, True)
    assert "selected a.txt" in outcome.gate_tail and f"refs/heads/{BRANCH} {outcome.head}" in outcome.gate_tail
    assert outcome_file(run_dir) == outcome


def test_a_failing_gate_is_reported_and_the_patch_is_still_left(repo, run_dir):
    """A failing gate is reported and the patch is still left."""
    (repo / "hook.sh").write_text("echo red; exit 1\n")
    outcome = finish_in(repo, run_dir)
    assert (outcome.gate_ran, outcome.gate_passed) == (True, False)
    assert (run_dir / "out/patch.diff").exists()


def test_the_gate_sees_no_credential(repo, run_dir, monkeypatch):
    """The gate sees no credential."""
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_" + "a1B2c3D4" * 5)
    (repo / "hook.sh").write_text("env > hook.env\n")
    finish_in(repo, run_dir)
    assert "ghp_" not in (repo / "hook.env").read_text()


def test_a_target_without_a_hook_runs_no_gate(repo, run_dir):
    """A target without a hook runs no gate."""
    (repo / "b.txt").write_text("new\n")
    outcome = finish_in(repo, run_dir, target=replace(TARGET, pre_push_hook=""))
    assert (outcome.changed, outcome.gate_ran) == (True, False)


def test_nothing_changed_leaves_no_patch_and_a_masked_note(repo, run_dir):
    """Nothing changed leaves no patch and a masked note."""
    leaked = "ghp_" + "a1B2c3D4" * 5
    outcome = finish_in(repo, run_dir, note=f"held back by the age rule {leaked}")
    assert (outcome.changed, outcome.head) == (False, None)
    assert not (run_dir / "out/patch.diff").exists()
    assert leaked not in (run_dir / "out/outcome.json").read_text()


def test_the_command_finishes_a_repository_by_its_target_row(repo, run_dir):
    """The command finishes a repository by its target row."""
    (repo / "a.txt").write_text("fixed\n")
    out = run_dir / "out"
    argv = [
        "--repo",
        str(repo),
        "--out",
        str(out),
        "--target",
        "ge-smoke-target",
        "--branch",
        BRANCH,
        "--title",
        "Fix: a",
    ]
    assert main(argv) == 0
    kept = json.loads((out / "outcome.json").read_text())
    assert kept["changed"] is True and kept["gate_ran"] is False


def test_the_command_refuses_a_target_that_has_no_row(repo, run_dir):
    """The command refuses a target that has no row."""
    with pytest.raises(FileNotFoundError):
        main(["--repo", str(repo), "--out", str(run_dir), "--target", "nowhere", "--branch", BRANCH, "--title", "t"])

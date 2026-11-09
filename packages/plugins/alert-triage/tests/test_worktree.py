from alert_triage.execute.worktree import commit_all, create_worktree, git
from alert_triage.targets import load_target
from at_support import GRAPH

TARGET = load_target(GRAPH / "targets/general-environments.toml")


def test_the_worktree_starts_on_the_bot_branch_from_the_default_branch(repo, run_dir):
    """The worktree starts on the bot branch from the default branch."""
    tree = create_worktree(repo, run_dir, "bot/aikido-1", TARGET)
    assert git(tree, "branch", "--show-current") == "bot/aikido-1"
    assert git(tree, "rev-parse", "HEAD") == git(repo, "rev-parse", "origin/main")


def test_a_change_is_committed_as_the_targets_identity(repo, run_dir):
    """A change is committed as the targets identity."""
    tree = create_worktree(repo, run_dir, "bot/aikido-1", TARGET)
    (tree / "a.txt").write_text("two\n")
    head = commit_all(tree, "Fix", TARGET)
    assert head == git(tree, "rev-parse", "HEAD")
    assert git(tree, "log", "-1", "--format=%an") == "alert-triage"


def test_a_new_file_is_included(repo, run_dir):
    """A new file is included."""
    tree = create_worktree(repo, run_dir, "bot/aikido-1", TARGET)
    (tree / "b.txt").write_text("new\n")
    commit_all(tree, "Fix", TARGET)
    assert git(tree, "show", "--name-only", "--format=", "HEAD") == "b.txt"


def test_nothing_changed_makes_no_commit(repo, run_dir):
    """Nothing changed makes no commit."""
    tree = create_worktree(repo, run_dir, "bot/aikido-1", TARGET)
    assert commit_all(tree, "Fix", TARGET) is None


def test_a_commit_runs_no_hook_of_the_repository(repo, run_dir):
    """A commit runs no hook of the repository."""
    marker = run_dir / "hook-ran"
    hook = repo / ".git/hooks/pre-commit"
    hook.write_text(f"#!/bin/sh\ntouch {marker}\n")
    hook.chmod(0o755)
    tree = create_worktree(repo, run_dir / "work", "bot/x", TARGET)
    (tree / "a.txt").write_text("fixed\n")
    assert commit_all(tree, "the fix", TARGET) is not None
    assert not marker.exists()

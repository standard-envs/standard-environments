from alert_triage.execute.worktree import commit_all, create_worktree, git
from alert_triage.targets import load_target
from at_support import GRAPH

TARGET = load_target(GRAPH / "targets/general-environments.toml")


def test_the_worktree_starts_on_the_bot_branch_from_the_default_branch(repo, run_dir):
    """The worktree starts on the bot branch from the default branch."""
    tree = create_worktree(repo, run_dir, "bot/aikido-1", TARGET)
    assert git(tree, "branch", "--show-current") == "bot/aikido-1"
    assert git(tree, "rev-parse", "HEAD") == git(repo, "rev-parse", "origin/main")


def test_a_change_is_committed_as_the_signed_in_account(repo, run_dir, signed_in):
    """The commit names HOME's git identity, which `before` writes from the GitHub sign-in."""
    tree = create_worktree(repo, run_dir, "bot/aikido-1", TARGET)
    (tree / "a.txt").write_text("two\n")
    head = commit_all(tree, "Fix")
    assert head == git(tree, "rev-parse", "HEAD")
    assert git(tree, "log", "-1", "--format=%an") == "Octo Cat"


def test_a_new_file_is_included(repo, run_dir, signed_in):
    """A new file is included."""
    tree = create_worktree(repo, run_dir, "bot/aikido-1", TARGET)
    (tree / "b.txt").write_text("new\n")
    commit_all(tree, "Fix")
    assert git(tree, "show", "--name-only", "--format=", "HEAD") == "b.txt"


def test_nothing_changed_makes_no_commit(repo, run_dir, signed_in):
    """Nothing changed makes no commit."""
    tree = create_worktree(repo, run_dir, "bot/aikido-1", TARGET)
    assert commit_all(tree, "Fix") is None


def test_a_commit_runs_no_hook_of_the_repository(repo, run_dir, signed_in):
    """A commit runs no hook of the repository."""
    marker = run_dir / "hook-ran"
    hook = repo / ".git/hooks/pre-commit"
    hook.write_text(f"#!/bin/sh\ntouch {marker}\n")
    hook.chmod(0o755)
    tree = create_worktree(repo, run_dir / "work", "bot/x", TARGET)
    (tree / "a.txt").write_text("fixed\n")
    assert commit_all(tree, "the fix") is not None
    assert not marker.exists()


def test_a_rerun_continues_the_branch_its_open_pull_request_already_has(repo, run_dir):
    """Run again on an alert whose run opened a pull request starts from that branch, so its push is a
    fast-forward of the open pull request instead of a rejected rewrite."""
    git(repo, "checkout", "-q", "-b", "bot/aikido-1")
    (repo / "a.txt").write_text("first run\n")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-am", "first run")
    git(repo, "push", "-q", "origin", "bot/aikido-1")
    pushed = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-q", "main")
    git(repo, "branch", "-q", "-D", "bot/aikido-1")
    tree = create_worktree(repo, run_dir / "work", "bot/aikido-1", TARGET)
    assert git(tree, "rev-parse", "HEAD") == pushed

"""The step's git: a read-only clone, and a push that only a clean repository carries the token to."""

from __future__ import annotations

from dataclasses import replace

import pytest
from step_world import git, make_world, step_module

TOKEN = "fake-token-for-this-test"


@pytest.fixture
def world(tmp_path):
    """A world: a local origin, the step's clone of it, the staged alert and the smoke target."""
    return make_world(tmp_path)


@pytest.fixture
def commit(world):
    """A commit on a bot branch in the step's clone, ready to push."""
    git(world.clone, "checkout", "-q", "-b", "bot/aikido-1")
    (world.clone / "a.txt").write_text("fixed\n")
    git(world.clone, "commit", "-q", "-am", "Fix")
    return git(world.clone, "rev-parse", "HEAD")


def push(world, commit, remote=None):
    """Push `commit` through the step's `push` to the target's remote, or to `remote` when given."""
    target = world.target if remote is None else replace(world.target, remote=remote)
    return step_module("step.git").push(world.clone, commit, "bot/aikido-1", target, TOKEN, world.ctx.work)


def test_a_clone_is_whole_and_keeps_the_token_out_of_its_config(world):
    """A clone is whole and keeps the token out of its config."""
    clone = step_module("step.git").clone
    clone(world.target, TOKEN, world.tmp / "copy")
    assert git(world.tmp / "copy", "rev-parse", "origin/main") == git(world.origin, "rev-parse", "main")
    assert TOKEN not in (world.tmp / "copy/.git/config").read_text()


def test_the_token_reaches_git_as_an_environment_header_alone(world):
    """The token reaches git as an environment header alone."""
    env = step_module("step.git").git_auth(world.target, TOKEN)
    assert env["GIT_CONFIG_KEY_0"] == f"http.{world.target.remote}.extraHeader"
    assert "Authorization: Basic" in env["GIT_CONFIG_VALUE_0"] and TOKEN not in env["GIT_CONFIG_VALUE_0"]


def test_the_commit_is_pushed_to_the_targets_remote(world, commit):
    """The commit is pushed to the targets remote."""
    assert push(world, commit) is None
    assert git(world.origin, "rev-parse", "bot/aikido-1") == commit


def test_a_repointed_origin_cannot_take_the_push(world, commit, tmp_path):
    """A repointed origin cannot take the push."""
    other = tmp_path / "other.git"
    git(tmp_path, "init", "-q", "--bare", str(other))
    git(world.clone, "remote", "set-url", "origin", str(other))
    assert push(world, commit) is None
    assert not git(other, "branch", "--list")
    assert git(world.origin, "branch", "--list", "bot/aikido-1")


def test_a_hook_left_in_the_clone_does_not_run_with_the_token(world, commit):
    """A hook left in the clone does not run with the token."""
    seen = world.tmp / "hook-saw.env"
    seen.write_text("")
    hook = world.clone / ".git/hooks/reference-transaction"
    hook.write_text(f"#!/bin/sh\ncat >/dev/null\nenv >> {seen}\n")
    hook.chmod(0o755)
    assert push(world, commit) is None
    assert "extraHeader" not in seen.read_text()


def test_a_failed_push_returns_gits_words(world, commit, tmp_path):
    """A failed push returns gits words."""
    assert "gone" in push(world, commit, remote=str(tmp_path / "gone"))

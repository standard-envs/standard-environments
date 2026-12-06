"""The served repository keeps imported modules but omits answer files and original history."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
from at_support import world_module
from test_eval_fake_github_git import git

world = world_module("world")
EVALS = "packages/plugins/alert-triage/evals"


def test_a_git_tree_inspection_failure_does_not_serve_the_unfiltered_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed tree lookup raises instead of leaving the unfiltered branch available."""
    bare = tmp_path / "repo.git"
    bare.mkdir()

    def run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        """Make branch resolution succeed and tree inspection fail."""
        if args[1] == "rev-parse":
            return subprocess.CompletedProcess(args, 0, "a" * 40 + "\n", "")
        assert args[1] == "ls-tree"
        return subprocess.CompletedProcess(args, 1, "", "tree unavailable")

    monkeypatch.setattr(world.subprocess, "run", run)
    with pytest.raises(ValueError, match="tree unavailable"):
        world.drop_plugin_evals(bare, "main")


def _commit(folder: Path, files: dict[str, str], message: str) -> str:
    """One commit on `folder` holding `files`; returns its id."""
    folder.mkdir(parents=True, exist_ok=True)
    if not (folder / ".git").is_dir():
        git(folder, "init", "-q", "-b", "main")
    for name, text in files.items():
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    git(folder, "add", "-A")
    git(folder, "commit", "-q", "-m", message)
    return git(folder, "rev-parse", "HEAD").stdout.strip()


def test_a_served_history_keeps_imports_but_omits_answers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The new commit removes answer paths and parents without rewriting historical support code."""
    bare = tmp_path / "served.git"
    bare.mkdir()
    old, tree, new = "a" * 40, "b" * 40, "c" * 40
    paths = [f"{EVALS}/goal.md", f"{EVALS}/generator/cases", f"{EVALS}/tasks"]
    calls: list[list[str]] = []
    payloads: list[str] = []

    def run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        """Answer Git's operations and record the paths and commit it writes."""
        calls.append(args)
        command = args[1]
        if command == "rev-parse":
            output = old + "\n"
        elif command == "ls-tree":
            output = "\n".join(paths) + "\n"
        elif command == "write-tree":
            output = tree + "\n"
        elif command == "cat-file":
            output = f"tree {old}\nparent {old}\nauthor A <a@b> 1 +0000\ncommitter A <a@b> 1 +0000\n\nmessage\n"
        elif command == "hash-object":
            payloads.append(str(kwargs["input"]))
            output = new + "\n"
        else:
            assert command in {"read-tree", "rm", "update-ref", "repack", "prune"}
            output = ""
        return subprocess.CompletedProcess(args, 0, output, "")

    monkeypatch.setattr(world.subprocess, "run", run)
    world.drop_plugin_evals(bare, "main")

    removed = next(call for call in calls if call[1] == "rm")
    assert removed[removed.index("--") + 1 :] == paths
    assert payloads == [f"tree {tree}\nauthor A <a@b> 1 +0000\ncommitter A <a@b> 1 +0000\n\nmessage\n"]
    assert [call[1] for call in calls][-3:] == ["update-ref", "repack", "prune"]


def test_a_served_commit_without_plugin_evals_keeps_its_id(tmp_path: Path) -> None:
    """A case commit that has no plugin evals is the commit the world serves, object and all."""
    source = tmp_path / "source"
    original = _commit(source, {"README": "kept\n"}, "no evals")
    bare = tmp_path / "served.git"
    world.shallow_copy(bare, "main", source, original)
    world.drop_plugin_evals(bare, "main")

    assert git(bare, "rev-parse", "refs/heads/main").stdout.strip() == original
    assert git(bare, "cat-file", "-e", original, check=False).returncode == 0


def _with_signature(source: Path, commit: str) -> str:
    """The same commit object plus fake `gpgsig` headers, written with no key."""
    text = git(source, "cat-file", "commit", commit).stdout
    header, _, body = text.partition("\n\n")
    signed = (
        header
        + "\ngpgsig -----BEGIN PGP SIGNATURE-----\n"
        + " \n"
        + " not-a-real-signature\n"
        + " -----END PGP SIGNATURE-----\n"
        + "gpgsig-sha256 -----BEGIN SSH SIGNATURE-----\n"
        + " not-a-real-signature\n"
        + " -----END SSH SIGNATURE-----\n"
        + "\n"
        + body
    )
    done = subprocess.run(
        ["git", "hash-object", "-t", "commit", "-w", "--stdin"],
        cwd=source,
        input=signed,
        text=True,
        capture_output=True,
        env={"PATH": os.environ["PATH"], "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"},
    )
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def test_a_served_commit_drops_a_signature_over_the_old_tree(tmp_path: Path) -> None:
    """A signature over the case commit's old tree is not kept on the commit the world serves."""
    source = tmp_path / "source"
    original = _commit(source, {f"{EVALS}/goal.md": "the golden\n"}, "signed")
    signed = _with_signature(source, original)
    git(source, "update-ref", "refs/heads/main", signed)
    bare = tmp_path / "served.git"
    world.shallow_copy(bare, "main", source, signed)
    world.drop_plugin_evals(bare, "main")

    served = git(bare, "cat-file", "commit", "refs/heads/main").stdout
    header = served.split("\n\n", 1)[0]
    assert "gpgsig" not in header
    assert "not-a-real-signature" not in served

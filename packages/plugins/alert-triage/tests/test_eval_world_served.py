"""The repository the world serves omits the plugin's evals, and the case commit's object is gone."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from at_support import world_module
from test_eval_fake_github_git import git

world = world_module("world")
EVALS = "packages/plugins/alert-triage/evals"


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


def _parents(repo: Path, commit: str) -> list[str]:
    """Parent ids recorded on `commit`, read from the object so a missing parent still counts."""
    text = git(repo, "cat-file", "-p", commit).stdout
    return [line.split()[1] for line in text.splitlines() if line.startswith("parent ")]


def test_a_served_history_from_a_commit_holding_evals_has_none(tmp_path: Path) -> None:
    """Serving a commit that holds the plugin's evals leaves no such path, and `cat-file -e` of that commit fails."""
    source = tmp_path / "source"
    _commit(source, {"README": "kept\n"}, "start")
    original = _commit(
        source,
        {
            f"{EVALS}/goal.md": "the golden\n",
            "packages/plugins/alert-triage/tests/at_support.py": (
                'WORLD = PLUGIN / "evals" / "generator" / "world"\n'
                "\n"
                'certificate = world_module("authority").certificate\n'
            ),
        },
        "holds the evals",
    )
    golden = git(source, "rev-parse", f"{original}:{EVALS}/goal.md").stdout.strip()
    parents = _parents(source, original)
    bare = tmp_path / "served.git"
    world.shallow_copy(bare, "main", source, original)
    world.drop_plugin_evals(bare, "main")

    tip = git(bare, "rev-parse", "refs/heads/main").stdout.strip()
    paths = git(bare, "ls-tree", "-r", "--name-only", tip).stdout.splitlines()
    assert tip != original
    assert _parents(bare, tip) == parents
    assert not any(path == EVALS or path.startswith(f"{EVALS}/") for path in paths)
    assert "README" in paths
    support = git(bare, "show", f"{tip}:packages/plugins/alert-triage/tests/at_support.py").stdout
    assert 'certificate = world_module("authority").certificate if WORLD.is_dir() else None' in support
    assert git(bare, "rev-list", "--all").stdout.split() == [tip]
    assert git(bare, "cat-file", "-e", original, check=False).returncode != 0
    assert git(bare, "cat-file", "-e", golden, check=False).returncode != 0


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

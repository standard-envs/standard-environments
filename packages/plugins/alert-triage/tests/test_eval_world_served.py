"""The repository the world serves omits the plugin's evals, and the case commit's object is gone."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from at_support import world_module

world = world_module("world")
EVALS = "packages/plugins/alert-triage/evals"
SUPPORT = "packages/plugins/alert-triage/tests/at_support.py"
BASE = "a" * 40
PARENT = "b" * 40
OLD_TREE = "c" * 40
NEW_TREE = "d" * 40
BLOB = "e" * 40
NEW = "f" * 40
ORIGINAL_SUPPORT = (
    'WORLD = PLUGIN / "evals" / "generator" / "world"\n'
    "\n"
    'certificate = world_module("authority").certificate\n'
)
GUARDED_SUPPORT = (
    'WORLD = PLUGIN / "evals" / "generator" / "world"\n'
    "\n"
    'certificate = world_module("authority").certificate if WORLD.is_dir() else None\n'
)
RAW = (
    f"tree {OLD_TREE}\n"
    f"parent {PARENT}\n"
    "author Ada <ada@example.com> 1700000000 +0000\n"
    "committer GitHub <noreply@github.com> 1700000000 +0000\n"
    "gpgsig -----BEGIN PGP SIGNATURE-----\n"
    " \n"
    " not-a-real-signature\n"
    " -----END PGP SIGNATURE-----\n"
    "gpgsig-sha256 -----BEGIN SSH SIGNATURE-----\n"
    " not-a-real-signature\n"
    " -----END SSH SIGNATURE-----\n"
    "\n"
    "holds the evals\n"
)
EXPECTED = (
    f"tree {NEW_TREE}\n"
    f"parent {PARENT}\n"
    "author Ada <ada@example.com> 1700000000 +0000\n"
    "committer GitHub <noreply@github.com> 1700000000 +0000\n"
    "\n"
    "holds the evals\n"
)


class _Git:
    """The git commands one `drop_plugin_evals` ran, and the objects it wrote."""

    def __init__(self) -> None:
        """No command has run yet."""
        self.calls: list[list[str]] = []
        self.blobs: list[str] = []
        self.commits: list[str] = []


def _drop(monkeypatch: pytest.MonkeyPatch, bare: Path, *, listing: str) -> _Git:
    """Run `drop_plugin_evals` against a faked git that reports `listing` under the plugin's evals."""
    answered = _Git()

    def run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        """Answer one git command from the faked repository."""
        args = argv[1:]
        answered.calls.append(args)
        data = kwargs.get("input")
        text = data if isinstance(data, str) else ""
        if args[:2] == ["hash-object", "-w"]:
            answered.blobs.append(text)
            stdout = f"{BLOB}\n"
        elif args[:2] == ["hash-object", "-t"]:
            answered.commits.append(text)
            stdout = f"{NEW}\n"
        elif args[:2] == ["ls-tree", "--name-only"]:
            stdout = listing
        elif args[:1] == ["show"]:
            stdout = ORIGINAL_SUPPORT
        elif args[:2] == ["ls-files", "-s"]:
            stdout = f"100644 {BLOB} 0\t{SUPPORT}\n"
        elif args[:2] == ["cat-file", "commit"]:
            stdout = RAW
        elif args[:1] == ["rev-parse"]:
            stdout = f"{BASE}\n"
        elif args[:1] == ["write-tree"]:
            stdout = f"{NEW_TREE}\n"
        else:
            stdout = ""
        return subprocess.CompletedProcess(argv, 0, stdout, "")

    monkeypatch.setattr(world.subprocess, "run", run)
    bare.mkdir()
    (bare / "logs").mkdir()
    (bare / "shallow").write_text(f"other\n{BASE}\n")
    world.drop_plugin_evals(bare, "main")
    return answered


def test_a_served_history_from_a_commit_holding_evals_has_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Serving a commit that holds the plugin's evals rewrites it without that tree and deletes the old object."""
    bare = tmp_path / "served.git"
    answered = _drop(monkeypatch, bare, listing=f"{EVALS}/goal.md\n")

    assert ["rm", "-r", "--cached", "-q", "--", EVALS] in answered.calls
    assert answered.blobs == [GUARDED_SUPPORT]
    assert answered.commits == [EXPECTED]
    assert ["update-ref", "refs/heads/main", NEW, BASE] in answered.calls
    assert (bare / "shallow").read_text() == f"other\n{NEW}\n"
    # `repack -Ad` then `prune --expire=now` deletes the original object.
    # A real repository that proves `cat-file -e` fails runs over a second (STA-107).
    assert ["reflog", "expire", "--expire=now", "--all"] in answered.calls
    assert ["repack", "-Ad"] in answered.calls
    assert ["prune", "--expire=now"] in answered.calls


def test_a_served_commit_without_plugin_evals_keeps_its_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A case commit that has no plugin evals is left as it is, object and all."""
    bare = tmp_path / "served.git"
    answered = _drop(monkeypatch, bare, listing="")

    assert answered.calls == [
        ["rev-parse", "--verify", "refs/heads/main^{commit}"],
        ["ls-tree", "--name-only", BASE, "--", EVALS],
    ]
    assert answered.commits == []
    assert (bare / "shallow").read_text() == f"other\n{BASE}\n"


def test_a_served_commit_drops_a_signature_over_the_old_tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A signature over the case commit's old tree is not kept on the commit the world serves."""
    answered = _drop(monkeypatch, tmp_path / "served.git", listing=f"{EVALS}/goal.md\n")
    served = answered.commits[0]
    header = served.split("\n\n", 1)[0]

    assert "gpgsig" not in header
    assert "not-a-real-signature" not in served
    assert f"parent {PARENT}" in header
    assert header.startswith(f"tree {NEW_TREE}\n")


def test_a_missing_repository_is_left_unchanged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A repository that was never copied is not rewritten."""

    def run(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        """Git is not called when there is no served repository."""
        raise AssertionError(args)

    monkeypatch.setattr(world.subprocess, "run", run)
    world.drop_plugin_evals(tmp_path / "absent.git", "main")

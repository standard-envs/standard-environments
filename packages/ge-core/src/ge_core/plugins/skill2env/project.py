"""Pinned project acquisition and immutable copies for authoring attempts."""

from __future__ import annotations

import shutil
from pathlib import Path

from ge_core.layer_manifest import digest_bytes, encode_layer_manifest, tree_entries
from ge_core.plugins.skill2env.contracts import (
    MAX_PROJECT_BYTES,
    MAX_PROJECT_FILES,
    validate_regular_tree,
)

# Only trusted acquisition code runs here; project hooks and LFS downloads stay off.
ACQUIRE_SCRIPT = r"""
set -euo pipefail
export GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null
export GIT_TERMINAL_PROMPT=0 GIT_LFS_SKIP_SMUDGE=1 HOME=/project
mkdir /project/repository
cd /project/repository
git init --quiet --template=
git config core.hooksPath /dev/null
git config core.autocrlf false
git config core.fsmonitor false
git config core.symlinks false
git -c protocol.version=2 fetch --quiet --depth=1 --no-tags "$1" "$2" ${3:+"$3"}
test "$(git rev-parse "$2^{commit}")" = "$2"
if test -n "$3"; then
  test "$(git rev-parse "$3^{commit}")" = "$3"
  git update-ref refs/skill2env/comparison "$3"
fi
node -e '
const {execFileSync}=require("node:child_process");
const entries=execFileSync("git", ["ls-tree", "-rz", process.argv[1]],
  {maxBuffer: 8*1024*1024}).toString().split("\0");
if (entries.some(e => /^160000 /.test(e)))
  throw Error("Project submodules are unsupported");
' "$2"
git -c advice.detachedHead=false checkout --quiet --detach "$2"
"""


def snapshot_digest(root: Path) -> str:
    """Fingerprint every acquired byte and executable mode, including Git objects."""
    validate_regular_tree(
        root, max_files=MAX_PROJECT_FILES, max_bytes=MAX_PROJECT_BYTES
    )
    for path in root.rglob("*"):
        if path.is_file() and ".git" not in path.relative_to(root).parts:
            with path.open("rb") as file:
                if file.read(128).startswith(
                    b"version https://git-lfs.github.com/spec/v1\n"
                ):
                    raise ValueError("project requires unsupported Git LFS objects")
    return digest_bytes(encode_layer_manifest(tree_entries(root)))


def stage_project(snapshot: Path, workspace: Path) -> None:
    """Give an authoring attempt its own copy of the acquired project."""
    shutil.copytree(snapshot, workspace / "project")


def verify_task_project(snapshot: Path, task: Path) -> None:
    """Refuse tasks that replaced the requested initial checkout or its Git objects."""
    actual = task / "environment" / "project"
    validate_regular_tree(actual)
    if initial_project_digest(actual) != initial_project_digest(snapshot):
        raise ValueError("task project differs from the supplied commit snapshot")


def initial_project_digest(root: Path) -> str:
    """Bind source, modes and original objects without Git's mutable index/logs."""
    entries = [
        entry
        for entry in tree_entries(root)
        if not entry.path.startswith(".git/")
        or entry.path.startswith((".git/objects/", ".git/refs/"))
        or entry.path in {".git/HEAD", ".git/shallow", ".git/packed-refs"}
    ]
    return digest_bytes(encode_layer_manifest(entries))

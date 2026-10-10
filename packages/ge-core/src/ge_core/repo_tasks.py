"""The eval tasks a repository commits: found in its git tree, then packed one folder
at a time as the `.tar.gz` the bundle store reads, each file streamed through."""

from __future__ import annotations

import tarfile
import zlib
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass

from ge_core.github_app import TreeEntry

#: The file that makes a folder a task.
TASK_FILE = "task.toml"
#: Git's modes for a regular and an executable file; links and submodules are skipped.
REGULAR_MODES = {"100644": 0o644, "100755": 0o755}


@dataclass(frozen=True, slots=True)
class TaskFolder:
    """A folder holding a `task.toml`, and the git tree sha its contents hash to."""

    path: str
    tree_sha: str


@dataclass(frozen=True, slots=True)
class FolderFiles:
    """A task folder's regular files (paths relative to it) and its gate result file."""

    files: tuple[TreeEntry, ...]
    evidence: TreeEntry | None


def task_folders(entries: Sequence[TreeEntry], root: str) -> list[TaskFolder]:
    """Every folder at or under *root* holding a `task.toml`, by path; a `task.toml`
    inside another task's folder belongs to that task."""
    root = root.strip("/")
    trees = {entry.path: entry.sha for entry in entries if entry.kind == "tree"}
    holders = sorted(
        entry.path.rpartition("/")[0]
        for entry in entries
        if entry.kind == "blob"
        and entry.path.rpartition("/")[2] == TASK_FILE
        and (not root or entry.path.startswith(f"{root}/"))
    )
    found: list[TaskFolder] = []
    for path in holders:
        if path in trees and not any(
            path.startswith(f"{task.path}/") for task in found
        ):
            found.append(TaskFolder(path=path, tree_sha=trees[path]))
    return found


def folder_files(entries: Sequence[TreeEntry], evidence: str) -> FolderFiles:
    """Split one folder's recursive listing into the files a bundle holds and the gate
    result, which stays out so re-running the gate does not make a new version."""
    blobs = [
        entry
        for entry in entries
        if entry.kind == "blob" and entry.mode in REGULAR_MODES
    ]
    gate = next((entry for entry in blobs if entry.path == evidence), None)
    return FolderFiles(
        files=tuple(entry for entry in blobs if entry is not gate), evidence=gate
    )


async def packed(
    files: Sequence[TreeEntry], read: Callable[[TreeEntry], AsyncIterator[bytes]]
) -> AsyncIterator[bytes]:
    """*files* as a `.tar.gz`, owner and times zeroed, each read through *read*; a
    file whose length differs from the tree's is refused with ValueError."""
    zipper = zlib.compressobj(6, zlib.DEFLATED, 16 + zlib.MAX_WBITS)
    for entry in files:
        info = tarfile.TarInfo(entry.path)
        info.size = entry.size
        info.mode = REGULAR_MODES[entry.mode]
        if header := zipper.compress(info.tobuf(tarfile.PAX_FORMAT, "utf-8")):
            yield header
        seen = 0
        async for chunk in read(entry):
            seen += len(chunk)
            if seen > entry.size:
                break
            if out := zipper.compress(chunk):
                yield out
        if seen != entry.size:
            raise ValueError(
                f"{entry.path} is not the {entry.size} bytes its tree says"
            )
        pad = -entry.size % tarfile.BLOCKSIZE
        if pad and (out := zipper.compress(bytes(pad))):
            yield out
    yield zipper.compress(bytes(2 * tarfile.BLOCKSIZE)) + zipper.flush()

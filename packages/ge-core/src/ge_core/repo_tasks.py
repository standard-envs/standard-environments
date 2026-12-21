"""The eval tasks a repository commits: found in its git tree, each folder's files and
gate result told apart, and the content-store pointers a folder may commit."""

from __future__ import annotations

import tomllib
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import PurePosixPath

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ge_cli_core.job_history import history_member, job_trials
from ge_cli_core.repo_manifest import CommittedTasks, package_names
from ge_core.github_app import TreeEntry
from ge_core.layer_manifest import LayerEntry

#: The file that makes a folder a task.
TASK_FILE = "task.toml"
#: A task file ending in this names a layer manifest in the content store; its files
#: stand in the folder the pointer's name gives, as if committed there.
POINTER_SUFFIX = ".cas.toml"
#: Git's modes for a regular and an executable file; links and submodules are skipped.
REGULAR_MODES = {"100644": 0o644, "100755": 0o755}
#: GitHub reads one process holds open across every folder and import; GitHub allows 100
#: concurrent requests, so two imports of eight folders stay under it.
GITHUB_READS_IN_FLIGHT = 64


@dataclass(frozen=True, slots=True)
class TaskFolder:
    """A folder holding a `task.toml`, and the git tree sha its contents hash to."""

    path: str
    tree_sha: str


@dataclass(frozen=True, slots=True)
class FolderFiles:
    """A folder's regular files (paths relative to it), its gate result file, and the
    links and submodules a version cannot hold."""

    files: tuple[TreeEntry, ...]
    evidence: TreeEntry | None
    skipped: tuple[str, ...] = ()
    history: tuple[TreeEntry, ...] = ()


def under(root: str, path: str) -> bool:
    """Whether a repository *path* lies below the tasks folder *root*."""
    # Git paths carry no "./" segments, and "." is the root `relative_repo_path` allows.
    root = PurePosixPath(root.strip("/") or ".").as_posix()
    return root == "." or path.startswith(f"{root}/")


def at_or_under(root: str, path: str) -> bool:
    """Whether a repository *path* is the tasks folder *root* or lies below it, as the
    folders `task_folders` reads do."""
    return path == PurePosixPath(root.strip("/") or ".").as_posix() or under(root, path)


def task_folders(
    entries: Sequence[TreeEntry], root: str, *, packages: bool = False
) -> list[TaskFolder]:
    """Every folder at or under *root* holding a `task.toml`, by path; a `task.toml`
    inside another task's folder belongs to that task."""
    trees = {entry.path: entry.sha for entry in entries if entry.kind == "tree"}
    if packages:
        prefix = "" if root == "." else f"{root}/"
        paths = {
            entry.path.removeprefix(prefix)
            for entry in entries
            if entry.kind == "blob" and entry.path.startswith(prefix)
        }
        return [
            TaskFolder(prefix + name, trees[prefix + name])
            for name in package_names(paths)
        ]
    holders = sorted(
        entry.path.rpartition("/")[0]
        for entry in entries
        if entry.kind == "blob"
        and entry.path.rpartition("/")[2] == TASK_FILE
        and under(root, entry.path)
    )
    found: list[TaskFolder] = []
    taken: set[str] = set()
    for path in holders:
        # Review note (PR 804): a task.toml at the repository root is not a task. Tasks
        # are folders under the root; the whole repository as one folder would pull
        # every file it commits (151 MB for code_review_private) into one version.
        # An enclosing task is one of the path's ancestors: a lookup each, not a scan.
        parts = path.split("/")
        if path in trees and not any(
            "/".join(parts[:depth]) in taken for depth in range(1, len(parts))
        ):
            taken.add(path)
            found.append(TaskFolder(path=path, tree_sha=trees[path]))
    return found


def history_folders(entries: Sequence[TreeEntry]) -> set[str]:
    """Find recognized regular trial markers, even under a root named jobs."""
    found = set()
    for entry in entries:
        if entry.kind != "blob" or entry.mode not in REGULAR_MODES:
            continue
        parts = entry.path.split("/")
        for i, part in enumerate(parts):
            if part == "jobs" and job_trials(["/".join(parts[i:])]):
                found.add("/".join(parts[:i]))
    return found


def folder_files(
    entries: Sequence[TreeEntry],
    evidence: str,
    *,
    package: CommittedTasks | None = None,
) -> FolderFiles:
    """Split one folder's listing into the bundle's files, the gate result (kept out so
    re-running the gate makes no new version) and the links and submodules."""
    gate = None
    history = []
    jobs = job_trials(
        e.path for e in entries if e.kind == "blob" and e.mode in REGULAR_MODES
    )
    files = []
    skipped = []
    for entry in entries:
        if entry.kind not in {"blob", "commit"}:
            continue
        if (
            entry.path == evidence
            and entry.kind == "blob"
            and entry.mode in REGULAR_MODES
        ):
            gate = entry
            continue
        if entry.path.startswith("jobs/"):
            if (
                history_member(entry.path, jobs)
                and entry.mode in REGULAR_MODES
                and entry.kind == "blob"
            ):
                history.append(entry)
            continue
        if package is not None:
            dest = package.package_path(entry.path)
            if dest is None:
                continue
            entry = replace(entry, path=dest)
        if entry.kind == "commit" or entry.mode not in REGULAR_MODES:
            skipped.append(entry.path)
        else:
            files.append(entry)
    return FolderFiles(tuple(files), gate, tuple(skipped), tuple(history))


class StorePointer(BaseModel):
    """A pointer file's contents: the layer manifest by digest, and the folder inside it
    whose files the task holds (the whole manifest when empty)."""

    model_config = ConfigDict(extra="forbid")

    manifest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    prefix: str = ""


def parse_pointer(path: str, raw: bytes) -> StorePointer:
    """The pointer file at *path*, or ValueError naming what is wrong with it."""
    try:
        return StorePointer.model_validate(tomllib.loads(raw.decode("utf-8")))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError, ValidationError) as exc:
        raise ValueError(f"{path} is not a content-store pointer: {exc}") from exc


def pointed_files(
    path: str, pointer: StorePointer, entries: Sequence[LayerEntry]
) -> list[TreeEntry]:
    """The files *pointer* names, as tree entries in the folder its file name gives;
    each entry's `sha` is the file's content-store digest."""
    folder = path.removesuffix(POINTER_SUFFIX)
    if not folder or folder.endswith("/"):
        raise ValueError(f"{path} names no folder: call it <folder>{POINTER_SUFFIX}")
    prefix = pointer.prefix.strip("/")
    prefix = f"{prefix}/" if prefix else ""
    found = [
        TreeEntry(
            path=f"{folder}/{entry.path.removeprefix(prefix)}",
            mode="100755" if (entry.mode or 0) & 0o111 else "100644",
            kind="blob",
            sha=entry.digest,
            size=entry.size or 0,
        )
        for entry in entries
        if not entry.directory
        and entry.digest is not None
        and entry.path.startswith(prefix)
    ]
    if not found:
        raise ValueError(f"{path}: {pointer.manifest} holds no file under {prefix!r}")
    return found

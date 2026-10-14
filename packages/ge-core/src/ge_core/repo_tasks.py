"""The eval tasks a repository commits: found in its git tree, then packed one folder
at a time as the `.tar.gz` the bundle store reads, each file streamed through."""

from __future__ import annotations

import asyncio
import tarfile
import tomllib
import zlib
from collections import deque
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Sequence
from contextlib import aclosing
from dataclasses import dataclass
from pathlib import PurePosixPath

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ge_core.github_app import TreeEntry
from ge_core.layer_manifest import LayerEntry

#: The file that makes a folder a task.
TASK_FILE = "task.toml"
#: A task file ending in this names a layer manifest in the content store; its files
#: stand in the folder the pointer's name gives, as if committed there.
POINTER_SUFFIX = ".cas.toml"
#: Git's modes for a regular and an executable file; links and submodules are skipped.
REGULAR_MODES = {"100644": 0o644, "100755": 0o755}
#: Files of one folder read from GitHub at once; eight folders at a time stay inside
#: httpx's default pool of 100 connections.
FILES_IN_FLIGHT = 8
#: GitHub reads one process holds open across every folder and import; GitHub allows 100
#: concurrent requests, so two imports of eight folders stay under it.
GITHUB_READS_IN_FLIGHT = 64


def bounded(
    read: Callable[[TreeEntry], AsyncGenerator[bytes]], slots: asyncio.Semaphore
) -> Callable[[TreeEntry], AsyncGenerator[bytes]]:
    """*read*, holding one of *slots* from a read's start until it is closed."""

    async def held(entry: TreeEntry) -> AsyncGenerator[bytes]:
        """*entry*'s chunks once a slot is free; the slot is freed when this closes."""
        async with slots, aclosing(read(entry)) as chunks:
            async for chunk in chunks:
                yield chunk

    return held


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


def under(root: str, path: str) -> bool:
    """Whether a repository *path* lies below the tasks folder *root*."""
    # Git paths carry no "./" segments, and "." is the root `relative_repo_path` allows.
    root = PurePosixPath(root.strip("/") or ".").as_posix()
    return root == "." or path.startswith(f"{root}/")


def at_or_under(root: str, path: str) -> bool:
    """Whether a repository *path* is the tasks folder *root* or lies below it, as the
    folders `task_folders` reads do."""
    return path == PurePosixPath(root.strip("/") or ".").as_posix() or under(root, path)


def task_folders(entries: Sequence[TreeEntry], root: str) -> list[TaskFolder]:
    """Every folder at or under *root* holding a `task.toml`, by path; a `task.toml`
    inside another task's folder belongs to that task."""
    trees = {entry.path: entry.sha for entry in entries if entry.kind == "tree"}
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


def folder_files(entries: Sequence[TreeEntry], evidence: str) -> FolderFiles:
    """Split one folder's listing into the bundle's files, the gate result (kept out so
    re-running the gate makes no new version) and the links and submodules."""
    blobs = [
        entry
        for entry in entries
        if entry.kind == "blob" and entry.mode in REGULAR_MODES
    ]
    gate = next((entry for entry in blobs if entry.path == evidence), None)
    skipped = tuple(
        entry.path
        for entry in entries
        if entry.kind == "commit"
        or (entry.kind == "blob" and entry.mode not in REGULAR_MODES)
    )
    return FolderFiles(
        files=tuple(entry for entry in blobs if entry is not gate),
        evidence=gate,
        skipped=skipped,
    )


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


Opened = tuple[bytes, AsyncGenerator[bytes]]


async def _opened(
    read: Callable[[TreeEntry], AsyncGenerator[bytes]], entry: TreeEntry
) -> Opened:
    """*entry*'s stream with its first chunk read, so GitHub's answer has begun."""
    chunks = read(entry)
    try:
        return await anext(chunks, b""), chunks
    except BaseException:
        await chunks.aclose()
        raise


async def _rest(first: bytes, chunks: AsyncGenerator[bytes]) -> AsyncGenerator[bytes]:
    """*first*, then the rest of *chunks*; the caller closes *chunks*."""
    if first:
        yield first
    async for chunk in chunks:
        yield chunk


async def _release(ahead: deque[asyncio.Task[Opened]]) -> None:
    """Cancel the reads opened ahead and close any that had already begun."""
    for task in ahead:
        task.cancel()
    for task in ahead:
        try:
            _, chunks = await task
        except (asyncio.CancelledError, Exception):
            continue
        await chunks.aclose()


async def packed(
    files: Sequence[TreeEntry], read: Callable[[TreeEntry], AsyncGenerator[bytes]]
) -> AsyncIterator[bytes]:
    """*files* as a `.tar.gz`, owner and times zeroed, each read through *read* and
    closed when done; a length other than the tree's is refused with ValueError."""
    zipper = zlib.compressobj(6, zlib.DEFLATED, 16 + zlib.MAX_WBITS)
    upcoming = iter(files)
    # Up to FILES_IN_FLIGHT answers begin at once; each holds only its first chunk.
    ahead: deque[asyncio.Task[Opened]] = deque()

    try:
        for entry in files:
            # Topped up only once the previous file closed, so at most FILES_IN_FLIGHT.
            while (
                len(ahead) < FILES_IN_FLIGHT
                and (nxt := next(upcoming, None)) is not None
            ):
                ahead.append(asyncio.ensure_future(_opened(read, nxt)))
            # Popped only once open, so a cancel while waiting leaves it for _release.
            first, chunks = await asyncio.shield(ahead[0])
            ahead.popleft()
            try:
                info = tarfile.TarInfo(entry.path)
                info.size = entry.size
                info.mode = REGULAR_MODES[entry.mode]
                header = zipper.compress(info.tobuf(tarfile.PAX_FORMAT, "utf-8"))
                if header:
                    yield header
                seen = 0
                async with aclosing(_rest(first, chunks)) as stream:
                    async for chunk in stream:
                        seen += len(chunk)
                        if seen > entry.size:
                            break
                        if out := zipper.compress(chunk):
                            yield out
            finally:
                await chunks.aclose()
            if seen != entry.size:
                raise ValueError(
                    f"{entry.path} is not the {entry.size} bytes its tree says"
                )
            pad = -entry.size % tarfile.BLOCKSIZE
            if pad and (out := zipper.compress(bytes(pad))):
                yield out
    finally:
        await _release(ahead)
    yield zipper.compress(bytes(2 * tarfile.BLOCKSIZE)) + zipper.flush()

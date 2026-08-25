"""Strict Harbor dataset trees, small enough to test the curator against.

The corpus the curator exists for is 169.50 GB over 480 tasks and 85,218
files, and the one structural fact it turns on reproduces in a few hundred
bytes: world payloads are shared byte-identically between tasks, while the SMB
export that holds them reports `st_nlink == 1` for every one of them. Every
tree written here therefore puts `shared_payload` into more than one task, so
the digest-keyed dedup path has something real to collapse and a link-count
implementation has something real to miss.

The trees are strict in Harbor's sense rather than ours: `tasks/dataset.toml`
states the member order and each member's content digest, and each member is a
directory `parse_bundle` accepts. Nothing here is hand-assembled around the
curator's expectations -- the digests in `dataset.toml` come from
`harbor_content_digest` over the tree that was just written, the same function
the importer re-derives with.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from ge_api.services.bundles import harbor_content_digest
from ge_api.services.harbor_dataset_curate import (
    _ObjectStore,
)

DATASET_ORG = "fixture"
DATASET_NAME = f"{DATASET_ORG}/strict-harbor"

#: Shared between every task on purpose. `instruction.md` and `tests/test.sh`
#: are byte-identical across members so a fixture with three tasks has more
#: files than objects even before the world payload is counted.
INSTRUCTION = b"Do the fixture thing, then stop.\n"
TEST_SCRIPT = b"#!/bin/sh\nexit 0\n"


def _task_toml(org: str, name: str) -> bytes:
    """The smallest `task.toml` `parse_bundle` and `_topology` both accept."""
    lines = [
        'schema_version = "1.4"',
        "",
        "[task]",
        f'name = "{org}/{name}"',
        'version = "1.0.0"',
        f'description = "Strict Harbor fixture task {name}."',
        "",
        "[metadata]",
        "criteria_count = 0",
        'domain = "fixture"',
        "",
        "[verifier]",
        'environment_mode = "separate"',
        "",
        "[environment]",
        'docker_image = "fixture-env:1.0.0"',
    ]
    return ("\n".join(lines) + "\n").encode()


def write_strict_harbor_tree(
    root: Path,
    *,
    tasks: Sequence[str],
    shared_payload: bytes,
    org: str = DATASET_ORG,
    extra_files: Mapping[str, tuple[bytes, int]] | None = None,
) -> Path:
    """Write a strict Harbor dataset tree and return its root.

    `tasks` is written into `tasks/dataset.toml` in the order given, which is
    the ordinal order the curator must honour -- the names are deliberately not
    sorted by the callers that care.

    `extra_files` maps a task-relative path to its bytes and its mode, and is
    written into every member before the member digests are taken. A test that
    adds a file afterwards is testing the declared-digest check instead of
    whatever it meant to test.
    """
    tasks_root = root / "tasks"
    tasks_root.mkdir(parents=True)
    for name in tasks:
        task_root = tasks_root / name
        (task_root / "tests").mkdir(parents=True)
        (task_root / "environment").mkdir()
        (task_root / "task.toml").write_bytes(_task_toml(org, name))
        (task_root / "instruction.md").write_bytes(INSTRUCTION)
        script = task_root / "tests/test.sh"
        script.write_bytes(TEST_SCRIPT)
        script.chmod(0o755)
        (task_root / "environment/world.bin").write_bytes(shared_payload)
        for relative, (payload, mode) in (extra_files or {}).items():
            extra = task_root / relative
            extra.parent.mkdir(parents=True, exist_ok=True)
            extra.write_bytes(payload)
            extra.chmod(mode)

    lines = [
        "[dataset]",
        f'name = "{org}/strict-harbor"',
        'version = "1.0.0"',
        'description = "Strict Harbor fixture dataset."',
        "",
    ]
    for name in tasks:
        lines.extend(
            [
                "[[tasks]]",
                f'name = "{org}/{name}"',
                f'digest = "{harbor_content_digest(tasks_root / name)}"',
                "",
            ]
        )
    (tasks_root / "dataset.toml").write_text("\n".join(lines), encoding="utf-8")
    return root


def hook_absorb(
    monkeypatch: pytest.MonkeyPatch,
    *,
    relative: str,
    action: Callable[[], None],
    after: bool = False,
) -> None:
    """Run `action` immediately before or after the curator absorbs one file.

    The curator's two identity guards -- the file one between the walk's
    `os.stat` and the reader's `os.open`, and the directory one after a
    recursion returns -- only fire when the source tree changes underneath the
    walk. No fixture can arrange that from the outside, because the window is
    inside a single call. This opens it.

    `_walk` calls `absorb` positionally, so the file's task-relative path is
    the fourth argument.
    """
    original = _ObjectStore.absorb

    def wrapper(self: Any, *args: Any, **kwargs: Any) -> Any:
        matched = len(args) > 3 and args[3] == relative
        if matched and not after:
            action()
        result = original(self, *args, **kwargs)
        if matched and after:
            action()
        return result

    monkeypatch.setattr(_ObjectStore, "absorb", wrapper)


def reverse_scandir(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make every directory listing arrive in reverse order.

    Directory order belongs to the filesystem, not to the curator: ext4, APFS
    and an SMB export all disagree about it, and this corpus is read over SMB.
    Two runs in one process share whatever order the local filesystem happens
    to give, so a determinism test that only runs twice cannot see an order
    dependency at all -- it has to be introduced.

    Entries are materialised while the real scanner is open, so the `name` the
    walk reads is already resolved by the time the descriptor closes.
    """
    real_scandir = os.scandir

    class _Reversed:
        def __init__(self, entries: list[Any]) -> None:
            self._entries = entries

        def __enter__(self) -> _Reversed:
            return self

        def __exit__(self, *_: object) -> bool:
            return False

        def __iter__(self) -> Any:
            return iter(self._entries)

    def scandir(path: Any = ".") -> Any:
        with real_scandir(path) as scanner:
            return _Reversed(list(scanner)[::-1])

    monkeypatch.setattr(os, "scandir", scandir)


def inflate_staged_reads(monkeypatch: pytest.MonkeyPatch, *, extra: int) -> None:
    """Make every read inside the curator's staging loop over-return.

    `st_size` is checked once before the read and `copied` is checked on every
    chunk inside it. Only a file whose declared size is a lie separates the
    two -- an export racing an unpack, a stat taken before a write landed --
    so the fault goes in at the read rather than being faked at the stat.

    Scoped to the staging loop: reads of `tasks/dataset.toml` go through the
    same `os.read`, and inflating those would corrupt the descriptor instead
    of testing the cap.
    """
    real_read = os.read
    depth: list[bool] = []
    original_stage = _ObjectStore._stage

    def staged(self: Any, *args: Any, **kwargs: Any) -> Any:
        depth.append(True)
        try:
            return original_stage(self, *args, **kwargs)
        finally:
            depth.pop()

    def read(fd: int, size: int) -> bytes:
        chunk = real_read(fd, size)
        return chunk + b"\0" * extra if depth and chunk else chunk

    monkeypatch.setattr(_ObjectStore, "_stage", staged)
    monkeypatch.setattr(os, "read", read)

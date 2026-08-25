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
from typing import Any, Literal

import pytest

from ge_api.services.bundles import harbor_content_digest
from ge_api.services.harbor_dataset_curate import (
    CuratedApp,
    CuratedTool,
    CurationFile,
    _ObjectStore,
)
from ge_api.services.harbor_dataset_import import HarborRecord, ProvenanceRecord

DATASET_ORG = "fixture"
DATASET_NAME = f"{DATASET_ORG}/strict-harbor"

#: Shared between every task on purpose. `instruction.md` and `tests/test.sh`
#: are byte-identical across members so a fixture with three tasks has more
#: files than objects even before the world payload is counted.
INSTRUCTION = b"Do the fixture thing, then stop.\n"
TEST_SCRIPT = b"#!/bin/sh\nexit 0\n"


def _task_toml(org: str, name: str, servers: Sequence[str] = ()) -> bytes:
    """The smallest `task.toml` `parse_bundle` and `_topology` both accept.

    `servers` writes the four fields APEX's 4,376 MCP declarations carry, and
    only those four: `name`, `transport`, `command`, `args`. A fixture that
    declared more would let a curator pass here by reading something the real
    corpus does not have.
    """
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
    for server in servers:
        lines.extend(
            [
                "",
                "[[environment.mcp_servers]]",
                f'name = "{server}"',
                'transport = "stdio"',
                'command = "/usr/local/bin/apex-mcp"',
                f'args = ["{server}"]',
            ]
        )
    return ("\n".join(lines) + "\n").encode()


def _write_runtime_shim(
    root: Path, servers: Sequence[str], state_locations: Mapping[str, str]
) -> None:
    """The `case` arm shape `environment/runtime/apex-mcp` really has.

    Harbor's MCP declaration carries no `cwd` and no `env`, so APEX supplies
    both from a bash shim keyed on the server name. That shim is the only place
    in the corpus that says anything about statefulness, which is why the
    curator reads it and why the fixture writes the same shape rather than a
    convenient one.
    """
    arms = []
    for server in servers:
        location = state_locations.get(server)
        exports = (
            f"export HAS_STATE=true STATE_LOCATION={location}"
            if location
            else f"export APP_{server.upper()}_DATA_ROOT=/filesystem"
        )
        arms.append(f"  {server})\n    {exports} ;;")
    shim = root / "environment/runtime/apex-mcp"
    shim.parent.mkdir(parents=True, exist_ok=True)
    shim.write_text(
        "#!/bin/bash\nset -euo pipefail\n\n"
        'case "$SERVER" in\n'
        + "\n".join(arms)
        + '\n  *)\n    echo "apex-mcp: unknown server" >&2\n    exit 2 ;;\nesac\n',
        encoding="utf-8",
    )
    shim.chmod(0o755)


def write_strict_harbor_tree(
    root: Path,
    *,
    tasks: Sequence[str],
    shared_payload: bytes,
    org: str = DATASET_ORG,
    extra_files: Mapping[str, tuple[bytes, int]] | None = None,
    servers: Sequence[str] = (),
    server_trees: Mapping[str, str] | None = None,
    runtime_state_locations: Mapping[str, str] | None = None,
) -> Path:
    """Write a strict Harbor dataset tree and return its root.

    `tasks` is written into `tasks/dataset.toml` in the order given, which is
    the ordinal order the curator must honour -- the names are deliberately not
    sorted by the callers that care.

    `extra_files` maps a task-relative path to its bytes and its mode, and is
    written into every member before the member digests are taken. A test that
    adds a file afterwards is testing the declared-digest check instead of
    whatever it meant to test.

    `servers` declares MCP servers in every member and writes the dataset-level
    `environment/mcps/<tree>/mcp_servers/<server>` tree each one maps to, where
    `server_trees` names the tree and the server's own name is the default. The
    real corpus needs both spellings: ten of its trees are named for something
    other than the server inside them, and `fmp` holds two servers.
    `runtime_state_locations` gives the named servers a `STATE_LOCATION` in the
    runtime shim; a server absent from it is one the shim says nothing about.
    All of it lives outside `tasks/`, exactly as it does in the real corpus, so
    none of it changes a member digest.
    """
    tasks_root = root / "tasks"
    tasks_root.mkdir(parents=True)
    for server in servers:
        tree = (server_trees or {}).get(server, server)
        package = root / f"environment/mcps/{tree}/mcp_servers/{server}"
        package.mkdir(parents=True)
        # One real file, so the component tree the curator walks has bytes to
        # hash and its `directory_digest` is not the empty-tree constant.
        (package / "main.py").write_bytes(f"# {server}\n".encode())
    if runtime_state_locations is not None:
        _write_runtime_shim(root, servers, runtime_state_locations)
    for name in tasks:
        task_root = tasks_root / name
        (task_root / "tests").mkdir(parents=True)
        (task_root / "environment").mkdir()
        (task_root / "task.toml").write_bytes(_task_toml(org, name, servers))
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


def curation_file_for(
    servers: Sequence[str] = (),
    *,
    omit: str | None = None,
    origin: Literal["vendored", "user_published"] = "user_published",
    tools: Sequence[str] = (),
    reviewed_by: str | None = "fixture-reviewer",
    component_path: str | None = None,
    is_stateful: bool = False,
) -> CurationFile:
    """The declarations no strict Harbor tree carries, for one fixture dataset.

    Harbor's version and the dataset's provenance are statements a human makes
    about the corpus; nothing on disk records either. Every app in `servers` is
    complete by default, so a test asking about one gap gets one gap: `omit`
    empties a single field, `reviewed_by=None` withholds the manual
    destructive-tool review, and `component_path` states a mapping the source
    tree does not have.

    `origin` defaults to `user_published`, which is the strict half of the
    gate: a fixture that defaulted to `vendored` would make every existing
    refusal test pass for the wrong reason.
    """
    curated_tools = [
        CuratedTool(
            name=tool,
            description=None,
            is_destructive=False,
            rationale="fixture tool",
            review="confirmed" if reviewed_by else "pending",
        )
        for tool in tools
    ]
    values: dict[str, Any] = {
        "source_repo_url": "https://example.invalid/fixture-app.git",
        "source_commit": "b" * 40,
        "license_expression": "MIT",
        "install_lines": ["pip install fixture-app==1.0.0"],
        "state_dump_command": "tar -cf - -C /state ." if is_stateful else "",
        "state_dump_path": "/state" if is_stateful else "",
    }
    if omit is not None:
        values[omit] = None if omit == "install_lines" else ""
    return CurationFile(
        harbor=HarborRecord(version="0.1.0", source_commit=None),
        provenance=ProvenanceRecord(
            upstream="urn:ge:test:ticket116:strict-harbor",
            license_expression="UNKNOWN",
            license_source=None,
            source_digest=None,
            notices=[],
        ),
        apps={
            server: CuratedApp(
                identity=f"fixture-{server}".replace("_", "-"),
                slug=f"fixture-{server}".replace("_", "-"),
                version="1.0.0",
                origin=origin,
                component_path=component_path or f"environment/mcps/{server}",
                description=None,
                is_stateful=is_stateful,
                seed_data_digest=None,
                tools=curated_tools,
                credentials=[],
                reviewed_by=reviewed_by or "",
                reviewed_at="2026-08-25" if reviewed_by else "",
                **values,
            )
            for server in servers
        },
    )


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


#: The smallest curation file `read_curation_file` accepts. `[harbor]` and
#: `[provenance]` have no defaults on purpose -- a dataset whose provenance
#: nobody stated is the case the file exists to refuse -- so a fixture that
#: writes only `[apps]` is refused before the curator sees the tree. TOML has
#: no null literal; `""` is how the reader is told "absent" for the three
#: fields V1 makes nullable.
MINIMAL_CURATION_TOML = """\
[harbor]
version = "0.1.0"
source_commit = ""

[provenance]
upstream = "urn:ge:test:ticket116:strict-harbor"
license_expression = "UNKNOWN"
license_source = ""
source_digest = ""
notices = []
"""


def write_curation_toml(path: Path) -> Path:
    """Write the minimal on-disk curation file and return its path.

    The CLI takes a path rather than a `CurationFile`, so the tests that go
    through `main` need the file the operator would actually write. Nothing
    here curates an app: a dataset that declares a server is meant to be
    refused by these bytes, which is what the exit-code-3 test asserts.
    """
    path.write_text(MINIMAL_CURATION_TOML, encoding="utf-8")
    return path

"""`ManifestPath` answers the way `pathlib.Path` does over the same tree."""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Callable, Iterable
from pathlib import Path

import pytest

from ge_core import task_tree
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.bundle import admission_view
from ge_core.layer_manifest import (
    REGULAR_MODE,
    LayerEntry,
    decode_layer_manifest,
    digest_bytes,
    encode_layer_manifest,
    tree_entries,
)
from ge_core.task_tree import ManifestPath, ManifestTree


def _both(tmp_path: Path) -> tuple[Path, ManifestPath]:
    """One small tree on disk and the same tree read from its manifest."""
    root = tmp_path / "tree"
    (root / "verifier").mkdir(parents=True)
    (root / "verifier" / "reward.json").write_text("{}")
    return root, ManifestTree(tuple(tree_entries(root)), {}).root


@pytest.mark.parametrize(
    ("relative", "error"),
    [("steps", FileNotFoundError), ("verifier/reward.json", NotADirectoryError)],
)
def test_iterdir_raises_what_pathlib_raises(
    tmp_path: Path, relative: str, error: type[OSError]
) -> None:
    """A reader that treats a missing directory as empty catches
    `FileNotFoundError`; any other error would read as malformed evidence."""
    disk, stored = _both(tmp_path)
    for root in (disk, stored):
        with pytest.raises(error):
            list((root / relative).iterdir())


class _CountingStorage:
    """A store that counts each object it opens, over a local one."""

    def __init__(self, inner) -> None:
        """Wrap *inner*, recording nothing yet."""
        self.inner = inner
        self.opened: list[str] = []

    def open_reader(self, digest: str, *, expected_size: int):
        """Record the open, then read through *inner*."""
        self.opened.append(digest)
        return self.inner.open_reader(digest, expected_size=expected_size)


async def _lazy(tmp_path: Path, *, max_read: int | None, budget: int):
    """A stored trial whose files are read lazily, and the store that counts it."""
    from ge_core.task_tree import LazyFiles

    root = tmp_path / "trial"
    (root / "agent").mkdir(parents=True)
    (root / "agent" / "trajectory.json").write_text('{"steps": []}' + " " * 4096)
    (root / "verifier").mkdir()
    (root / "verifier" / "test-stdout.txt").write_text("head\n" * 1000 + "the tail\n")
    store = LocalFileStorage(tmp_path / "bucket")
    stored = await store.put_dir_layered(root)
    entries = decode_layer_manifest(await store.get_bytes(stored.digest))
    counting = _CountingStorage(store)
    sources = {e.path: (counting, e) for e in entries if not e.directory}
    files = LazyFiles(sources, max_read=max_read, budget=budget)  # type: ignore[arg-type]
    return ManifestTree(tuple(entries), files).root, counting


async def test_an_over_cap_file_is_refused_before_any_transfer(tmp_path: Path) -> None:
    """A reader checks size from the manifest and a read past the cap fails
    as an unreadable file would, having opened nothing."""
    from ge_core.task_tree import FileTooLarge

    root, counting = await _lazy(tmp_path, max_read=1024, budget=1 << 20)
    trajectory = root / "agent" / "trajectory.json"

    assert trajectory.stat().st_size > 1024
    with pytest.raises(FileTooLarge):
        trajectory.read_bytes()
    assert counting.opened == []


async def test_a_streamed_over_cap_file_is_refused_before_any_transfer(
    tmp_path: Path,
) -> None:
    """Review (layer 5): a capped `LazyFiles` refuses `open("rb")` over its cap
    too, so a huge verifier stdout reads as unreadable instead of being pulled."""
    from ge_core.harbor.attempt_outcome import collect_verifier_stdout
    from ge_core.task_tree import FileTooLarge

    root, counting = await _lazy(tmp_path, max_read=1024, budget=1 << 20)

    with pytest.raises(FileTooLarge):
        (root / "verifier" / "test-stdout.txt").open("rb")
    assert collect_verifier_stdout(root) is None
    assert counting.opened == []


async def test_a_file_without_a_read_cap_can_be_read_whole(tmp_path: Path) -> None:
    """An unbounded reader still retrieves and verifies the stored file."""
    root, counting = await _lazy(tmp_path, max_read=None, budget=1024)

    trajectory = root / "agent" / "trajectory.json"
    assert len(trajectory.read_bytes()) > 1024
    assert len(counting.opened) == 1


async def test_a_file_is_transferred_once_while_it_fits_the_budget(
    tmp_path: Path,
) -> None:
    """Several readers of one small file cost one transfer."""
    root, counting = await _lazy(tmp_path, max_read=1 << 20, budget=1 << 20)
    trajectory = root / "agent" / "trajectory.json"

    assert trajectory.read_bytes() == trajectory.read_bytes()
    assert len(counting.opened) == 1


async def test_a_tail_read_seeks_to_the_end_then_back(tmp_path: Path) -> None:
    """`collect_verifier_stdout` seeks to the end for the size, then back to
    the tail; a forward-only stream must still answer it, keeping nothing."""
    from ge_core.harbor.attempt_outcome import collect_verifier_stdout

    root, _ = await _lazy(tmp_path, max_read=1 << 20, budget=0)

    assert collect_verifier_stdout(root).endswith("the tail\n")


class _CountingPrefix:
    """Count each CAS prefix read while delegating to the local store."""

    def __init__(self, inner) -> None:
        """Retain the wrapped store and start an empty read record."""
        self.inner = inner
        self.reads: list[str] = []

    async def get_prefix(self, digest: str, max_bytes: int) -> bytes:
        """Record every manifest or file-object transfer."""
        self.reads.append(digest)
        return await self.inner.get_prefix(digest, max_bytes)


class _MemoryPrefixStorage:
    """In-memory CAS prefix reader storing canonical layered blobs without disk I/O."""

    def __init__(self) -> None:
        """Start an empty in-memory CAS blob map and read log."""
        self._blobs: dict[str, bytes] = {}
        self.reads: list[str] = []

    def put_raw(self, data: bytes) -> str:
        """Store *data* under its real SHA-256 content digest and return that digest."""
        digest = digest_bytes(data)
        self._blobs[digest] = data
        return digest

    def put_files(self, files: dict[str, bytes]) -> tuple[str, tuple[LayerEntry, ...]]:
        """Encode *files* via `encode_layer_manifest`; return `(digest, entries)`."""
        dirs: set[str] = set()
        for rel in files:
            parts = rel.split("/")
            for i in range(1, len(parts)):
                dirs.add("/".join(parts[:i]))
        entries: list[LayerEntry] = [LayerEntry(path=d, directory=True) for d in dirs]
        for rel, body in files.items():
            entries.append(
                LayerEntry(
                    path=rel,
                    digest=self.put_raw(body),
                    size=len(body),
                    mode=REGULAR_MODE,
                )
            )
        entries.sort(key=lambda e: e.path)
        manifest = encode_layer_manifest(entries)
        root_digest = self.put_raw(manifest)
        return root_digest, decode_layer_manifest(manifest)

    async def get_prefix(self, digest: str, max_bytes: int) -> bytes:
        """Return up to *max_bytes* of the blob at *digest*, recording the read."""
        self.reads.append(digest)
        return self._blobs[digest][:max_bytes]


async def _expanded_bundle(
    tmp_path: Path,
    *,
    role: str,
    count: int,
    large: bool,
    total_view_bytes: int | None = None,
    in_memory: bool = False,
):
    """A layered task whose role's Compose names `count` distinct recipes."""
    from ge_core.storage_stream import SMALL_OBJECT_BYTES

    names = ["one", "two", "three", "four"][: min(count, 4)]
    roles = (
        [f"steps/{name}/tests" for name in names]
        if role.startswith("steps/")
        else [role]
    )
    steps = (
        "".join(f'[[steps]]\nname = "{name}"\n' for name in names)
        if role.startswith("steps/")
        else ""
    )
    files: dict[str, bytes] = {
        "task.toml": ('[task]\nname = "fixture/task"\n' + steps).encode()
    }
    compose = {current: "services:\n" for current in roles}
    paths = []
    for i in range(count):
        current = roles[i % len(roles)]
        compose[current] += (
            f"  side{i}:\n"
            f"    build: {{context: ., dockerfile: recipe-{i}.Dockerfile}}\n"
        )
        path = f"{current}/recipe-{i}.Dockerfile"
        paths.append(path)
    for current, content in compose.items():
        files[f"{current}/docker-compose.yaml"] = content.encode()
    metadata_size = len(files["task.toml"]) + sum(
        len(content.encode()) for content in compose.values()
    )
    for i, path in enumerate(paths):
        text = f"FROM scratch\n# recipe {i}\n".encode()
        if large:
            size = SMALL_OBJECT_BYTES
            if total_view_bytes is not None and i == count - 1:
                size = total_view_bytes - metadata_size - (count - 1) * size
            text += b"#" * (size - len(text))
        files[path] = text
    if in_memory:
        mem = _MemoryPrefixStorage()
        digest, entries = mem.put_files(files)
        counting: _CountingPrefix | _MemoryPrefixStorage = mem
    else:
        root = tmp_path / "task"
        root.mkdir()
        for rel, body in files.items():
            target = root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(body)
        storage = LocalFileStorage(tmp_path / "cas")
        stored = await storage.put_dir_layered(root)
        digest = stored.digest
        entries = decode_layer_manifest(await storage.get_bytes(digest))
        counting = _CountingPrefix(storage)
    recipe_digests = {entry.digest for entry in entries if "/recipe-" in entry.path}
    compose_digests = {
        entry.digest
        for entry in entries
        if entry.path in {f"{r}/docker-compose.yaml" for r in roles}
    }
    return (
        counting,
        digest,
        recipe_digests,
        compose_digests,
        paths,
    )


@pytest.mark.parametrize("role", ["environment", "steps/one/tests"])
async def test_expanded_view_refuses_an_over_budget_batch_before_recipe_reads(
    tmp_path: Path, role: str
) -> None:
    """An expansion past the 64 MiB view total transfers no recipe, either round."""
    from ge_core.storage_stream import TooLarge

    storage, digest, recipes, compose, _paths = await _expanded_bundle(
        tmp_path, role=role, count=32, large=True
    )
    with pytest.raises(TooLarge):
        async with admission_view(storage, digest):  # type: ignore[arg-type]
            pass
    assert compose.issubset(storage.reads)
    assert recipes.isdisjoint(storage.reads)


@pytest.mark.parametrize("role", ["environment", "steps/one/tests"])
async def test_expanded_view_loads_a_normal_named_recipe(
    tmp_path: Path, role: str
) -> None:
    """A normal task resolves every named recipe through the same view."""
    storage, digest, recipes, compose, paths = await _expanded_bundle(
        tmp_path, role=role, count=2, large=False
    )
    async with admission_view(storage, digest) as view:  # type: ignore[arg-type]
        for i, path in enumerate(paths):
            assert (view / path).read_text() == (f"FROM scratch\n# recipe {i}\n")
    assert compose.issubset(storage.reads)
    assert recipes.issubset(storage.reads)


async def test_expanded_view_accepts_exact_file_budget(tmp_path: Path) -> None:
    """Four step Compose files and their recipes may fill the entire path budget."""
    # Small counts stay on disk; only the 1,019-recipe path avoids disk write overhead.
    storage, digest, recipes, compose, _paths = await _expanded_bundle(
        tmp_path, role="steps/one/tests", count=1019, large=False, in_memory=True
    )
    async with admission_view(storage, digest) as view:  # type: ignore[arg-type]
        assert len(view.tree.files) == 1024
    assert recipes.issubset(storage.reads)
    assert compose.issubset(storage.reads)


async def test_expanded_view_accepts_exact_byte_budget(tmp_path: Path) -> None:
    """Metadata and individually capped recipes may total exactly 64 MiB."""
    storage, digest, recipes, compose, _paths = await _expanded_bundle(
        tmp_path,
        role="environment",
        count=32,
        large=True,
        total_view_bytes=64 * 1024 * 1024,
    )
    async with admission_view(storage, digest) as view:  # type: ignore[arg-type]
        assert sum(map(len, view.tree.files.values())) == 64 * 1024 * 1024
    assert recipes.issubset(storage.reads)
    assert compose.issubset(storage.reads)


async def test_parse_view_refuses_an_over_budget_initial_batch_before_file_reads(
    tmp_path: Path,
) -> None:
    """Initial README and step-instruction selections are budgeted before transfer."""
    from ge_core.bundle import parse_view
    from ge_core.storage_stream import SMALL_OBJECT_BYTES, TooLarge

    root = tmp_path / "task"
    (root / "steps" / "one").mkdir(parents=True)
    (root / "task.toml").write_text(
        '[task]\nname = "fixture/task"\n[[steps]]\nname = "one"\n'
    )
    (root / "steps" / "one" / "instruction.md").write_text("Step instruction\n")
    for index in range(32):
        data = f"README {index}\n".encode()
        data += b"x" * (SMALL_OBJECT_BYTES - len(data))
        (root / f"README-{index:04d}").write_bytes(data)
    inner = LocalFileStorage(tmp_path / "cas")
    digest = (await inner.put_dir_layered(root)).digest
    storage = _CountingPrefix(inner)
    with pytest.raises(TooLarge, match="bytes"):
        async with parse_view(storage, digest):  # type: ignore[arg-type]
            pass
    assert storage.reads
    assert set(storage.reads) == {digest}


@pytest.mark.parametrize("role", ["environment", "tests", "steps/one/tests"])
@pytest.mark.parametrize("view_name", ["admission", "parse"])
async def test_prebuilt_default_dockerfile_is_not_fetched(tmp_path, role, view_name):
    """Unused default recipes cannot refuse an otherwise runnable prebuilt role."""
    from ge_core.bundle import parse_view
    from ge_core.storage_stream import SMALL_OBJECT_BYTES

    root = tmp_path / "task"
    (root / role).mkdir(parents=True)
    (root / "task.toml").write_text(
        '[environment]\ndocker_image="agent:1"\n'
        '[verifier]\nenvironment_mode="separate"\n'
        '[verifier.environment]\ndocker_image="verifier:1"\n'
        '[[steps]]\nname="one"\n'
    )
    (root / role / "Dockerfile").write_bytes(b"#" * (SMALL_OBJECT_BYTES + 1))
    inner = LocalFileStorage(tmp_path / "cas")
    digest = (await inner.put_dir_layered(root)).digest
    entries = decode_layer_manifest(await inner.get_bytes(digest))
    recipe_digest = next(e.digest for e in entries if e.path == f"{role}/Dockerfile")
    storage = _CountingPrefix(inner)
    view = admission_view if view_name == "admission" else parse_view
    async with view(storage, digest) as opened:  # type: ignore[arg-type]
        task_root = opened if view_name == "admission" else opened.root
        assert (task_root / role / "Dockerfile").is_file()
    assert recipe_digest not in storage.reads


async def test_on_demand_default_recipe_remains_subject_to_file_cap(tmp_path):
    """Source-built main recipes still obey the existing per-file cap."""
    from ge_core.storage_stream import SMALL_OBJECT_BYTES, TooLarge

    root = tmp_path / "task"
    (root / "environment").mkdir(parents=True)
    (root / "task.toml").write_text(
        '[metadata.ge]\nimage_policy="on_demand"\n'
        '[environment]\ndocker_image="agent:1"\n'
    )
    (root / "environment/Dockerfile").write_bytes(b"#" * (SMALL_OBJECT_BYTES + 1))
    storage = LocalFileStorage(tmp_path / "cas")
    digest = (await storage.put_dir_layered(root)).digest
    with pytest.raises(TooLarge):
        async with admission_view(storage, digest):
            pass


async def test_prebuilt_main_default_is_fetched_when_sidecar_builds_it(tmp_path):
    """A sidecar using the same Dockerfile still requires that recipe."""
    from ge_core.storage_stream import SMALL_OBJECT_BYTES, TooLarge

    root = tmp_path / "task"
    (root / "environment").mkdir(parents=True)
    (root / "task.toml").write_text('[environment]\ndocker_image="agent:1"\n')
    (root / "environment/docker-compose.yaml").write_text(
        "services:\n  side:\n    build: .\n"
    )
    (root / "environment/Dockerfile").write_bytes(b"#" * (SMALL_OBJECT_BYTES + 1))
    storage = LocalFileStorage(tmp_path / "cas")
    digest = (await storage.put_dir_layered(root)).digest
    with pytest.raises(TooLarge):
        async with admission_view(storage, digest):
            pass


async def test_an_admission_view_reads_every_step_recipe_past_1024_files():
    """A 1,025-step task's admission view reads every step's own recipe."""
    names = [f"s{i}" for i in range(1025)]
    declared = "".join(f'[[steps]]\nname = "{name}"\n' for name in names)
    files: dict[str, bytes] = {
        "task.toml": ('[task]\nname = "o/t"\n' + declared).encode()
    }
    for name in names:
        files[f"steps/{name}/instruction.md"] = name.encode()
        files[f"steps/{name}/tests/Dockerfile"] = b"FROM alpine:3.22\n"
    storage = _MemoryPrefixStorage()
    digest, _entries = storage.put_files(files)
    async with admission_view(storage, digest) as view:  # type: ignore[arg-type]
        last = view / "steps" / "s1024" / "tests" / "Dockerfile"
        assert last.read_text() == "FROM alpine:3.22\n"


async def test_manifests_are_read_off_the_event_loop_and_decoded_one_at_a_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A large manifest holds the loop for a second, and decoding several at once would
    hold all their parser memory together."""
    root, _ = _both(tmp_path)
    store = LocalFileStorage(tmp_path / "bucket")
    stored = await store.put_dir_layered(root)
    threads: list[int] = []
    running: list[int] = []

    def decode(raw: bytes) -> tuple[LayerEntry, ...]:
        """Decode slowly enough that a second decode would overlap this one."""
        threads.append(threading.get_ident())
        running.append(1)
        assert len(running) == 1
        time.sleep(0.01)
        running.pop()
        return decode_layer_manifest(raw)

    matching: list[int] = []

    def matcher(patterns: Iterable[str]) -> Callable[[str], bool]:
        """The loader's own matcher, noting the thread that asks it."""
        matches = own_matcher(patterns)

        def match(path: str) -> bool:
            """Whether the loader fetches *path*."""
            matching.append(threading.get_ident())
            return matches(path)

        return match

    own_matcher = task_tree._matcher
    monkeypatch.setattr(task_tree, "_matcher", matcher)
    monkeypatch.setattr(task_tree, "decode_layer_manifest", decode)
    wanted = ("verifier/*.json",)
    trees = await asyncio.gather(
        *(task_tree.load_manifest_tree(store, stored.digest, wanted) for _ in range(4))
    )
    assert {tree.entries for tree in trees} == {tuple(tree_entries(root))}
    assert all(tree.files == {"verifier/reward.json": b"{}"} for tree in trees)
    assert len(threads) == len(matching) == 4
    assert threading.get_ident() not in {*threads, *matching}


async def test_files_of_one_content_are_transferred_once(tmp_path: Path) -> None:
    """Paths whose bytes share a digest read one object, each path still present."""
    from ge_core.task_tree import load_manifest_tree

    root = tmp_path / "task"
    (root / "tests").mkdir(parents=True)
    for name in ("a.py", "b.py", "c.py"):
        (root / "tests" / name).write_text("print('same')\n")
    (root / "tests" / "d.py").write_text("print('other')\n")
    inner = LocalFileStorage(tmp_path / "cas")
    digest = (await inner.put_dir_layered(root)).digest
    storage = _CountingPrefix(inner)

    tree = await load_manifest_tree(storage, digest, ["tests/*.py"])  # type: ignore[arg-type]

    assert sorted(tree.files) == [f"tests/{n}.py" for n in "abcd"]
    assert tree.files["tests/c.py"] == b"print('same')\n"
    assert len(storage.reads) == len(set(storage.reads)) == 3  # manifest, same, other


async def test_a_file_an_expansion_names_shares_the_first_pass_transfer(
    tmp_path: Path,
) -> None:
    """A file the expansion names that repeats one the first pass read costs no
    second transfer, so a step Compose equal to the root's is read once."""
    from ge_core.task_tree import load_manifest_tree

    root = tmp_path / "task"
    (root / "steps").mkdir(parents=True)
    (root / "compose.yaml").write_text("services: {}\n")
    (root / "steps" / "compose.yaml").write_text("services: {}\n")
    inner = LocalFileStorage(tmp_path / "cas")
    digest = (await inner.put_dir_layered(root)).digest
    storage = _CountingPrefix(inner)

    tree = await load_manifest_tree(
        storage,  # type: ignore[arg-type]
        digest,
        ["compose.yaml"],
        expand=lambda _files: {"steps/compose.yaml"},
    )

    assert sorted(tree.files) == ["compose.yaml", "steps/compose.yaml"]
    assert tree.files["steps/compose.yaml"] == b"services: {}\n"
    assert len(storage.reads) == len(set(storage.reads)) == 2  # manifest, one file


async def test_bytes_already_held_count_against_the_view_before_any_transfer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A read over the expanded view only with the bytes the caller already holds
    is refused from the manifest's sizes, before any file object is transferred."""
    from ge_core.storage_stream import TooLarge
    from ge_core.task_tree import load_manifest_tree

    root = tmp_path / "task"
    (root / "tests").mkdir(parents=True)
    (root / "tests" / "a.py").write_text("#" * 100)
    inner = LocalFileStorage(tmp_path / "cas")
    digest = (await inner.put_dir_layered(root)).digest
    monkeypatch.setattr("ge_core.task_tree.MAX_EXPANDED_VIEW_BYTES", 150)
    storage = _CountingPrefix(inner)

    with pytest.raises(TooLarge):
        await load_manifest_tree(
            storage,  # type: ignore[arg-type]
            digest,
            ["tests/*.py"],
            held_bytes=100,
        )

    assert storage.reads == [digest]  # the manifest alone
    tree = await load_manifest_tree(
        inner,  # type: ignore[arg-type]
        digest,
        ["tests/*.py"],
        expand=lambda _files: set(),
    )
    assert sorted(tree.files) == ["tests/a.py"]


async def test_a_shared_digest_declaring_another_size_is_corrupt_not_reused(
    tmp_path: Path,
) -> None:
    """Two entries of one digest that declare different sizes are not one file: the
    second is read on its own and refused, never served the first's bytes."""
    from dataclasses import replace

    from ge_core.layer_manifest import read_layer_manifest
    from ge_core.storage_stream import CorruptObject
    from ge_core.task_tree import _fetch

    root = tmp_path / "task"
    (root / "tests").mkdir(parents=True)
    for name in ("a.py", "b.py"):
        (root / "tests" / name).write_text("print('same')\n")
    storage = LocalFileStorage(tmp_path / "cas")
    digest = (await storage.put_dir_layered(root)).digest
    entries = [
        replace(entry, size=(entry.size or 0) + 1)
        if entry.path == "tests/b.py"
        else entry
        for entry in decode_layer_manifest(await read_layer_manifest(storage, digest))
    ]

    with pytest.raises(CorruptObject):
        await _fetch(storage, entries, lambda path: path.startswith("tests/"), None)  # type: ignore[arg-type]


async def test_a_file_over_its_cap_is_left_out_when_asked_and_refused_otherwise(
    tmp_path: Path,
) -> None:
    """A read that skips over-cap files keeps the readable ones; without the flag the
    over-cap file refuses the read, as before."""
    from ge_core.storage_stream import TooLarge
    from ge_core.task_tree import load_manifest_tree

    root = tmp_path / "task"
    (root / "tests").mkdir(parents=True)
    (root / "tests" / "big.py").write_text("#" * 100)
    (root / "tests" / "small.py").write_text("#" * 5)
    storage = LocalFileStorage(tmp_path / "cas")
    digest = (await storage.put_dir_layered(root)).digest
    caps = {"tests/*": 50}

    with pytest.raises(TooLarge):
        await load_manifest_tree(
            storage,  # type: ignore[arg-type]
            digest,
            ["tests/*.py"],
            caps=caps,
            expand=lambda _files: set(),
        )
    tree = await load_manifest_tree(
        storage,  # type: ignore[arg-type]
        digest,
        ["tests/*.py"],
        caps=caps,
        expand=lambda _files: set(),
        skip_over_cap=True,
    )
    assert sorted(tree.files) == ["tests/small.py"]


async def test_verified_prefix_rejects_same_size_corruption_in_unread_suffix(
    tmp_path: Path,
) -> None:
    """A taxonomy-sized read rejects changed bytes beyond its prefix."""
    from ge_core.ports.storage import STREAM_CHUNK_BYTES
    from ge_core.task_tree import LazyFiles, StoredTreeCorrupt
    from ge_core.taxonomy_evidence import MAX_TAXONOMY_EVIDENCE_FILE_BYTES

    prefix_size = MAX_TAXONOMY_EVIDENCE_FILE_BYTES + 1
    payload = b"a" * (STREAM_CHUNK_BYTES + prefix_size)
    storage = LocalFileStorage(tmp_path / "cas")
    stored = await storage.put_bytes(payload)
    entry = LayerEntry(path="README.md", digest=stored.digest, size=len(payload))
    files = LazyFiles(
        {entry.path: (storage, entry)},
        max_read=len(payload),
        budget=0,
        verify_on_close=True,
    )
    readme = ManifestTree((entry,), files).root / entry.path
    assert readme.read_verified_prefix(prefix_size) == payload[:prefix_size]

    storage._path_for(stored.digest).write_bytes(payload[:-1] + b"x")
    with pytest.raises(StoredTreeCorrupt):
        readme.read_verified_prefix(prefix_size)

"""`names(prefix)` on the named object store, for pulling a live prefix (414)."""

from __future__ import annotations

import asyncio
import errno
import fcntl
import gc
import io
import os
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from google.api_core.exceptions import PreconditionFailed

from ge_core.gcp_batch.objects import (
    GcsNamedObjectStore,
    LocalNamedObjectStore,
    NamedObjectMissing,
    NamedObjectStore,
)

#: How long a test waits for another thread; only a failing or a starved one takes it.
WAIT_SECONDS = 5
#: The smallest upload chunk the cloud library takes.
CHUNK = 256 * 1024


async def test_local_store_lists_names_under_a_prefix_sorted(tmp_path: Path) -> None:
    store = LocalNamedObjectStore(tmp_path)
    await store.write("jobs/j1/agent/live/t1/batches/00000002.jsonl", b"b")
    await store.write("jobs/j1/agent/live/t1/batches/00000001.jsonl", b"a")
    await store.write("jobs/j1/agent/live/t1/meta.json", b"{}")
    await store.write("jobs/j1/agent/live/t2/meta.json", b"{}")
    await store.write("jobs/j2/agent/live/t1/meta.json", b"{}")

    listed = [name async for name in store.names("jobs/j1/agent/live/t1/")]

    assert listed == [
        "jobs/j1/agent/live/t1/batches/00000001.jsonl",
        "jobs/j1/agent/live/t1/batches/00000002.jsonl",
        "jobs/j1/agent/live/t1/meta.json",
    ]
    assert [name async for name in store.names("jobs/none/")] == []
    assert isinstance(store, NamedObjectStore)


# `_path` no longer looks for a leading slash, so only its containment check refuses the
# last two names: without that check both are accepted and this test fails.
@pytest.mark.parametrize(
    "name", ["../", "../bucket-2/a", "a/../b", "/etc/hosts", "{root}-2/a"]
)
async def test_local_store_refuses_an_escaping_name(tmp_path: Path, name: str) -> None:
    """A name that climbs or lands outside the root is refused and no file is written.
    The last case is a sibling folder whose path begins with the root's own path."""
    store = LocalNamedObjectStore(tmp_path / "bucket")
    name = name.format(root=tmp_path / "bucket")

    with pytest.raises(ValueError, match="unsafe object name"):
        [found async for found in store.names(name)]
    with pytest.raises(ValueError, match="unsafe object name"):
        await store.write(name, b"x")
    assert [file for file in tmp_path.rglob("*") if file.is_file()] == []


async def test_a_local_store_on_a_relative_root_lists_what_it_wrote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A root relative to the working folder, `..` included, still holds its names."""
    (tmp_path / "app").mkdir()
    monkeypatch.chdir(tmp_path / "app")
    store = LocalNamedObjectStore(Path("../data"))
    await store.write("a/1", b"x")

    assert [name async for name in store.names("")] == ["a/1"]
    assert (tmp_path / "data" / "a" / "1").read_bytes() == b"x"


async def test_a_local_store_root_follows_a_symlink_before_a_parent_step(
    tmp_path: Path,
) -> None:
    """`alias/../data` is beside the folder `alias` points to, not beside `alias`."""
    (tmp_path / "actual" / "child").mkdir(parents=True)
    (tmp_path / "alias").symlink_to(tmp_path / "actual" / "child")
    store = LocalNamedObjectStore(tmp_path / "alias" / ".." / "data")
    await store.write("a/1", b"x")

    assert (tmp_path / "actual" / "data" / "a" / "1").read_bytes() == b"x"
    assert not (tmp_path / "data").exists()


async def test_a_local_store_on_the_filesystem_root_takes_a_plain_name() -> None:
    """The root `/` already ends in a slash, so its names are looked up, not refused."""
    with pytest.raises(NamedObjectMissing):
        await LocalNamedObjectStore(Path("/")).read("no-such-folder/a")


class _FakeBlob:
    def __init__(self, name: str) -> None:
        self.name = name


class _FakeGcsClient:
    def __init__(self, names: list[str]) -> None:
        self._names = names

    def bucket(self, name: str) -> str:
        return name

    def list_blobs(
        self,
        bucket: str,
        *,
        prefix: str,
        start_offset: str | None = None,
        max_results: int | None = None,
    ) -> list[_FakeBlob]:
        assert bucket == "live-bucket"
        matching = sorted(
            n
            for n in self._names
            if n.startswith(prefix) and (start_offset is None or n >= start_offset)
        )
        return [_FakeBlob(n) for n in matching[:max_results]]


async def test_gcs_names_after_skips_the_objects_already_seen() -> None:
    """The pull lists only past its cursor: a poll costs what is new (Codex, 418 r2)."""
    from ge_core.gcp_batch.objects import GcsNamedObjectStore

    client = _FakeGcsClient(
        [
            "jobs/j/agent/live/t/batches/00000001.jsonl",
            "jobs/j/agent/live/t/batches/00000002.jsonl",
            "jobs/j/agent/live/t/batches/00000003.jsonl",
        ]
    )
    store = GcsNamedObjectStore("live-bucket", project="p", client=client)
    seen = "jobs/j/agent/live/t/batches/00000002.jsonl"
    assert [
        n async for n in store.names("jobs/j/agent/live/t/batches/", after=seen)
    ] == [
        "jobs/j/agent/live/t/batches/00000003.jsonl",
    ]


async def test_gcs_names_lists_the_prefix_sorted() -> None:
    from ge_core.gcp_batch.objects import GcsNamedObjectStore

    client = _FakeGcsClient(
        [
            "jobs/j/agent/live/t/meta.json",
            "jobs/j/agent/live/t/batches/00000001.jsonl",
            "jobs/j/agent/done.json",
        ]
    )
    store = GcsNamedObjectStore("live-bucket", project="p", client=client)
    assert [n async for n in store.names("jobs/j/agent/live/")] == [
        "jobs/j/agent/live/t/batches/00000001.jsonl",
        "jobs/j/agent/live/t/meta.json",
    ]


async def test_gcs_names_limit_asks_the_bucket_for_one_page_only() -> None:
    """The pull caps a page of unseen objects; the listing itself is capped so
    a bucket full of minted keys is never materialised (Codex P1, 418 r3)."""
    from ge_core.gcp_batch.objects import GcsNamedObjectStore

    client = _FakeGcsClient([f"p/{i:08d}.jsonl" for i in range(1, 11)])
    store = GcsNamedObjectStore("live-bucket", project="p", client=client)
    assert [n async for n in store.names("p/", after="p/00000002.jsonl", limit=3)] == [
        "p/00000003.jsonl",
        "p/00000004.jsonl",
        "p/00000005.jsonl",
    ]


class _UploadBlob:
    """A blob that records how it was opened and what was written."""

    def __init__(self, name: str, uploads: list[tuple[str, str, dict]]) -> None:
        """A blob called *name* recording into *uploads*."""
        self.name, self._uploads = name, uploads

    def open(self, mode: str, **kwargs: object) -> io.StringIO:
        """A writer whose text is recorded when it closes."""
        uploads, name = self._uploads, self.name

        class _Writer(io.StringIO):
            """A text buffer that records its object when closed."""

            def close(self) -> None:
                """Record the finished object."""
                uploads.append((name, self.getvalue(), {"mode": mode, **kwargs}))
                super().close()

        return _Writer()


class _UploadBucket:
    """A bucket whose blobs record their uploads."""

    def __init__(self) -> None:
        """An empty upload record."""
        self.uploads: list[tuple[str, str, dict]] = []

    def blob(self, name: str) -> _UploadBlob:
        """The blob called *name*."""
        return _UploadBlob(name, self.uploads)


class _UploadClient:
    """A GCS client holding one recording bucket."""

    def __init__(self) -> None:
        """A client over one fresh recording bucket."""
        self.held = _UploadBucket()

    def bucket(self, name: str) -> _UploadBucket:
        """The recording bucket, for the CAS bucket's name only."""
        assert name == "cas-bucket"
        return self.held


async def test_gcs_store_streams_a_trace_into_its_object_as_text() -> None:
    """Codex (PR 883): the production store opens a text writer on the trace's own
    object name, so a masked trace streams into it."""
    from ge_core.gcp_batch.objects import GcsNamedObjectStore

    client = _UploadClient()
    store = GcsNamedObjectStore("cas-bucket", project="p", client=client)

    with store.open_write("plugin-runs/a/traces/cli/stdout.jsonl") as target:
        target.write("line\n")

    assert client.held.uploads == [
        (
            "plugin-runs/a/traces/cli/stdout.jsonl",
            "line\n",
            {"mode": "w", "content_type": "text/plain", "encoding": "utf-8"},
        )
    ]


class _StoredBlob:
    """A blob over one stored object, recording how it was opened."""

    def __init__(self, data: bytes | None, opened: list[str]) -> None:
        """A blob holding *data*, or none when it is None."""
        self._data, self._opened = data, opened

    def exists(self) -> bool:
        """Whether the object is stored."""
        return self._data is not None

    def open(self, mode: str) -> io.BytesIO:
        """A chunked reader over the stored bytes."""
        assert self._data is not None
        self._opened.append(mode)
        return io.BytesIO(self._data)


class _StoredClient:
    """A GCS client whose one bucket holds a single object."""

    def __init__(self, name: str, data: bytes) -> None:
        """Hold *data* under *name* in the CAS bucket."""
        self.stored: dict[str, bytes] = {name: data}
        self.opened: list[str] = []

    def bucket(self, name: str) -> object:
        """The bucket; its blobs read what `stored` holds."""
        assert name == "cas-bucket"
        stored, opened = self.stored, self.opened

        class _Bucket:
            """The CAS bucket over `stored`."""

            def blob(self, key: str) -> _StoredBlob:
                """The blob called *key*."""
                return _StoredBlob(stored.get(key), opened)

        return _Bucket()


async def test_gcs_store_streams_a_kept_file_and_names_a_missing_one() -> None:
    """Codex (PR 883): the production store hands back a binary reader for an admin's
    download, and a missing object raises NamedObjectMissing for the route's 404."""
    from ge_core.gcp_batch.objects import GcsNamedObjectStore, NamedObjectMissing

    name = "plugin-runs/a/traces/cli/stdout.jsonl"
    client = _StoredClient(name, b'{"type": "turn.completed"}\n')
    store = GcsNamedObjectStore("cas-bucket", project="p", client=client)

    with store.open_read(name) as reader:
        assert reader.read(4) + reader.read() == b'{"type": "turn.completed"}\n'
    with pytest.raises(NamedObjectMissing):
        store.open_read("plugin-runs/a/traces/none.jsonl")
    assert client.opened == ["rb"]


async def test_local_write_new_lets_one_of_two_racing_writers_win(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both have written their bytes before either publishes them, so a check for the
    name made before the write would let both through."""
    both = threading.Barrier(2, timeout=WAIT_SECONDS)
    write_bytes = Path.write_bytes

    def together(path: Path, data: bytes) -> int:
        """Write, then wait for the other writer to have written too."""
        size = write_bytes(path, data)
        both.wait()
        return size

    monkeypatch.setattr(Path, "write_bytes", together)
    store = LocalNamedObjectStore(tmp_path)
    bodies = (b"one", b"another")
    wrote = await asyncio.gather(*(store.write_new("users/u/a", b) for b in bodies))

    assert sorted(wrote) == [False, True]
    assert (tmp_path / "users/u/a").read_bytes() == bodies[wrote.index(True)]
    assert [file.name for file in (tmp_path / "users/u").iterdir()] == ["a"]


async def test_local_write_new_keeps_the_first_bytes(tmp_path: Path) -> None:
    """The second writer is told so, and leaves neither its bytes nor a temp file."""
    store = LocalNamedObjectStore(tmp_path)

    first = await store.write_new("users/u/a.jsonl", b"first")
    second = await store.write_new("users/u/a.jsonl", b"second")

    assert (first, second) == (True, False)
    assert await store.read("users/u/a.jsonl") == b"first"
    assert [name async for name in store.names("users/")] == ["users/u/a.jsonl"]


@pytest.mark.parametrize("written", [b"par", None])
async def test_local_write_new_cleans_up_after_a_failed_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, written: bytes | None
) -> None:
    """A full disk leaves no temp file, and its own error reaches the caller whether
    or not the file was made; the name stays free for the retry."""
    store = LocalNamedObjectStore(tmp_path)
    write_bytes = Path.write_bytes

    def full(path: Path, data: bytes) -> int:
        """Write at most a part of the data, then run out of space."""
        if written is not None:
            write_bytes(path, written)
        raise OSError(errno.ENOSPC, "no space left on device")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "write_bytes", full)
        with pytest.raises(OSError) as raised:
            await store.write_new("users/u/a.jsonl", b"partial")

    assert raised.value.errno == errno.ENOSPC
    assert [file for file in tmp_path.rglob("*") if file.is_file()] == []
    assert await store.write_new("users/u/a.jsonl", b"again") is True


@pytest.mark.parametrize(
    ("owner", "call"), [(Path, "mkdir"), (Path, "write_bytes"), (os, "link")]
)
async def test_local_write_new_leaves_the_event_loop_free(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, owner: object, call: str
) -> None:
    """While any one disk call hangs, the loop still runs the code that frees it."""
    store = LocalNamedObjectStore(tmp_path)
    hanging, freed = threading.Event(), threading.Event()
    real = getattr(owner, call)

    def slow(*args: Any, **kwargs: Any) -> Any:
        """Hang until the event loop frees the call."""
        hanging.set()
        assert freed.wait(WAIT_SECONDS), f"{call} held up the event loop"
        return real(*args, **kwargs)

    monkeypatch.setattr(owner, call, slow)
    writing = asyncio.create_task(store.write_new("users/u/a", b"1"))
    assert await asyncio.to_thread(hanging.wait, WAIT_SECONDS)
    freed.set()

    assert await writing is True


async def test_gcs_write_new_asks_the_bucket_to_refuse_a_taken_name() -> None:
    """Only a zero generation match makes the bucket itself settle two writers."""
    held: dict[str, bytes] = {}

    class Blob:
        """One object of a bucket that honours `if_generation_match`."""

        def __init__(self, name: str) -> None:
            """Keep the object's name."""
            self.name = name

        def upload_from_string(
            self, data: bytes, *, content_type: str, if_generation_match: int | None
        ) -> None:
            """Refuse a taken name when asked for generation zero."""
            if if_generation_match == 0 and self.name in held:
                raise PreconditionFailed("taken")
            held[self.name] = data

    client = SimpleNamespace(bucket=lambda _name: SimpleNamespace(blob=Blob))
    store = GcsNamedObjectStore("bucket", project="p", client=client)

    assert await store.write_new("a", b"first") is True
    assert await store.write_new("a", b"second") is False
    assert held == {"a": b"first"}


async def test_gcs_write_new_leaves_the_event_loop_free() -> None:
    """While an upload hangs, the loop still runs the code that frees it."""
    hanging, freed = threading.Event(), threading.Event()

    def upload(_data: bytes, **_options: Any) -> None:
        """Hang until the event loop frees the upload."""
        hanging.set()
        assert freed.wait(WAIT_SECONDS), "the upload held up the event loop"

    blob = SimpleNamespace(upload_from_string=upload)
    client = SimpleNamespace(bucket=lambda _: SimpleNamespace(blob=lambda _: blob))
    store = GcsNamedObjectStore("bucket", project="p", client=client)
    writing = asyncio.create_task(store.write_new("a", b"1"))
    assert await asyncio.to_thread(hanging.wait, WAIT_SECONDS)
    freed.set()

    assert await writing is True


async def test_local_open_write_is_atomic_and_versioned_writes_guard_races(
    tmp_path: Path,
) -> None:
    """An aborted stream leaves no target or temp file; versioned replaces reject stale
    hashes."""
    store = LocalNamedObjectStore(tmp_path)

    with (
        pytest.raises(RuntimeError, match="boom"),
        store.open_write(
            "runs/a.json", content_type="application/json", atomic=True
        ) as out,
    ):
        out.write('{"partial":')
        raise RuntimeError("boom")
    assert [name async for name in store.names("runs/")] == []
    assert list((tmp_path / "runs").iterdir()) == []

    # Default `atomic=False` keeps partial output for `plugin_exec` trace retention.
    with (
        pytest.raises(RuntimeError, match="cut"),
        store.open_write("runs/partial.txt") as out,
    ):
        out.write("kept")
        raise RuntimeError("cut")
    assert await store.read("runs/partial.txt") == b"kept"

    with store.open_write(
        "runs/a.json", content_type="application/json", atomic=True
    ) as out:
        out.write('{"ok":true}')
    assert await store.read("runs/a.json") == b'{"ok":true}'

    assert await store.read_versioned("runs/missing.json") is None
    assert await store.write_versioned("runs/r.json", b"v1", None) is True
    assert await store.write_versioned("runs/r.json", b"v2", None) is False
    found = await store.read_versioned("runs/r.json")
    assert found is not None
    data, ver = found
    assert data == b"v1"
    assert await store.write_versioned("runs/r.json", b"v2", ver) is True
    assert await store.write_versioned("runs/r.json", b"v3", ver) is False
    assert await store.read("runs/r.json") == b"v2"


@pytest.mark.parametrize("stores", [1, 2])
async def test_local_versioned_write_lets_one_of_two_racing_writers_win(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stores: int
) -> None:
    """Two processes each hold their own store on one folder, so the lock is on the
    folder and leaves no file. The first writer waits until the second has come."""
    made = [LocalNamedObjectStore(tmp_path) for _ in range(stores)]
    assert await made[0].write_versioned("runs/run.json", b"v1", None) is True
    found = await made[0].read_versioned("runs/run.json")
    assert found is not None
    came, writers = threading.Condition(), set()
    flock, write_bytes = fcntl.flock, Path.write_bytes

    def arrive() -> None:
        """Count this writer once."""
        with came:
            writers.add(threading.get_ident())
            came.notify_all()

    def lock(descriptor: int, operation: int) -> None:
        """Count the writer, then wait for the folder as usual."""
        arrive()
        flock(descriptor, operation)

    def write(path: Path, data: bytes) -> int:
        """Hold a writer that passed its check until the other has come."""
        arrive()
        with came:
            came.wait_for(lambda: len(writers) == 2, WAIT_SECONDS)
        return write_bytes(path, data)

    monkeypatch.setattr(fcntl, "flock", lock)
    monkeypatch.setattr(Path, "write_bytes", write)
    bodies = (b"one", b"another")
    wrote = await asyncio.gather(
        *(
            store.write_versioned("runs/run.json", body, found[1])
            for store, body in zip((made * 2)[:2], bodies, strict=True)
        )
    )

    assert sorted(wrote) == [False, True]
    assert (tmp_path / "runs/run.json").read_bytes() == bodies[wrote.index(True)]
    assert [file.name for file in (tmp_path / "runs").iterdir()] == ["run.json"]


async def test_local_open_write_atomic_handles_225_byte_basename(
    tmp_path: Path,
) -> None:
    """An atomic sibling temp name must not embed the target basename or exceed 255B."""
    store = LocalNamedObjectStore(tmp_path)
    basename = f"{'s' * 220}.json"

    with store.open_write(
        f"runs/{basename}", content_type="application/json", atomic=True
    ) as out:
        out.write('{"ok":true}')

    assert await store.read(f"runs/{basename}") == b'{"ok":true}'
    assert [p.name for p in (tmp_path / "runs").iterdir()] == [basename]


async def test_gcs_open_write_abort_terminates_and_versioned_checks_generation() -> (
    None
):
    """Erroring inside `open_write` terminates `BlobWriter` without closing it, and
    `read_versioned`/`write_versioned` honour GCS generations."""
    from google.api_core.exceptions import NotFound

    from ge_core.gcp_batch.objects import GcsNamedObjectStore

    events: list[str] = []

    class FakeRaw:
        """Minimal stand-in for `BlobWriter` recording terminate vs close."""

        def terminate(self) -> None:
            """Abort resumable upload."""
            events.append("terminate")

        def close(self) -> None:
            """Commit resumable upload."""
            events.append("close")

    class FakeText:
        """Minimal `TextIOWrapper` stand-in exposing `buffer` and `detach`."""

        def __init__(self) -> None:
            """Attach a fake raw writer."""
            self.buffer = FakeRaw()

        def write(self, _text: str) -> int:
            """Accept text chunk."""
            events.append("write")
            return 1

        def detach(self) -> FakeRaw:
            """Detach the underlying writer."""
            events.append("detach")
            return self.buffer

        def close(self) -> None:
            """Close both wrapper and raw writer."""
            events.append("text_close")
            self.buffer.close()

        def __enter__(self) -> FakeText:
            """Enter context manager as `TextIOWrapper` does."""
            return self

        def __exit__(self, *_a: Any) -> None:
            """Match `io.IOBase.__exit__`, which always calls `close()`."""
            self.close()

    held: dict[str, tuple[bytes, int]] = {}
    opened_content_types: list[str] = []

    class Blob:
        """Bucket blob tracking generation and open/upload options."""

        def __init__(self, name: str) -> None:
            """Record object name."""
            self.name = name
            self.generation: int | None = None

        def reload(self) -> None:
            """Populate generation or raise NotFound."""
            if self.name not in held:
                raise NotFound("missing")
            self.generation = held[self.name][1]

        def open(self, mode: str = "r", **kwargs: Any) -> Any:
            """Return fake text writer or bytes reader."""
            if mode == "w":
                opened_content_types.append(kwargs["content_type"])
                return FakeText()
            assert kwargs.get("if_generation_match") == self.generation
            data = held[self.name][0]

            class _BytesReader:
                """Context-managed byte reader for one stored generation."""

                def __enter__(self) -> _BytesReader:
                    """Return self."""
                    return self

                def __exit__(self, *_a: Any) -> None:
                    """Close reader."""

                def read(self) -> bytes:
                    """Return stored bytes."""
                    return data

            return _BytesReader()

        def upload_from_string(
            self, data: bytes, *, content_type: str, if_generation_match: int
        ) -> None:
            """Honor generation precondition."""
            current = held.get(self.name)
            cur_gen = 0 if current is None else current[1]
            if if_generation_match != cur_gen:
                raise PreconditionFailed("stale")
            held[self.name] = (data, cur_gen + 1)

    client = SimpleNamespace(bucket=lambda _name: SimpleNamespace(blob=Blob))
    store = GcsNamedObjectStore("bucket", project="p", client=client)

    with (
        pytest.raises(RuntimeError, match="abort"),
        store.open_write(
            "run/s.json", content_type="application/json", atomic=True
        ) as out,
    ):
        out.write("{")
        raise RuntimeError("abort")
    assert opened_content_types == ["application/json"]
    assert events == ["write", "terminate"]

    # Default `atomic=False` returns the raw text writer without abort-on-error.
    events.clear()
    with pytest.raises(RuntimeError, match="cut"), store.open_write("run/p.txt") as out:
        out.write("x")
        raise RuntimeError("cut")
    assert events == ["write", "text_close", "close"]

    assert await store.read_versioned("run/run.json") is None
    assert await store.write_versioned("run/run.json", b"v1", None) is True
    assert await store.write_versioned("run/run.json", b"v2", None) is False
    found = await store.read_versioned("run/run.json")
    assert found == (b"v1", "1")
    assert await store.write_versioned("run/run.json", b"v2", "1") is True
    assert await store.write_versioned("run/run.json", b"v3", "1") is False
    assert await store.read_versioned("run/run.json") == (b"v2", "2")


def _gcs_upload(
    monkeypatch: pytest.MonkeyPatch, *, fails_at: int
) -> tuple[GcsNamedObjectStore, list[str]]:
    """A store on the cloud library's own writer, whose chunk *fails_at* is refused."""
    from google.cloud.storage import Bucket, fileio
    from google.cloud.storage.blob import Blob

    calls: list[str] = []

    def start(_blob: Any, _client: Any, stream: Any, *_a: Any, **_k: Any) -> Any:
        """Begin an upload that reads its chunks from the writer's own buffer."""

        def send(_transport: Any, **_kwargs: Any) -> None:
            """Take one chunk, or lose the connection at the chosen one."""
            calls.append("chunk")
            if len(calls) == fails_at:
                raise ConnectionError("lost")
            stream.read(CHUNK)

        upload = SimpleNamespace(upload_url="upload-1", transmit_next_chunk=send)
        return upload, SimpleNamespace(delete=lambda url: calls.append(f"cancel {url}"))

    monkeypatch.setattr(fileio, "DEFAULT_CHUNK_SIZE", CHUNK)
    monkeypatch.setattr(Blob, "_initiate_resumable_upload", start)
    client: Any = SimpleNamespace(bucket=lambda name: Bucket(SimpleNamespace(), name))
    return GcsNamedObjectStore("bucket", project="p", client=client), calls


def test_gcs_failed_close_cancels_the_upload(monkeypatch: pytest.MonkeyPatch) -> None:
    """A last chunk that fails is cancelled once, and the caller sees its own error."""
    store, calls = _gcs_upload(monkeypatch, fails_at=1)
    out = store.open_write("run/s.json", atomic=True)
    out.write("{")
    with pytest.raises(ConnectionError, match="lost"):
        out.__exit__(None, None, None)
    assert calls == ["chunk", "cancel upload-1"]
    out.__exit__(RuntimeError, RuntimeError("aborted"), None)
    out.close()
    assert calls == ["chunk", "cancel upload-1"]


def test_gcs_abort_sends_no_more_text(monkeypatch: pytest.MonkeyPatch) -> None:
    """Text still held back would fill a second chunk, which aborting must not send."""
    store, calls = _gcs_upload(monkeypatch, fails_at=2)
    out = store.open_write("run/s.json", atomic=True)
    out.write("x" * CHUNK)
    out.write("y" * (CHUNK - 50))
    out.write("z" * 100)
    assert calls == ["chunk"]
    out.__exit__(RuntimeError, RuntimeError("aborted"), None)
    del out
    gc.collect()
    assert calls == ["chunk", "cancel upload-1"]


def test_local_failed_close_leaves_no_temp_file(tmp_path: Path) -> None:
    """A full disk found at close keeps the old file and removes the temp file."""
    (tmp_path / "s.json").write_text("old")
    out = LocalNamedObjectStore(tmp_path).open_write("s.json", atomic=True)
    handle = out._handle  # type: ignore[attr-defined]

    def full() -> None:
        """Close the file and report the text it could not write."""
        handle.close()
        raise OSError(errno.ENOSPC, "disk full")

    out._handle = SimpleNamespace(close=full)  # type: ignore[attr-defined]
    with pytest.raises(OSError, match="disk full"):
        out.__exit__(None, None, None)
    out.__exit__(RuntimeError, RuntimeError("aborted"), None)
    assert [(p.name, p.read_text()) for p in tmp_path.iterdir()] == [("s.json", "old")]

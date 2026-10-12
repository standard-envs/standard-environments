"""`names(prefix)` on the named object store, for pulling a live prefix (414)."""

from __future__ import annotations

from pathlib import Path

from ge_core.gcp_batch.objects import LocalNamedObjectStore, NamedObjectStore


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


async def test_local_store_refuses_an_escaping_prefix(tmp_path: Path) -> None:
    store = LocalNamedObjectStore(tmp_path)
    try:
        [name async for name in store.names("../")]
    except ValueError as exc:
        assert "unsafe object name" in str(exc)
    else:
        raise AssertionError("an escaping prefix must be refused")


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
    """A blob that records the file it was handed."""

    def __init__(self, name: str, uploads: list[tuple[str, str, str]]) -> None:
        self.name, self._uploads = name, uploads

    def upload_from_filename(self, path: str, *, content_type: str) -> None:
        """Record the upload: object name, file path and content type."""
        self._uploads.append((self.name, path, content_type))


class _UploadBucket:
    """A bucket whose blobs record their uploads."""

    def __init__(self) -> None:
        self.uploads: list[tuple[str, str, str]] = []

    def blob(self, name: str) -> _UploadBlob:
        """The blob called *name*."""
        return _UploadBlob(name, self.uploads)


class _UploadClient:
    """A GCS client holding one recording bucket."""

    def __init__(self) -> None:
        self.held = _UploadBucket()

    def bucket(self, name: str) -> _UploadBucket:
        """The recording bucket, for the CAS bucket's name only."""
        assert name == "cas-bucket"
        return self.held


async def test_gcs_store_uploads_a_trace_file_from_disk_under_its_name(
    tmp_path: Path,
) -> None:
    """Codex (PR 883): the production store streams the masked file itself, under the
    trace's own object name."""
    from ge_core.gcp_batch.objects import GcsNamedObjectStore

    client = _UploadClient()
    store = GcsNamedObjectStore("cas-bucket", project="p", client=client)
    masked = tmp_path / "0"
    masked.write_text("line\n")

    await store.write_file("plugin-runs/a/traces/cli/stdout.jsonl", masked)

    assert client.held.uploads == [
        ("plugin-runs/a/traces/cli/stdout.jsonl", str(masked), "text/plain")
    ]

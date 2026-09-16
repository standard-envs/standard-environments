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

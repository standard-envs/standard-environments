"""Concurrent harness source reads and cancellation of active source work."""

import asyncio
import io
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI, Request

from ge_api import deps
from ge_api.db.tables import HarnessVersion
from ge_api.routers import harnesses
from ge_cli_core.harness_package import pack


@pytest.fixture
def source_app(monkeypatch):
    """Exercise real route dependencies without database or upstream I/O."""
    app = FastAPI()
    app.include_router(harnesses.router)

    async def principal(request: Request):
        """Identify callers independently of their chosen transport credential."""
        return SimpleNamespace(user_id=request.headers.get("x-test-user", "alice"))

    def unused():
        """Supply dependencies unused while bodies remain in flight."""
        return None

    def settings():
        """Supply the configured platform key prefix to the upload route."""
        return SimpleNamespace(
            settings=SimpleNamespace(identity=SimpleNamespace(api_key_prefix="ge-sk-"))
        )

    async def tree(*args):
        """Return a tiny tree through the real source route."""
        return harnesses.SourceTree(
            repository="example/harness",
            revision="a" * 40,
            paths=["main.py"],
            entrypoints=["main.py"],
            view="original",
        )

    app.dependency_overrides[deps.get_current_user] = principal
    app.dependency_overrides[deps.get_session] = unused
    app.dependency_overrides[deps.get_object_storage] = unused
    app.dependency_overrides[deps.get_services] = settings
    monkeypatch.setattr(harnesses, "source_tree", tree)
    return app


@pytest.mark.parametrize(
    ("method", "suffix"),
    [
        ("GET", "/tree"),
        ("GET", "/file?path=main.py"),
        ("GET", "/archive"),
        ("HEAD", "/archive"),
    ],
)
async def test_uploaded_version_returns_connection_before_cas(
    source_app, method, suffix
):
    """Uploaded source reads give back the session's connection before CAS opens."""
    archive = pack({"main.py": b"print(42)\n"})
    row = HarnessVersion(
        version_id=uuid4(),
        owner_id="alice",
        name="test-harness",
        digest="sha256:" + "a" * 64,
        size_bytes=len(archive),
        provenance="upload",
    )
    session = SimpleNamespace(
        get=AsyncMock(return_value=row), commit=AsyncMock(), close=AsyncMock()
    )
    # Archive downloads meter first, then close; tree and file reads commit.
    release = session.close if suffix == "/archive" else session.commit

    def open_reader(*args, **kwargs):
        """Require the loaded archive metadata to outlive the read transaction."""
        release.assert_awaited_once()
        return io.BytesIO(archive)

    storage = SimpleNamespace(open_reader=Mock(side_effect=open_reader))
    source_app.dependency_overrides[deps.get_session] = lambda: session
    source_app.dependency_overrides[deps.get_object_storage] = lambda: storage
    source_app.dependency_overrides[deps.get_api_config] = lambda: None
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=source_app), base_url="http://test"
    ) as client:
        response = await client.request(
            method, f"/harnesses/versions/{row.version_id}{suffix}"
        )
    assert response.status_code == 200, response.text
    storage.open_reader.assert_called_once_with(
        row.digest, expected_size=row.size_bytes
    )


@asynccontextmanager
async def stalled_upload(client, user):
    """Hold one streaming body until cancellation and always reclaim its task."""
    started = asyncio.Event()

    async def body():
        """Deliver one byte, then simulate a client that never finishes."""
        yield b"x"
        started.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(
        client.post(
            "/harnesses/versions",
            headers={"x-test-user": user},
            content=body(),
        )
    )
    try:
        await asyncio.wait_for(started.wait(), 2)
        yield task
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_stalled_uploads_leave_archive_browsing_available(source_app):
    """A tree lookup finishes while two uploads are still receiving data."""
    async with (
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=source_app), base_url="http://test"
        ) as client,
        stalled_upload(client, "alice"),
        stalled_upload(client, "bob"),
    ):
        response = await client.get(
            "/harnesses/aider/tree", headers={"x-test-user": "carol"}
        )
        assert response.status_code == 200, response.text


async def test_one_principal_can_read_another_tree_while_one_is_busy(
    source_app, monkeypatch
):
    """A caller can finish a tree lookup while its earlier lookup is still waiting."""
    started = asyncio.Queue()

    async def tree(session, client, name, *args):
        """Hold the slow lookups until the test cancels them."""
        if name == "slow":
            started.put_nowait(None)
            await asyncio.Event().wait()
        return harnesses.SourceTree(
            repository="example/harness",
            revision="a" * 40,
            paths=[],
            entrypoints=[],
            view="original",
        )

    monkeypatch.setattr(harnesses, "source_tree", tree)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=source_app), base_url="http://test"
    ) as client:
        tasks = [
            asyncio.create_task(
                client.get("/harnesses/slow/tree", headers={"x-test-user": user})
            )
            for user in ("alice", "bob")
        ]
        try:
            for _ in tasks:
                await asyncio.wait_for(started.get(), 0.5)
            for user in ("alice", "carol"):
                response = await client.get(
                    "/harnesses/aider/tree", headers={"x-test-user": user}
                )
                assert response.status_code == 200, response.text
                assert response.json()["repository"] == "example/harness"
            assert all(not task.done() for task in tasks)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.parametrize("worker_fails", [False, True])
async def test_cancelled_upload_waits_for_its_worker(
    source_app, monkeypatch, worker_fails
):
    """Repeated cancellation drains the parser and never resumes ingestion."""
    from threading import Event

    started = asyncio.Event()
    release = Event()
    loop = asyncio.get_running_loop()
    errors = []
    previous_handler = loop.get_exception_handler()

    def exception_handler(loop, context):
        """Record unconsumed worker exceptions for this request."""
        errors.append(context)

    def unpack(data):
        """Hold a real worker thread until the test permits completion or failure."""
        loop.call_soon_threadsafe(started.set)
        assert release.wait(5), "worker was not released"
        if worker_fails:
            raise ValueError("worker failed after cancellation")
        return {"se.toml": b'[harness]\nname="cancelled"\n'}

    ingest = AsyncMock()
    monkeypatch.setattr(harnesses, "unpack", unpack)
    monkeypatch.setattr(harnesses, "ingest", ingest)
    loop.set_exception_handler(exception_handler)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=source_app), base_url="http://test"
    ) as client:
        task = asyncio.create_task(
            client.post("/harnesses/versions", content=b"archive")
        )
        try:
            await asyncio.wait_for(started.wait(), 2)
            task.cancel("original cancellation")
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            task.cancel("repeated cancellation")
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            assert not task.done(), "request ended before its worker"
            release.set()
            with pytest.raises(asyncio.CancelledError, match="original cancellation"):
                await asyncio.wait_for(task, 2)
            ingest.assert_not_awaited()
            await asyncio.sleep(0)
            assert not errors
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)
            loop.set_exception_handler(previous_handler)


@pytest.mark.parametrize("raw", [False, True])
async def test_public_file_reads_finish_while_two_reads_are_busy(
    source_app, monkeypatch, raw
):
    """Another read can finish for a busy caller or a third caller."""
    started = asyncio.Queue()
    release = asyncio.Event()

    async def read(client, name, view, revision, path):
        """Hold two reads while returning content for the requested quick file."""
        if path == "blocked.py":
            started.put_nowait(None)
            await release.wait()
        return b"print(42)\n"

    monkeypatch.setattr(harnesses, "source_file", read)
    params = {"revision": "a" * 40, "path": "blocked.py", "raw": str(raw).lower()}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=source_app), base_url="http://test"
    ) as client:
        tasks = [
            asyncio.create_task(
                client.get(
                    "/harnesses/codex/file",
                    params=params,
                    headers={"x-test-user": user},
                )
            )
            for user in ("alice", "bob")
        ]
        try:
            for _ in tasks:
                await asyncio.wait_for(started.get(), 0.5)
            for user in ("alice", "carol"):
                response = await client.get(
                    "/harnesses/codex/file",
                    params={**params, "path": "quick.py"},
                    headers={"x-test-user": user},
                )
                assert response.status_code == 200, response.text
                assert response.content == b"print(42)\n"
            tree = await client.get("/harnesses/codex/tree")
            assert tree.status_code == 200
            assert all(not task.done() for task in tasks)
            release.set()
            completed = await asyncio.gather(*tasks)
            assert all(response.status_code == 200 for response in completed)
            retry = await client.get("/harnesses/codex/file", params=params)
            assert retry.status_code == 200
        finally:
            release.set()
            await asyncio.gather(*tasks, return_exceptions=True)


async def test_public_file_read_can_retry_after_validation_error(
    source_app, monkeypatch
):
    """A preview error leaves the caller able to request the file again."""
    read = AsyncMock(side_effect=[ValueError("missing file"), b"print(42)\n"])
    monkeypatch.setattr(harnesses, "source_file", read)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=source_app), base_url="http://test"
    ) as client:
        params = {"revision": "a" * 40, "path": "main.py", "view": "adapter"}
        failed = await client.get("/harnesses/codex/file", params=params)
        assert failed.status_code == 422
        assert failed.json()["detail"] == "missing file"
        retried = await client.get("/harnesses/codex/file", params=params)
        assert retried.status_code == 200
        assert retried.content == b"print(42)\n"


async def test_cancelled_public_file_waits_for_its_worker(source_app, monkeypatch):
    """Cancelling a file read still drains its worker while another read can finish."""
    from threading import Event

    from ge_api.services.harness_workers import source_thread

    started = asyncio.Event()
    release = Event()
    loop = asyncio.get_running_loop()

    def worker():
        """Hold real package-reading work until the test allows it to finish."""
        loop.call_soon_threadsafe(started.set)
        assert release.wait(5), "worker was not released"
        return b"print(42)\n"

    async def read(*args):
        """Use the same cancellation-safe worker boundary as installed source reads."""
        return await source_thread(worker)

    monkeypatch.setattr(harnesses, "source_file", read)
    params = {"revision": "a" * 40, "path": "main.py", "view": "adapter"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=source_app), base_url="http://test"
    ) as client:
        task = asyncio.create_task(client.get("/harnesses/codex/file", params=params))
        try:
            await asyncio.wait_for(started.wait(), 2)
            task.cancel("first cancellation")
            await asyncio.sleep(0)
            task.cancel("second cancellation")
            await asyncio.sleep(0)
            assert not task.done()
            monkeypatch.setattr(
                harnesses, "source_file", AsyncMock(return_value=b"safe\n")
            )
            concurrent = await client.get("/harnesses/codex/file", params=params)
            assert concurrent.status_code == 200
            assert concurrent.content == b"safe\n"
            assert not task.done()
            release.set()
            with pytest.raises(asyncio.CancelledError, match="first cancellation"):
                await task
            retry = await client.get("/harnesses/codex/file", params=params)
            assert retry.status_code == 200
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("write_fails", [False, True])
async def test_cancelled_cas_write_finishes_without_publishing(
    source_app, monkeypatch, tmp_path, write_fails
):
    """Drain an active CAS write under repeated cancellation without creating a row."""
    from threading import Event

    from ge_api.services import harness_versions
    from ge_core.adapters.local_storage import LocalFileStorage

    reserve = AsyncMock(return_value=None)
    monkeypatch.setattr(harness_versions, "reserve", reserve)
    storage = LocalFileStorage(tmp_path / "cas")
    session = SimpleNamespace(execute=AsyncMock(), commit=AsyncMock())
    started = asyncio.Event()
    release = Event()
    loop = asyncio.get_running_loop()
    original_write = LocalFileStorage._put_bytes_sync

    def write(self, data, content_type, newly_stored=False):
        """Block the real store's thread before completing its atomic CAS write."""
        loop.call_soon_threadsafe(started.set)
        assert release.wait(5), "write was not released"
        if write_fails:
            raise OSError("CAS write failed after cancellation")
        return original_write(self, data, content_type, newly_stored)

    def get_storage():
        """Use the real local adapter through the route's storage dependency."""
        return storage

    def get_session():
        """Track attempted database publication after cancellation."""
        return session

    source_app.dependency_overrides[deps.get_object_storage] = get_storage
    source_app.dependency_overrides[deps.get_session] = get_session
    monkeypatch.setattr(LocalFileStorage, "_put_bytes_sync", write)
    archive = pack({"se.toml": b'[harness]\nname="cancelled-write"\n'})
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=source_app), base_url="http://test"
    ) as client:
        task = asyncio.create_task(client.post("/harnesses/versions", content=archive))
        try:
            await asyncio.wait_for(started.wait(), 2)
            task.cancel("original cancellation")
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            task.cancel("repeated cancellation")
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            assert not task.done(), "CAS worker outlived its request"
            release.set()
            with pytest.raises(asyncio.CancelledError, match="original cancellation"):
                await asyncio.wait_for(task, 2)
            reserve.assert_awaited_once()
            session.execute.assert_not_awaited()
            session.commit.assert_not_awaited()
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)

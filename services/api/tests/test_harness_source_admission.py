"""Source body admission cannot monopolize archive browsing capacity."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI, Request

from ge_api import deps
from ge_api.routers import harnesses, source_admission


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
        """Return a tiny tree through the real archive admission dependency."""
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
    """Two incomplete uploads do not consume either archive-work slot."""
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


async def test_upload_ingress_caps_principal_and_process_and_releases(source_app):
    """Reject duplicate and excess streams; cancellation frees capacity."""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=source_app), base_url="http://test"
    ) as client:
        async with stalled_upload(client, "alice"):
            denied = await client.post(
                "/harnesses/versions", headers={"x-test-user": "alice"}, content=b"bad"
            )
            assert denied.status_code == 429, denied.text
            async with stalled_upload(client, "bob"):
                denied = await client.post(
                    "/harnesses/versions",
                    headers={"x-test-user": "carol"},
                    content=b"bad",
                )
                assert denied.status_code == 429, denied.text
        async with stalled_upload(client, "alice"), stalled_upload(client, "bob"):
            pass


async def test_upload_deadline_is_absolute_and_releases_ingress(
    source_app, monkeypatch
):
    """Regular chunks cannot renew the deadline, and a timed-out user can retry."""
    monkeypatch.setattr(source_admission, "UPLOAD_BODY_SECONDS", 0.05)

    async def drip():
        """Make progress indefinitely, faster than an idle read timeout."""
        while True:
            yield b"x"
            await asyncio.sleep(0.005)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=source_app), base_url="http://test"
    ) as client:
        response = await asyncio.wait_for(
            client.post("/harnesses/versions", content=drip()), 1
        )
        assert response.status_code == 408, response.text
        response = await client.post("/harnesses/versions", content=b"invalid gzip")
        assert response.status_code == 422, response.text


async def test_one_principal_cannot_take_all_archive_work(source_app, monkeypatch):
    """A caller's blocked tree lookup leaves one work slot for another user."""
    started = asyncio.Event()

    async def tree(session, client, name, *args):
        """Hold the first lookup while allowing the other user's lookup to finish."""
        if name == "slow":
            started.set()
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
        task = asyncio.create_task(client.get("/harnesses/slow/tree"))
        try:
            await asyncio.wait_for(started.wait(), 2)
            denied = await client.get("/harnesses/aider/tree")
            assert denied.status_code == 429, denied.text
            allowed = await client.get(
                "/harnesses/aider/tree", headers={"x-test-user": "bob"}
            )
            assert allowed.status_code == 200, allowed.text
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        response = await client.get("/harnesses/aider/tree")
        assert response.status_code == 200, response.text


async def test_completed_upload_rejects_busy_work_without_unpacking(
    source_app, monkeypatch
):
    """A completed body never queues or expands while both workers are busy."""
    from unittest.mock import Mock

    unpack = Mock(side_effect=AssertionError("must not expand before admission"))
    monkeypatch.setattr(harnesses, "unpack", unpack)
    assert source_admission._SOURCE_SLOTS.acquire(blocking=False)
    assert source_admission._SOURCE_SLOTS.acquire(blocking=False)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=source_app), base_url="http://test"
        ) as client:
            response = await asyncio.wait_for(
                client.post("/harnesses/versions", content=b"archive"), 1
            )
            assert response.status_code == 429, response.text
            unpack.assert_not_called()
    finally:
        source_admission._SOURCE_SLOTS.release()
        source_admission._SOURCE_SLOTS.release()
    assert not source_admission._UPLOAD_USERS


async def test_oversized_upload_releases_ingress(source_app, monkeypatch):
    """The body cap remains enforced before unpacking and allows a later retry."""
    monkeypatch.setattr(source_admission, "MAX_ARCHIVE", 8)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=source_app), base_url="http://test"
    ) as client:
        response = await client.post("/harnesses/versions", content=b"x" * 9)
        assert response.status_code == 413, response.text
        response = await client.post("/harnesses/versions", content=b"bad")
        assert response.status_code == 422, response.text


@pytest.mark.parametrize("worker_fails", [False, True])
async def test_cancelled_upload_retains_admission_until_worker_finishes(
    source_app, monkeypatch, worker_fails
):
    """Repeated cancellation retains leases and never resumes ingestion."""
    from threading import Event
    from unittest.mock import AsyncMock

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
            assert not task.done(), "request released admission before its worker ended"
            refused = await client.post("/harnesses/versions", content=b"archive")
            assert refused.status_code == 429
            assert source_admission._SOURCE_SLOTS.acquire(blocking=False)
            try:
                assert not source_admission._SOURCE_SLOTS.acquire(blocking=False)
            finally:
                source_admission._SOURCE_SLOTS.release()
            release.set()
            with pytest.raises(asyncio.CancelledError, match="original cancellation"):
                await asyncio.wait_for(task, 2)
            ingest.assert_not_awaited()
            assert not source_admission._SOURCE_USERS
            assert not source_admission._UPLOAD_USERS
            assert source_admission._SOURCE_SLOTS.acquire(blocking=False)
            assert source_admission._SOURCE_SLOTS.acquire(blocking=False)
            source_admission._SOURCE_SLOTS.release()
            source_admission._SOURCE_SLOTS.release()
            await asyncio.sleep(0)
            assert not errors
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)
            loop.set_exception_handler(previous_handler)


@pytest.mark.parametrize("raw", [False, True])
async def test_public_file_admission_bounds_callers_without_blocking_trees(
    source_app, monkeypatch, raw
):
    """One caller cannot take both readers, and busy readers leave trees available."""
    started = asyncio.Queue()
    release = asyncio.Event()
    calls = []

    async def read(session, client, name, view, revision, path):
        """Hold admitted reads and record that refused requests never begin work."""
        calls.append(path)
        if path == "blocked.py":
            started.put_nowait(None)
            await release.wait()
        return b"print(42)\n"

    monkeypatch.setattr(harnesses, "source_file", read)
    params = {"revision": "a" * 40, "path": "blocked.py", "raw": str(raw).lower()}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=source_app), base_url="http://test"
    ) as client:
        tasks = []
        try:
            tasks.append(
                asyncio.create_task(client.get("/harnesses/codex/file", params=params))
            )
            await asyncio.wait_for(started.get(), 2)
            refused = await client.get(
                "/harnesses/codex/file", params={**params, "path": "quick.py"}
            )
            assert refused.status_code == 429
            tasks.append(
                asyncio.create_task(
                    client.get(
                        "/harnesses/codex/file",
                        params=params,
                        headers={"x-test-user": "bob"},
                    )
                )
            )
            await asyncio.wait_for(started.get(), 2)
            refused = await client.get(
                "/harnesses/codex/file",
                params={**params, "path": "quick.py"},
                headers={"x-test-user": "carol"},
            )
            assert refused.status_code == 429
            assert calls == ["blocked.py", "blocked.py"]
            tree = await client.get("/harnesses/codex/tree")
            assert tree.status_code == 200
            release.set()
            completed = await asyncio.gather(*tasks)
            assert all(response.status_code == 200 for response in completed)
            retry = await client.get("/harnesses/codex/file", params=params)
            assert retry.status_code == 200
        finally:
            release.set()
            await asyncio.gather(*tasks, return_exceptions=True)


async def test_public_file_admission_is_separate_and_releases_errors(
    source_app, monkeypatch
):
    """Busy archive workers cannot block file reads, even after a failed request."""
    from unittest.mock import AsyncMock

    read = AsyncMock(side_effect=[ValueError("missing file"), b"print(42)\n"])
    monkeypatch.setattr(harnesses, "source_file", read)
    assert source_admission._SOURCE_SLOTS.acquire(blocking=False)
    assert source_admission._SOURCE_SLOTS.acquire(blocking=False)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=source_app), base_url="http://test"
        ) as client:
            params = {"revision": "a" * 40, "path": "main.py", "view": "adapter"}
            failed = await client.get("/harnesses/codex/file", params=params)
            assert failed.status_code == 422
            retried = await client.get("/harnesses/codex/file", params=params)
            assert retried.status_code == 200
    finally:
        source_admission._SOURCE_SLOTS.release()
        source_admission._SOURCE_SLOTS.release()


async def test_cancelled_public_file_retains_reader_until_worker_finishes(
    source_app, monkeypatch
):
    """Thread cancellation cannot free a reader for replacement work before it ends."""
    from threading import Event
    from unittest.mock import AsyncMock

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
            refused = await client.get("/harnesses/codex/file", params=params)
            assert refused.status_code == 429
            release.set()
            with pytest.raises(asyncio.CancelledError, match="first cancellation"):
                await task
            retry = await client.get("/harnesses/codex/file", params=params)
            assert retry.status_code == 200
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("write_fails", [False, True])
async def test_cancelled_cas_write_retains_admission_without_publishing(
    source_app, monkeypatch, tmp_path, write_fails
):
    """Drain an active CAS write under repeated cancellation without creating a row."""
    from threading import Event
    from unittest.mock import AsyncMock

    from ge_api.services import harness_versions
    from ge_core.adapters.local_storage import LocalFileStorage
    from ge_core.harness_package import pack

    reserve = AsyncMock(return_value=None)
    monkeypatch.setattr(harness_versions, "reserve", reserve)
    storage = LocalFileStorage(tmp_path / "cas")
    session = SimpleNamespace(execute=AsyncMock(), commit=AsyncMock())
    started = asyncio.Event()
    release = Event()
    loop = asyncio.get_running_loop()
    original_write = LocalFileStorage._put_bytes_sync

    def write(self, data, content_type):
        """Block the real store's thread before completing its atomic CAS write."""
        loop.call_soon_threadsafe(started.set)
        assert release.wait(5), "write was not released"
        if write_fails:
            raise OSError("CAS write failed after cancellation")
        return original_write(self, data, content_type)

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
            assert not task.done(), "CAS worker outlived source admission"
            refused = await client.post("/harnesses/versions", content=archive)
            assert refused.status_code == 429
            assert "alice" in source_admission._SOURCE_USERS
            assert "alice" in source_admission._UPLOAD_USERS
            release.set()
            with pytest.raises(asyncio.CancelledError, match="original cancellation"):
                await asyncio.wait_for(task, 2)
            reserve.assert_awaited_once()
            session.execute.assert_not_awaited()
            session.commit.assert_not_awaited()
            assert not source_admission._SOURCE_USERS
            assert not source_admission._UPLOAD_USERS
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)

"""Source body admission cannot monopolize archive browsing capacity."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI, Request

from ge_api import deps
from ge_api.routers import harnesses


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
    monkeypatch.setattr(harnesses, "UPLOAD_BODY_SECONDS", 0.05, raising=False)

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

    async def tree(client, name, *args):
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
    assert harnesses._SOURCE_SLOTS.acquire(blocking=False)
    assert harnesses._SOURCE_SLOTS.acquire(blocking=False)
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
        harnesses._SOURCE_SLOTS.release()
        harnesses._SOURCE_SLOTS.release()
    assert not harnesses._UPLOAD_USERS


async def test_oversized_upload_releases_ingress(source_app, monkeypatch):
    """The body cap remains enforced before unpacking and allows a later retry."""
    monkeypatch.setattr(harnesses, "MAX_ARCHIVE", 8)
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
        return {"ge.toml": b'[harness]\nname="cancelled"\n'}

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
            assert harnesses._SOURCE_SLOTS.acquire(blocking=False)
            try:
                assert not harnesses._SOURCE_SLOTS.acquire(blocking=False)
            finally:
                harnesses._SOURCE_SLOTS.release()
            release.set()
            with pytest.raises(asyncio.CancelledError, match="original cancellation"):
                await asyncio.wait_for(task, 2)
            ingest.assert_not_awaited()
            assert not harnesses._SOURCE_USERS
            assert not harnesses._UPLOAD_USERS
            assert harnesses._SOURCE_SLOTS.acquire(blocking=False)
            assert harnesses._SOURCE_SLOTS.acquire(blocking=False)
            harnesses._SOURCE_SLOTS.release()
            harnesses._SOURCE_SLOTS.release()
            await asyncio.sleep(0)
            assert not errors
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)
            loop.set_exception_handler(previous_handler)

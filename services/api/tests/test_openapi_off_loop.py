"""The API description is built in a thread, once, and never served half built."""

import asyncio
import threading
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import httpx
import pytest

from ge_api.main import create_app
from ge_api.routers import bundles


class _Streamed:
    """The streamed-body schemas, added after FastAPI has stored its own document."""

    def __init__(self, before: Callable[[], None]) -> None:
        """Call *before* while the stored document still lacks these schemas."""
        self.before = before

    def keys(self) -> Iterator[str]:
        """The one schema's name, as `dict.update` asks for it."""
        self.before()
        return iter(["Streamed"])

    def __getitem__(self, name: str) -> dict[str, str]:
        """The schema itself."""
        return {"type": "object"}


@pytest.fixture
def builds(monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    """One entry per build: whether it ran on a thread with an event loop."""
    seen: list[bool] = []

    def generate(**_: object) -> dict[str, Any]:
        """Stand in for FastAPI's seconds-long walk of every route."""
        try:
            asyncio.get_running_loop()
            seen.append(True)
        except RuntimeError:
            seen.append(False)
        return {"openapi": "3.1.0", "paths": {}}

    monkeypatch.setattr("fastapi.applications.get_openapi", generate)
    return seen


def _client() -> httpx.AsyncClient:
    """A client of a new app, which has built no document yet."""
    transport = httpx.ASGITransport(app=create_app(), raise_app_exceptions=False)
    return httpx.AsyncClient(transport=transport, base_url="http://api")


def _schemas(answer: httpx.Response) -> list[str]:
    """The schema names a served document lists."""
    return list(answer.json().get("components", {}).get("schemas", {}))


async def test_the_document_is_built_off_the_loop(builds):
    """The first read builds in a thread; the next one builds nothing."""
    async with _client() as client:
        first = await client.get("/openapi.json")
        second = await client.get("/openapi.json")

    assert builds == [False]
    assert first.status_code == second.status_code == 200
    assert _schemas(first) == _schemas(second) == list(bundles.STREAMED_BODY_SCHEMAS)


async def test_a_second_reader_waits_for_the_whole_document(builds, monkeypatch):
    """A read sent while the stored document is half built gets the whole one."""
    half_stored, release = threading.Event(), threading.Event()
    released_in_time = []

    def pause() -> None:
        """Hold the build here until the test has sent its second read."""
        half_stored.set()
        released_in_time.append(release.wait(5))

    monkeypatch.setattr(bundles, "STREAMED_BODY_SCHEMAS", _Streamed(pause))
    async with _client() as client:
        first = asyncio.create_task(client.get("/openapi.json"))
        assert await asyncio.to_thread(half_stored.wait, 5)
        second = asyncio.create_task(client.get("/openapi.json"))
        await asyncio.wait({second}, timeout=0.1)
        release.set()
        answers = await asyncio.gather(first, second)

    assert released_in_time == [True]
    assert [_schemas(answer) for answer in answers] == [["Streamed"], ["Streamed"]]
    assert len(builds) == 1


async def test_a_build_leaves_the_shared_threads_free(builds, monkeypatch):
    """Other `to_thread` work runs while a build and its waiting readers are held."""
    release = threading.Event()
    released_in_time = []

    def pause() -> None:
        """Hold the build here until the other work has run."""
        released_in_time.append(release.wait(5))

    monkeypatch.setattr(bundles, "STREAMED_BODY_SCHEMAS", _Streamed(pause))
    asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(1))
    async with _client() as client:
        reads = [asyncio.create_task(client.get("/openapi.json")) for _ in range(3)]
        await asyncio.sleep(0.05)
        await asyncio.to_thread(release.set)
        answers = await asyncio.gather(*reads)

    assert released_in_time == [True]
    assert [answer.status_code for answer in answers] == [200] * 3


async def test_a_failed_build_is_not_kept(builds, monkeypatch):
    """A build that raises half way answers 500, and the next read builds again."""
    failures = [RuntimeError("no schemas")]

    def fail_once() -> None:
        """Raise on the first build only."""
        if failures:
            raise failures.pop()

    monkeypatch.setattr(bundles, "STREAMED_BODY_SCHEMAS", _Streamed(fail_once))
    async with _client() as client:
        failed = await client.get("/openapi.json")
        async with asyncio.timeout(5):
            retried = await client.get("/openapi.json")

    assert failed.status_code == 500
    assert retried.status_code == 200
    assert _schemas(retried) == ["Streamed"]
    assert len(builds) == 2

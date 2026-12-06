"""Source archive bodies reach consumers without whole-body buffering."""

import tracemalloc
from types import SimpleNamespace
from unittest.mock import AsyncMock

from ge_api.routers import harnesses


async def test_upload_reads_large_body_with_bounded_peak_memory(monkeypatch):
    """An over-32-MiB mocked body is consumed without collecting it in memory."""
    chunk = b"x" * 8192
    count = 32 * 1024 * 1024 // len(chunk) + 1

    class Request:
        """Supply many references to the same small chunk."""

        async def stream(self):
            """Yield a body larger than the old archive cap."""
            for _ in range(count):
                yield chunk

    def consume(data):
        """Read the real parser input in bounded pieces without retaining them."""
        if isinstance(data, bytes):
            return len(data)
        total = 0
        while piece := data.read(len(chunk)):
            total += len(piece)
        return total

    monkeypatch.setattr(harnesses, "MAX_ARCHIVE", 64 * 1024 * 1024, raising=False)
    monkeypatch.setattr(harnesses, "unpack", consume)
    ingest = AsyncMock(return_value="saved")
    monkeypatch.setattr(harnesses, "ingest", ingest)
    service = SimpleNamespace(
        settings=SimpleNamespace(identity=SimpleNamespace(api_key_prefix="key"))
    )
    tracemalloc.start()
    try:
        result = await harnesses.upload(
            SimpleNamespace(user_id="stream-test"), None, None, Request(), service, None
        )
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert result == "saved"
    assert ingest.await_args.args[3] == count * len(chunk)
    assert peak < 8 * 1024 * 1024, f"compressed input peak was {peak} bytes"


async def test_upstream_parser_receives_first_chunk_before_response_finishes(
    monkeypatch,
):
    """A slow codeload response is parsed as it arrives, not collected first."""
    import asyncio
    from unittest.mock import AsyncMock

    import httpx

    from ge_api.services import harness_upstream

    seen = asyncio.Event()
    loop = asyncio.get_running_loop()

    class Body(httpx.AsyncByteStream):
        """Wait for the parser to read the first response chunk."""

        async def __aiter__(self):
            """Send one chunk, wait for consumption, then finish."""
            yield b"first"
            await seen.wait()
            yield b"second"

    def parse(data):
        """Read the first chunk and release the producer."""
        assert data.read(5) == b"first"
        loop.call_soon_threadsafe(seen.set)
        assert data.read() == b"second"
        return {"main.py": 6}

    def respond(request):
        """Return a streamed archive without contacting GitHub."""
        return httpx.Response(200, stream=Body())

    monkeypatch.setattr(harness_upstream, "archive_tree", parse)
    session = SimpleNamespace(scalar=AsyncMock(return_value=None), commit=AsyncMock())
    transport = httpx.MockTransport(respond)
    async with httpx.AsyncClient(transport=transport) as client:
        result = await asyncio.wait_for(
            harness_upstream.tree_sizes(session, client, "org/repo", "a" * 40), 0.2
        )
    assert result == {"main.py": 6}


async def test_github_import_parses_before_archive_response_finishes(monkeypatch):
    """Repository imports consume codeload chunks while the response is open."""
    import asyncio
    from uuid import uuid4

    import httpx

    from ge_api.services import repo_sources
    from ge_core.github_app import GithubApp
    from ge_core.harness_package import SourceFiles

    seen = asyncio.Event()
    loop = asyncio.get_running_loop()

    class Body(httpx.AsyncByteStream):
        """Pause the response until its first chunk reaches the parser."""

        async def __aiter__(self):
            """Yield a first chunk and wait for its consumption."""
            yield b"first"
            await seen.wait()
            yield b"second"

    def parse(data):
        """Observe the real import's parser input before allowing the tail."""
        assert data.read(5) == b"first"
        loop.call_soon_threadsafe(seen.set)
        assert data.read() == b"second"
        files = SourceFiles()
        files["main.py"] = b"x"
        return files

    def respond(request):
        """Return a streamed archive without contacting GitHub."""
        return httpx.Response(200, stream=Body())

    source = SimpleNamespace(full_name="org/repo", default_branch="main")
    monkeypatch.setattr(
        repo_sources, "load_repo_source", AsyncMock(return_value=source)
    )
    monkeypatch.setattr(
        repo_sources, "authorize_source", AsyncMock(return_value="token")
    )
    monkeypatch.setattr(harnesses, "unpack_repository", parse)
    monkeypatch.setattr(harnesses, "ingest", AsyncMock(return_value="saved"))
    transport = httpx.MockTransport(respond)
    async with httpx.AsyncClient(transport=transport) as client:
        github = GithubApp(None, client)
        github.head_commit = AsyncMock(return_value="a" * 40)
        github.tree = AsyncMock(
            return_value=[
                SimpleNamespace(kind="blob", mode="100644", path="main.py", size=1)
            ]
        )
        services = SimpleNamespace(
            settings=SimpleNamespace(identity=SimpleNamespace(api_key_prefix="key"))
        )
        result = await asyncio.wait_for(
            harnesses.import_repository(
                SimpleNamespace(user_id="alice"),
                None,
                None,
                github,
                harnesses.RepositoryImport(source_id=uuid4()),
                services,
                None,
            ),
            0.2,
        )
    assert result == "saved"


async def test_parser_failure_closes_a_stalled_body_promptly(monkeypatch):
    """An invalid archive does not wait for a sender that stopped after one chunk."""
    import asyncio

    import pytest
    from fastapi import HTTPException

    entered = asyncio.Event()
    closed = asyncio.Event()

    class Request:
        """A sender that never sends its second chunk."""

        async def stream(self):
            """Publish malformed bytes and block until cancelled."""
            try:
                yield b"bad"
                entered.set()
                await asyncio.Event().wait()
            finally:
                closed.set()

    def reject(data):
        """Reject only after reading the malformed initial bytes."""
        assert data.read(3) == b"bad"
        raise ValueError("bad archive")

    monkeypatch.setattr(harnesses, "unpack", reject)
    services = SimpleNamespace(
        settings=SimpleNamespace(identity=SimpleNamespace(api_key_prefix="key"))
    )
    with pytest.raises(HTTPException, match="bad archive") as failure:
        await asyncio.wait_for(
            harnesses.upload(
                SimpleNamespace(user_id="alice"), None, None, Request(), services, None
            ),
            0.2,
        )
    assert failure.value.status_code == 422
    assert entered.is_set() and closed.is_set()


async def test_cancelled_upload_drains_parser_before_returning(monkeypatch):
    """Repeated cancellation closes the body and waits for the active parser."""
    import asyncio
    from threading import Event

    import pytest

    from ge_api.services.bundle_stream import _END, ARCHIVE_READERS

    started = asyncio.Event()
    release = Event()
    closed = asyncio.Event()
    finished = asyncio.Event()
    loop = asyncio.get_running_loop()
    workers = []
    readers = []
    submit = ARCHIVE_READERS.submit

    def track_worker(function, *args, **kwargs):
        """Track the executor's real future, rather than its cancellable wrapper."""
        worker = submit(function, *args, **kwargs)
        workers.append(worker)

        def completed(_worker):
            """Signal from the reader thread when the executor work really ends."""
            loop.call_soon_threadsafe(finished.set)

        worker.add_done_callback(completed)
        return worker

    class Request:
        """Hold the body open after its initial bytes."""

        async def stream(self):
            """Send one chunk and record closure after cancellation."""
            try:
                yield b"abc"
                await asyncio.Event().wait()
            finally:
                closed.set()

    def parse(data):
        """Keep the worker running until the test releases it."""
        readers.append(data)
        assert data.read(3) == b"abc"
        loop.call_soon_threadsafe(started.set)
        assert release.wait(2)
        return {"main.py": b"pass"}

    monkeypatch.setattr(harnesses, "unpack", parse)
    monkeypatch.setattr(ARCHIVE_READERS, "submit", track_worker)
    ingest = AsyncMock()
    monkeypatch.setattr(harnesses, "ingest", ingest)
    services = SimpleNamespace(
        settings=SimpleNamespace(identity=SimpleNamespace(api_key_prefix="key"))
    )
    task = asyncio.create_task(
        harnesses.upload(
            SimpleNamespace(user_id="alice"), None, None, Request(), services, None
        )
    )
    try:
        await asyncio.wait_for(started.wait(), 0.2)
        task.cancel("first")
        await asyncio.wait_for(closed.wait(), 0.2)
        task.cancel("second")
        await asyncio.sleep(0)
        assert not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 0.2)
        # Awaiting ending directly is equivalent for this source path: its worker
        # also drains cancellation in await_without_cancelling before returning.
        await asyncio.wait_for(finished.wait(), 0.2)
        assert len(workers) == 1 and workers[0].done()
        assert not workers[0].cancelled() and workers[0].exception() is None
        assert closed.is_set()
        ingest.assert_not_awaited()
    finally:
        release.set()
        if readers and workers and not workers[0].done():
            readers[0].raw._chunks.put_nowait(_END)
            await asyncio.wait_for(finished.wait(), 0.2)
        await asyncio.gather(task, return_exceptions=True)


async def test_upstream_archive_budget_failure_uses_metadata_fallback(monkeypatch):
    """An expanded-size refusal still fetches the recursive metadata tree."""
    import httpx

    from ge_api.services import harness_upstream

    requests = []

    def parse(reader):
        """Raise the same budget error as an oversized expanded archive."""
        assert reader.read(3) == b"tar"
        raise harness_upstream.SourceBudgetExceeded("expanded source")

    def respond(request):
        """Return an archive first, then the tree metadata."""
        requests.append(request.url.host)
        if request.url.host == "codeload.github.com":
            return httpx.Response(200, content=b"tar")
        return httpx.Response(
            200,
            json={
                "truncated": False,
                "tree": [
                    {"path": "main.py", "type": "blob", "mode": "100644", "size": 5}
                ],
            },
        )

    monkeypatch.setattr(harness_upstream, "archive_tree", parse)
    session = SimpleNamespace(scalar=AsyncMock(return_value=None), commit=AsyncMock())
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        result = await harness_upstream.tree_sizes(
            session, client, "org/repo", "a" * 40
        )
    assert result == {"main.py": 5}
    assert requests == ["codeload.github.com", "api.github.com"]


async def test_upload_waits_for_the_complete_body_before_ingest(monkeypatch):
    """A parser that finishes early cannot publish before the final input chunk."""
    import asyncio

    import pytest

    parsed = asyncio.Event()
    release = asyncio.Event()
    loop = asyncio.get_running_loop()

    class Request:
        """Pause the final chunk after the parser has read its input."""

        async def stream(self):
            """Send initial bytes, wait for permission, then finish."""
            yield b"first"
            await release.wait()
            yield b"tail"

    def parse(reader):
        """Return after the first chunk without consuming the remaining body."""
        assert reader.read(5) == b"first"
        loop.call_soon_threadsafe(parsed.set)
        return {"main.py": b"x"}

    monkeypatch.setattr(harnesses, "unpack", parse)
    ingest = AsyncMock(return_value="saved")
    monkeypatch.setattr(harnesses, "ingest", ingest)
    services = SimpleNamespace(
        settings=SimpleNamespace(identity=SimpleNamespace(api_key_prefix="key"))
    )
    task = asyncio.create_task(
        harnesses.upload(
            SimpleNamespace(user_id="alice"), None, None, Request(), services, None
        )
    )
    try:
        await asyncio.wait_for(parsed.wait(), 0.2)
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(asyncio.shield(task), 0.05)
        ingest.assert_not_awaited()
        release.set()
        assert await asyncio.wait_for(task, 0.2) == "saved"
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)


async def test_real_tar_reader_accepts_a_split_stream():
    """A valid gzip archive is unpacked when its bytes arrive in pieces."""
    from ge_api.services.harness_workers import source_stream
    from ge_core.harness_package import pack, unpack

    archive = pack({"main.py": b"print('streamed')\n"})

    async def body():
        """Split inside the gzip header and again inside the payload."""
        yield archive[:1]
        yield archive[1:9]
        yield archive[9:]

    files = await source_stream(unpack, body())
    assert files == {"main.py": b"print('streamed')\n"}


async def test_source_stream_progresses_when_default_executor_is_busy():
    """A stalled default worker cannot block an independent source reader."""
    import asyncio
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from ge_api.services.harness_workers import source_stream

    loop = asyncio.get_running_loop()
    original = loop._default_executor
    executor = ThreadPoolExecutor(max_workers=1)
    loop.set_default_executor(executor)
    release = Event()
    started = asyncio.Event()

    def hold_worker():
        """Occupy the default executor until cleanup."""
        loop.call_soon_threadsafe(started.set)
        release.wait(2)

    def parse(reader):
        """Read the independent source body."""
        return reader.read()

    async def body():
        """Deliver one short source chunk."""
        yield b"archive"

    held = loop.run_in_executor(None, hold_worker)
    call = None
    try:
        await asyncio.wait_for(started.wait(), 0.2)
        call = asyncio.create_task(source_stream(parse, body()))
        assert await asyncio.wait_for(asyncio.shield(call), 0.2) == b"archive"
    finally:
        release.set()
        await held
        if call is not None:
            await asyncio.gather(call, return_exceptions=True)
        loop._default_executor = original
        executor.shutdown(wait=True)

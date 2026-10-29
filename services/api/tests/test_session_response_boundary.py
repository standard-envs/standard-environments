"""Database writes finish before any HTTP success reaches the client."""

import asyncio
from dataclasses import dataclass, field
from typing import Any

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.responses import StreamingResponse
from starlette.types import Message

from ge_api.deps import DbSession


@dataclass
class ControlledSession:
    """A request session whose commit can wait or fail at the response boundary."""

    events: list[str] = field(default_factory=list)
    info: dict[str, Any] = field(default_factory=dict)
    commit_started: asyncio.Event = field(default_factory=asyncio.Event)
    allow_commit: asyncio.Event = field(default_factory=asyncio.Event)
    failure: Exception | None = None
    committed: bool = False
    closed: bool = False

    async def __aenter__(self):
        """Open the request's session without overriding its real dependency."""
        return self

    async def __aexit__(self, *_args) -> None:
        """Record when the request releases its session."""
        self.closed = True
        self.events.append("closed")

    async def commit(self) -> None:
        """Wait at the same boundary as a slow database commit."""
        self.events.append("commit_started")
        self.commit_started.set()
        await self.allow_commit.wait()
        if self.failure is not None:
            raise self.failure
        self.committed = True
        self.events.append("committed")

    async def rollback(self) -> None:
        """Discard the attempted write after a route or commit failure."""
        self.info.clear()
        self.events.append("rolled_back")


def _app(session: ControlledSession, *, streaming: bool = False) -> FastAPI:
    """Exercise the production DbSession alias and get_session implementation."""
    app = FastAPI()
    app.state.sessionmaker = lambda: session

    @app.post("/launch", status_code=202)
    async def launch(db: DbSession):
        """Write a queued launch and return either JSON or storage-only chunks."""
        db.info["launch"] = "queued"
        if streaming:

            async def chunks():
                """Stream only after the request has committed and closed."""
                assert session.committed
                assert session.closed
                session.events.append("streamed")
                yield b"queued"

            return StreamingResponse(chunks(), status_code=202)
        return {"status": "queued"}

    @app.post("/refused")
    async def refused(db: DbSession):
        """Refuse a write so dependency cleanup must roll it back."""
        db.info["launch"] = "queued"
        raise HTTPException(409, "launch refused")

    return app


async def _request(app: FastAPI, path: str, messages: list[Message]) -> None:
    """Observe ASGI sends directly instead of waiting for an HTTPX app call to end."""
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [],
        "client": ("test", 123),
        "server": ("test", 80),
    }

    async def receive() -> Message:
        """Provide the launch's empty request body."""
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: Message) -> None:
        """Retain exactly what the client could already have received."""
        messages.append(message)

    await app(scope, receive, send)


@pytest.mark.parametrize("streaming", [False, True])
async def test_success_waits_for_commit_before_sending(streaming: bool) -> None:
    """A delayed commit cannot expose a launch that another request cannot read."""
    session = ControlledSession()
    messages: list[Message] = []
    task = asyncio.create_task(
        _request(_app(session, streaming=streaming), "/launch", messages)
    )
    try:
        await asyncio.wait_for(session.commit_started.wait(), timeout=1)
        assert messages == []
        assert not session.committed
    finally:
        session.allow_commit.set()
        await asyncio.wait_for(task, timeout=1)

    assert session.events[:3] == ["commit_started", "committed", "closed"]
    assert messages[0]["status"] == 202
    assert session.info == {"launch": "queued"}
    if streaming:
        assert session.events[-1] == "streamed"


async def test_commit_failure_sends_error_instead_of_success() -> None:
    """A commit error still has an unsent response available for HTTP 500."""
    session = ControlledSession(failure=RuntimeError("commit failed"))
    session.allow_commit.set()
    messages: list[Message] = []

    with pytest.raises(RuntimeError, match="commit failed"):
        await _request(_app(session), "/launch", messages)

    assert [
        message["status"]
        for message in messages
        if message["type"] == "http.response.start"
    ] == [500]
    assert session.events == ["commit_started", "rolled_back", "closed"]
    assert session.info == {}
    assert not session.committed


async def test_route_failure_rolls_back_without_committing() -> None:
    """A refused launch discards its writes and keeps its original HTTP status."""
    session = ControlledSession()
    messages: list[Message] = []

    await _request(_app(session), "/refused", messages)

    assert messages[0]["status"] == 409
    assert session.events == ["rolled_back", "closed"]
    assert session.info == {}

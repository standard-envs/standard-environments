"""Detached prompt reads close actual GitHub response streams before returning."""

import asyncio
import hashlib

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker
from task_qa_prompt_concurrency_support import saved_prompt_view as saved_prompt_view
from task_qa_prompt_concurrency_support import session as session
from test_prompt_workspaces_api import ORCHESTRATOR, PLUGIN_FILES
from test_repo_imports_api import repo as repo  # noqa: F401
from test_task_qa_api import qa as qa  # noqa: F401
from test_task_qa_runtime_prompt_discovery import (
    active_prompt_turn as active_prompt_turn,
)
from test_task_qa_runtime_prompt_discovery import (
    tool_call,
)

from ge_api import prompt_listing_limits
from ge_api.db.tables.task_qa import TaskQaSession
from ge_api.routers import task_qa as routes
from ge_api.services import task_qa_proposals
from ge_api.services.authoring import MAX_FILE_BYTES
from ge_api.settings import get_api_settings


@pytest.mark.parametrize("consumer", ["runtime", "prompt_bytes"])
@pytest.mark.parametrize("outcome", ["oversize", "cancelled", "normal"])
async def test_runtime_prompt_closes_github_response_stream(
    isolated_engine, api_app, active_prompt_turn, monkeypatch, outcome, consumer
):
    """Size refusal, cancellation and success release the streamed HTTP response."""
    _, session_id, turn_id, principal = active_prompt_turn
    content = PLUGIN_FILES[ORCHESTRATOR]
    sha = hashlib.sha1(
        b"blob %d\0" % len(content) + content, usedforsecurity=False
    ).hexdigest()
    waiting = asyncio.Event()

    class BlobStream(httpx.AsyncByteStream):
        """Expose response closure while retaining the actual GithubApp generator."""

        closed = False

        async def __aiter__(self):
            """Yield a complete, oversized or cancellable HTTP response body."""
            if outcome == "oversize":
                yield b"x" * MAX_FILE_BYTES
                yield b"x"
            else:
                yield content[:1]
                if outcome == "cancelled":
                    waiting.set()
                    await asyncio.Event().wait()
                yield content[1:]

        async def aclose(self):
            """Record deterministic response resource cleanup."""
            self.closed = True

    response_stream = BlobStream()
    github = api_app.state.github_app
    transport = github._client._transport
    original_handler, original_blob = transport.handler, github.blob
    opened = []

    def response(request):
        """Replace only the selected blob response, retaining real GitHub decoding."""
        if request.url.path.endswith(f"/git/blobs/{sha}"):
            return httpx.Response(200, stream=response_stream)
        return original_handler(request)

    def blob(*args, **kwargs):
        """Retain iterators so garbage collection cannot hide delayed closure."""
        iterator = original_blob(*args, **kwargs)
        opened.append(iterator)
        return iterator

    monkeypatch.setattr(transport, "handler", response)
    monkeypatch.setattr(github, "blob", blob)
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    try:
        async with factory() as db:

            async def read_prompt():
                """Exercise either prompt consumer with the same HTTP response."""
                if consumer == "prompt_bytes":
                    row = await db.get_one(TaskQaSession, session_id)
                    data = await task_qa_proposals.prompt_bytes(
                        db,
                        api_app.state.services.storage,
                        principal,
                        github,
                        row,
                        {"path": ORCHESTRATOR},
                    )
                    return {"content": data.decode()}
                return await routes.runtime_tool(
                    session_id,
                    1,
                    tool_call(turn_id, "read_prompt"),
                    db,
                    api_app.state.services,
                    get_api_settings(),
                    github,
                    "private-capability",
                )

            pending = asyncio.create_task(read_prompt())
            try:
                if outcome == "cancelled":
                    await asyncio.wait_for(waiting.wait(), timeout=5)
                    pending.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await pending
                elif outcome == "oversize":
                    with pytest.raises(HTTPException) as error:
                        await pending
                    assert error.value.status_code == 413
                else:
                    result = await pending
                    assert result["content"] == content.decode()
                assert response_stream.closed
                assert prompt_listing_limits._listings_in_flight == {}
            finally:
                if not pending.done():
                    pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
                await db.rollback()
    finally:
        for iterator in opened:
            await iterator.aclose()

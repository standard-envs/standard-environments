"""A tool call lasts only as long as the broker that sent it is listening."""

from __future__ import annotations

import asyncio

import pytest
import sqlalchemy as sa
from fastapi import HTTPException

from ge_api.routers.task_qa import _until_caller_leaves

_MARK = "tool-disconnect-test"
_RUNNING = sa.text(
    "SELECT count(*) FROM pg_stat_activity WHERE state = 'active' "
    "AND pid <> pg_backend_pid() AND query LIKE :mark"
)


def test_the_tool_route_keeps_its_operation_id(api_app) -> None:
    """A generated client names its method after this, so the wrapper must not."""
    path = "/task-qa/runtime/{session_id}/{generation}/tools"
    assert api_app.openapi()["paths"][path]["post"]["operationId"] == "runtimeTool"


class _Request:
    """Stands in for the ASGI request: a disconnect arrives when the test says so."""

    def __init__(self) -> None:
        """The caller is still there."""
        self.gone = asyncio.Event()

    async def receive(self) -> dict[str, str]:
        """Wait for the server's next message."""
        await self.gone.wait()
        return {"type": "http.disconnect"}


async def test_the_answer_comes_back_while_the_caller_stays() -> None:
    """A call that finishes returns what it returned."""

    async def work() -> str:
        """Finish at once."""
        return "answer"

    assert await _until_caller_leaves(_Request(), work()) == "answer"


async def test_a_refusal_is_raised_as_it_was() -> None:
    """Errors keep their status for the broker to report."""

    async def work() -> None:
        """Refuse the call."""
        raise HTTPException(422, "bad arguments")

    with pytest.raises(HTTPException) as raised:
        await _until_caller_leaves(_Request(), work())
    assert raised.value.status_code == 422


async def _running(engine) -> int:
    """How many of this test's queries Postgres is still running."""
    async with engine.connect() as probe:
        return await probe.scalar(_RUNNING, {"mark": f"%{_MARK}%"})


async def test_a_caller_leaving_stops_the_database_query(engine) -> None:
    """Covers AE4: no query keeps running after the caller gives up."""
    request = _Request()
    async with engine.connect() as connection:
        work = connection.execute(sa.text(f"SELECT pg_sleep(30) /* {_MARK} */"))
        call = asyncio.create_task(_until_caller_leaves(request, work))
        for _ in range(200):
            if await _running(engine) == 1:
                break
            await asyncio.sleep(0.05)
        assert await _running(engine) == 1

        request.gone.set()
        with pytest.raises(HTTPException) as raised:
            await call

    assert raised.value.status_code == 499
    for _ in range(200):
        if await _running(engine) == 0:
            break
        await asyncio.sleep(0.05)
    assert await _running(engine) == 0

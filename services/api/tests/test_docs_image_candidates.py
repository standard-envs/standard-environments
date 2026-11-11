"""Bounded published-image lookup behavior."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import sqlalchemy as sa

from ge_api.services.docs_pages import published_media_digests


async def test_published_image_lookup_closes_cursor_after_all_actual_matches():
    """Text mentions do not authorize images and later rows are not decoded."""
    first, second = "a" * 64, "b" * 64
    rows = [
        json.dumps(
            [
                {
                    "id": "text",
                    "type": "paragraph",
                    "content": [{"type": "text", "text": first}],
                },
                {"id": "bad", "type": "image", "props": {"url": None}},
            ]
        ),
        json.dumps(
            [
                {
                    "id": "one",
                    "type": "image",
                    "props": {"url": f"/api/ge/docs/images/{first}"},
                }
            ]
        ),
        json.dumps(
            [
                {
                    "id": "two",
                    "type": "image",
                    "props": {"url": f"/api/ge/docs/images/{second}"},
                }
            ]
        ),
        "not-json",
    ]
    commands = []

    class Batch:
        """Expose one small fetched cursor batch."""

        def scalars(self):
            """Return the scalar view of the batch."""
            return self

        def all(self):
            """Return the candidate rows without changing their order."""
            return rows

    async def execute(statement, params=None):
        """Record declaration and closure around the bounded fetch."""
        del params
        command = str(statement).split()[0]
        commands.append(command)
        if command == "FETCH":
            assert str(statement).startswith("FETCH FORWARD 8 FROM ")
            return Batch()
        return None

    session = SimpleNamespace(execute=AsyncMock(side_effect=execute))
    assert await published_media_digests(session, {first, second}) == {first, second}
    assert commands == ["DECLARE", "FETCH", "CLOSE"]


async def test_published_image_lookup_closes_cursor_when_cancelled():
    """Cancellation cannot leave a database candidate cursor open."""
    entered, closed = asyncio.Event(), asyncio.Event()

    async def execute(statement, params=None):
        """Hold the fetch until cancelled and record the close command."""
        del params
        command = str(statement).split()[0]
        if command == "FETCH":
            entered.set()
            await asyncio.Event().wait()
        elif command == "CLOSE":
            closed.set()
        return None

    session = SimpleNamespace(execute=AsyncMock(side_effect=execute))
    task = asyncio.create_task(published_media_digests(session, {"a" * 64}))
    await asyncio.wait_for(entered.wait(), 5)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert closed.is_set()


async def test_cancelled_lookup_closes_the_postgres_cursor(session, monkeypatch):
    """A cancelled lookup closes its actual cursor and leaves its session usable."""
    entered = asyncio.Event()
    original = session.execute

    async def execute(statement, *args, **kwargs):
        """Pause just before fetching from the already-declared cursor."""
        if str(statement).startswith("FETCH"):
            entered.set()
            await asyncio.Event().wait()
        return await original(statement, *args, **kwargs)

    monkeypatch.setattr(session, "execute", execute)
    task = asyncio.create_task(published_media_digests(session, {"a" * 64}))
    await asyncio.wait_for(entered.wait(), 5)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    result = await original(
        sa.text("SELECT count(*) FROM pg_cursors WHERE name = :name"),
        {"name": "ge_docs_image_candidates"},
    )
    assert result.scalar_one() == 0
    assert (await original(sa.text("SELECT 1"))).scalar_one() == 1

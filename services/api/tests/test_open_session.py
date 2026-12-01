"""Opening a chat queues the benchmark builder only."""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException

from ge_api.routers import task_qa_sessions
from ge_api.services import task_qa


def chat(plugin: str, status: str, error: str | None = None) -> SimpleNamespace:
    """A session row with only the fields open reads."""
    return SimpleNamespace(plugin=plugin, status=status, error=error)


@pytest.fixture
def allowed(monkeypatch: pytest.MonkeyPatch) -> list[object]:
    """The launch check passes, and the test sees each row that reached it."""
    seen: list[object] = []

    async def runtime_allowed(db, row, principal) -> None:
        """Stand in for the launch, credential and owner checks."""
        seen.append(row)

    monkeypatch.setattr(task_qa, "runtime_allowed", runtime_allowed)
    return seen


async def test_an_idle_or_failed_builder_chat_is_queued(allowed: list[object]) -> None:
    """Those two states become queued and a saved error is cleared."""
    for status, error in (("idle", "old"), ("failed", "launch failed")):
        row = chat("benchmark-builder", status, error)
        result = await task_qa.open_session(None, None, row)
        assert result is row
        assert (row.status, row.error) == ("queued", None)
    assert allowed == [
        chat("benchmark-builder", "queued"),
        chat("benchmark-builder", "queued"),
    ]


async def test_a_live_builder_chat_is_left_alone(allowed: list[object]) -> None:
    """Queued, starting and running do not ask the launch check again."""
    for status in ("queued", "starting", "running"):
        row = chat("benchmark-builder", status, "kept")
        await task_qa.open_session(None, None, row)
        assert (row.status, row.error) == (status, "kept")
    assert allowed == []


async def test_task_qa_is_not_started(allowed: list[object]) -> None:
    """Opening is the builder only, and it does not reach the launch check."""
    row = chat("task-qa", "idle", "old")
    with pytest.raises(HTTPException) as caught:
        await task_qa.open_session(None, None, row)
    assert caught.value.status_code == 422
    assert (row.status, row.error) == ("idle", "old")
    assert allowed == []


@pytest.mark.parametrize("status_code", [403, 409])
async def test_a_launch_refusal_does_not_queue(
    monkeypatch: pytest.MonkeyPatch, status_code: int
) -> None:
    """A disabled builder or a missing credential leaves the chat as it was."""

    async def refuse(db, row, principal) -> None:
        """The launch check says no."""
        raise HTTPException(status_code, "refused")

    monkeypatch.setattr(task_qa, "runtime_allowed", refuse)
    row = chat("benchmark-builder", "idle", "old")
    with pytest.raises(HTTPException) as caught:
        await task_qa.open_session(None, None, row)
    assert caught.value.status_code == status_code
    assert (row.status, row.error) == ("idle", "old")


class Lookup:
    """A session lookup that returns one row and records that it was asked."""

    def __init__(self, row: SimpleNamespace | None) -> None:
        """Hold the row `owned_session` will read."""
        self.row = row
        self.asked = False

    async def get(
        self, model: object, key: object, with_for_update: bool = False
    ) -> object:
        """Return the row, the way `AsyncSession.get` does."""
        self.asked = True
        return self.row

    async def scalars(self, query: object) -> list[object]:
        """No turns. Reached only when the owner check lets the row through."""
        return []


@pytest.mark.parametrize("row_owner", ["missing", "someone_else"])
async def test_a_chat_this_principal_does_not_own_is_not_opened(
    monkeypatch: pytest.MonkeyPatch, row_owner: str
) -> None:
    """A missing chat or one owned by someone else is 404, and open does not run."""
    owner = uuid4()
    row = (
        None
        if row_owner == "missing"
        else SimpleNamespace(owner_id=owner, benchmark_id=None, context={})
    )
    db = Lookup(row)
    opened: list[object] = []

    async def record(*args: object) -> None:
        """Remember an open that should not happen."""
        opened.append(args)

    async def allow_context(*args: object, **kwargs: object) -> dict[str, object]:
        """The source check. The owner refusal returns before this."""
        return {}

    monkeypatch.setattr(task_qa, "authorize_context", allow_context)
    monkeypatch.setattr(task_qa_sessions, "open_session", record)
    with pytest.raises(HTTPException) as caught:
        await task_qa_sessions.open_conversation(
            uuid4(), SimpleNamespace(user_id=uuid4()), db
        )
    assert caught.value.status_code == 404
    assert opened == []
    assert db.asked

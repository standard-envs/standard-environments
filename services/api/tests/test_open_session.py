"""Opening a chat queues the benchmark builder only."""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException

from ge_api.routers import task_qa_sessions
from ge_api.services import task_qa


def chat(plugin: str, status: str, error: str | None = None) -> SimpleNamespace:
    """A session row with only the fields open reads and writes."""
    return SimpleNamespace(
        plugin=plugin, status=status, error=error, owner_id="ann", organization_id=None
    )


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


LAB = uuid4()


async def test_opening_files_the_runtime_under_the_organization_read(
    allowed: list[object], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The owner's organization as the gate read it is the one the execution pays."""
    asked: list[str] = []

    async def gate(db: object, *, user_id: str) -> object:
        """The prepaid gate finds credit in the owner's organization."""
        asked.append(user_id)
        return LAB

    monkeypatch.setattr(task_qa, "require_prepaid_launch_balance", gate)
    row = chat("benchmark-builder", "failed", "launch failed")
    await task_qa.open_session(None, None, row)
    assert (row.status, row.organization_id, asked) == ("queued", LAB, ["ann"])


async def test_a_spent_organization_does_not_queue_the_runtime(
    allowed: list[object], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refused gate answers 402 and leaves the chat idle with its organization."""
    from ge_core.ports.meter import CeilingDecision, SpendRefused

    async def refuse(db: object, *, user_id: str) -> object:
        """The owner's organization has no prepaid credit left."""
        raise SpendRefused(CeilingDecision(allowed=False, estimated_usd=0.0))

    monkeypatch.setattr(task_qa, "require_prepaid_launch_balance", refuse)
    row = chat("benchmark-builder", "idle", "old")
    with pytest.raises(HTTPException) as caught:
        await task_qa.open_session(None, None, row)
    assert caught.value.status_code == 402
    assert (row.status, row.error, row.organization_id) == ("idle", "old", None)


def _message_scene(
    monkeypatch: pytest.MonkeyPatch, status: str
) -> tuple[SimpleNamespace, SimpleNamespace]:
    """An owner whose organization has no prepaid credit left, and a session whose
    every other check passes, as (row, db)."""
    from unittest.mock import AsyncMock, MagicMock

    from ge_core.ports.meter import CeilingDecision, SpendRefused

    async def passes(*args: object, **kwargs: object) -> None:
        """Every other check passes."""

    async def refuse(db: object, *, user_id: str) -> object:
        """The owner's organization has no prepaid credit left."""
        raise SpendRefused(CeilingDecision(allowed=False, estimated_usd=0.0))

    async def context(db, principal, benchmark_id, context):  # noqa: ANN001, ANN202
        """The evidence the sender saw is still readable."""
        return context

    monkeypatch.setattr(task_qa, "existing_message", passes)
    monkeypatch.setattr(task_qa, "validate_execution_capacity", passes)
    monkeypatch.setattr(task_qa, "runtime_allowed", passes)
    monkeypatch.setattr(task_qa, "authorize_context", context)
    monkeypatch.setattr(task_qa, "append_event", passes)
    monkeypatch.setattr(task_qa, "require_prepaid_launch_balance", refuse)
    row = chat("benchmark-builder", status)
    row.session_id, row.benchmark_id, row.context, row.context_revision = 1, 2, {}, 1
    db = SimpleNamespace(
        scalar=AsyncMock(return_value=None), add=MagicMock(), flush=AsyncMock()
    )
    return row, db


def _message(revision: int = 1) -> SimpleNamespace:
    """A message sent at evidence *revision*."""
    return SimpleNamespace(
        context_revision=revision, message="hi", request_id=uuid4(), intent=None
    )


@pytest.mark.parametrize(
    ("status", "gated"),
    [
        ("idle", True),
        ("failed", True),
        ("queued", False),
        ("starting", False),
        ("running", False),
    ],
)
async def test_only_a_message_that_starts_the_runtime_is_gated(
    monkeypatch: pytest.MonkeyPatch, status: str, gated: bool
) -> None:
    """A message to a queued or live runtime is accepted work and is never refused."""
    row, db = _message_scene(monkeypatch, status)
    if gated:
        with pytest.raises(HTTPException) as caught:
            await task_qa.submit_message(db, None, row, _message())
        assert caught.value.status_code == 402
        db.add.assert_not_called()
        assert row.status == status
    else:
        await task_qa.submit_message(db, None, row, _message())
        db.add.assert_called_once()


async def test_a_message_refused_anyway_is_refused_before_the_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stale evidence revision answers its own 409 to a spent organization, and the
    session keeps the organization it was last admitted under."""
    row, db = _message_scene(monkeypatch, "idle")
    with pytest.raises(HTTPException) as caught:
        await task_qa.submit_message(db, None, row, _message(revision=2))
    assert caught.value.status_code == 409
    assert row.organization_id is None

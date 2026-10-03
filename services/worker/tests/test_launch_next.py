"""`ge_worker.testing.launch_next` claims only the jobs a test names."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

from ge_worker import testing


def _service():
    """A worker whose runner is ready, recording each row it marks waiting."""
    return SimpleNamespace(
        _runner_ready=AsyncMock(return_value=True),
        _settings=SimpleNamespace(kinds=None),
        _served_environments=lambda: ["local"],
        mark_waiting=AsyncMock(),
    )


async def test_launch_next_claims_only_the_named_jobs(monkeypatch) -> None:
    """The claim is filtered to the named jobs."""
    seen: dict = {}

    async def claim(_session, **kwargs):
        """Record the claim's filters and claim nothing."""
        seen.update(kwargs)

    monkeypatch.setattr(testing.store, "claim", claim)
    monkeypatch.setattr(testing, "bind_all", AsyncMock(return_value={}))
    job_id = uuid4()

    assert await testing.launch_next(_service(), AsyncMock(), job_ids=[job_id]) is None
    assert seen["job_ids"] == [job_id]


async def test_launch_next_binds_and_readies_only_the_named_jobs(monkeypatch) -> None:
    """Setup binds and marks waiting only the named jobs, never another file's rows."""
    own, foreign = uuid4(), uuid4()
    rows = {own: "test-run-own", foreign: "test-run-foreign"}
    bound: dict = {}

    async def bind_all(_service, *, job_ids=None):
        """The active rows, narrowed to `job_ids` as the real query narrows them."""
        bound["job_ids"] = job_ids
        return {j: r for j, r in rows.items() if job_ids is None or j in job_ids}

    monkeypatch.setattr(testing, "bind_all", bind_all)
    monkeypatch.setattr(testing.store, "claim", AsyncMock(return_value=None))
    service = _service()

    await testing.launch_next(service, AsyncMock(), job_ids=[own])

    assert bound["job_ids"] == [own]
    service.mark_waiting.assert_awaited_once_with(own, "test-run-own")

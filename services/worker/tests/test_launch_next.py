"""`ge_worker.testing.launch_next` claims only the jobs a test names."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

from ge_worker import testing


async def test_launch_next_claims_only_the_named_jobs(monkeypatch) -> None:
    """PR 638 review: the live acceptance test claimed whatever job was oldest, so
    another file's pending row on the shared worker database was launched instead."""
    seen: dict = {}

    async def claim(_session, **kwargs):
        """Record the claim's filters and claim nothing."""
        seen.update(kwargs)

    monkeypatch.setattr(testing.store, "claim", claim)
    monkeypatch.setattr(testing, "bind_all", AsyncMock(return_value={}))
    service = SimpleNamespace(
        _runner_ready=AsyncMock(return_value=True),
        _settings=SimpleNamespace(kinds=None),
        _served_environments=lambda: ["local"],
    )
    job_id = uuid4()

    assert await testing.launch_next(service, AsyncMock(), job_ids=[job_id]) is None
    assert seen["job_ids"] == [job_id]

"""A grader-only regrade is ingested under its source agent job's own-key identity."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

from ge_core.models.credential import CredentialProvider
from ge_worker.service import _agent_route, _route_model_identity

# The shape production stores for a Gradiated own-key route (job b9bc9d17, 2026-12-19).
_SOURCE_ROUTE = SimpleNamespace(
    model="gradiated/z-ai/glm-5.3-flash",
    provider=CredentialProvider.GRADIATED,
    upstream_model="openai/z-ai/glm-5.3-flash",
)


async def test_a_regrade_takes_its_source_agent_jobs_own_key_identity() -> None:
    """A regrade runs on no route, so ingest names it as the agent job that ran."""
    source_id = uuid4()
    regrade = SimpleNamespace(gateway_route=None, source_agent_job_id=source_id)
    session = SimpleNamespace(
        get=AsyncMock(return_value=SimpleNamespace(gateway_route=_SOURCE_ROUTE))
    )

    route = await _agent_route(session, regrade)  # type: ignore[arg-type]

    assert _route_model_identity(route) == (
        "gradiated/z-ai/glm-5.3-flash",
        "gradiated",
    )
    assert session.get.await_args.args[1] == source_id


async def test_a_job_with_its_own_route_reads_no_other_job() -> None:
    """An agent job's own route wins and no source job is read."""
    own = SimpleNamespace(gateway_route=_SOURCE_ROUTE, source_agent_job_id=uuid4())
    session = SimpleNamespace(get=AsyncMock())

    assert await _agent_route(session, own) is _SOURCE_ROUTE  # type: ignore[arg-type]
    session.get.assert_not_awaited()

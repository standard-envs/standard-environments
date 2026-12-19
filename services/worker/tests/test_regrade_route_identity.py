"""A grader-only regrade is ingested under its source agent job's own-key identity."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

from ge_api.services.results import _agent_gateway_usage, _gateway_meters_agent_cost
from ge_cli_core.models.model_shapes import SELF_HOSTED_MODEL_PREFIX
from ge_core.models.credential import CredentialProvider
from ge_core.ports.gateway_route import GatewayUsage
from ge_worker.service import _agent_model_identity

# The shape production stores for a Gradiated own-key route (job b9bc9d17, 2026-12-19).
_SOURCE_ROUTE = SimpleNamespace(
    model="gradiated/z-ai/glm-5.3-flash",
    provider=CredentialProvider.GRADIATED,
    upstream_model="openai/z-ai/glm-5.3-flash",
)
# A self-hosted judge's route on a regrade job: no provider, no upstream model.
_JUDGE_ROUTE = SimpleNamespace(model="judge-alias", provider=None, upstream_model=None)
_GRADIATED = ("gradiated/z-ai/glm-5.3-flash", "gradiated")


def _source_lookup() -> SimpleNamespace:
    """A session whose job lookup answers the source agent job and its route."""
    return SimpleNamespace(
        get=AsyncMock(return_value=SimpleNamespace(gateway_route=_SOURCE_ROUTE))
    )


async def test_a_routeless_regrade_takes_its_source_agent_jobs_identity() -> None:
    """A regrade runs the grader alone, so ingest names it as the agent job that ran."""
    source_id = uuid4()
    regrade = SimpleNamespace(gateway_route=None, source_agent_job_id=source_id)
    session = _source_lookup()

    assert await _agent_model_identity(session, regrade) == _GRADIATED  # type: ignore[arg-type]
    assert session.get.await_args.args[1] == source_id


async def test_a_regrade_with_a_judge_route_still_takes_the_source_identity() -> None:
    """The regrade's own route is its judge's, never the agent's."""
    regrade = SimpleNamespace(gateway_route=_JUDGE_ROUTE, source_agent_job_id=uuid4())

    identity = await _agent_model_identity(_source_lookup(), regrade)  # type: ignore[arg-type]

    assert identity == _GRADIATED


async def test_an_agent_job_reads_its_own_route_and_no_other_job() -> None:
    """An agent job is named by its own route."""
    own = SimpleNamespace(gateway_route=_SOURCE_ROUTE, source_agent_job_id=None)
    session = SimpleNamespace(get=AsyncMock())

    assert await _agent_model_identity(session, own) == _GRADIATED  # type: ignore[arg-type]
    session.get.assert_not_awaited()


def test_a_self_hosted_regrade_keeps_harbors_cost_not_its_judges_key() -> None:
    """Naming a regrade by its self-hosted source must not swap its cost for the
    regrade job's gateway reading, which is the judge's or none."""
    assert _gateway_meters_agent_cost(
        SELF_HOSTED_MODEL_PREFIX, None, grading_only=False
    )
    assert not _gateway_meters_agent_cost(
        SELF_HOSTED_MODEL_PREFIX, None, grading_only=True
    )


def test_a_regrades_judge_reading_never_fills_the_agents_cost_or_tokens() -> None:
    """A regrade's gateway reading is its judge's, so it fills no agent counters."""
    judge = GatewayUsage(
        requests=3,
        prompt_tokens=900,
        completion_tokens=40,
        spend_usd=0.01,
        failed_requests=0,
        providers=(),
    )

    assert _agent_gateway_usage(judge, None, grading_only=False) is judge
    assert _agent_gateway_usage(judge, None, grading_only=True) is None

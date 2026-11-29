"""Admission of a self-hosted model and judge: a rejected or unknown build, the copied
budget and the certificate, at submission, regrade, retry and route admission."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import sqlalchemy as sa
import test_self_hosted_run_api as run_api
from test_self_hosted_run_api import _connected_endpoint, _launch

from ge_api.db.tables import EndpointModel, JobSubmission
from ge_api.testing import as_user
from ge_core.ports.runner import RunStatus

# The run API module's fixtures, re-exposed so the moved tests see them unchanged.
task = run_api.task
wired = run_api.wired


async def test_a_launch_is_refused_on_a_model_whose_stated_build_was_rejected(
    client: httpx.AsyncClient, session, task, api_app
) -> None:
    """The server stated a build outside the vocabulary: the owner's declaration does
    not stand in for it, so the launch is refused as an unknown build."""
    endpoint = await _connected_endpoint(client, api_app)
    alias = endpoint["models"][0]["gateway_alias"]
    await session.execute(
        sa.update(EndpointModel)
        .where(EndpointModel.gateway_alias == alias)
        .values(
            model_format="gguf",
            quantization=None,
            declared_quantization="Q4_K_M",
            quantization_unrecognized=True,
        )
    )
    await session.commit()

    refused = await _launch(client, task, alias)

    assert refused.status_code == 409, refused.text
    assert "quantization is unknown" in refused.text


async def _mark_judge(session, judge_alias: str, **values: Any) -> None:
    """Certify the judge alias and apply `values` to its model row."""
    await session.execute(
        sa.update(EndpointModel)
        .where(EndpointModel.gateway_alias == judge_alias)
        .values(judge_certified_at=datetime.now(UTC), **values)
    )
    await session.commit()


async def _launch_with_judge(client, task, alias: str, judge_alias: str):
    """Submit one goose job on `alias`, graded by the self-hosted `judge_alias`."""
    return await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [{"harness": "goose", "provider_model_id": alias}],
            "gateway": "litellm",
            "env": {"REWARDKIT_JUDGE": f"openai/{judge_alias}"},
        },
        headers=as_user("dev-contributor"),
    )


async def _agent_and_judge_aliases(client, api_app) -> tuple[str, str]:
    """The connected endpoint's qwen alias (agent) and gemma alias (judge)."""
    endpoint = await _connected_endpoint(client, api_app)
    models = endpoint["models"]
    alias = next(m["gateway_alias"] for m in models if m["model_id"].startswith("qwen"))
    judge = next(m["gateway_alias"] for m in models if m["model_id"] == "gemma-4-2b")
    return alias, judge


async def test_a_launch_is_refused_on_a_judge_marked_over_the_copied_budget(
    client: httpx.AsyncClient, session, task, api_app
) -> None:
    """A judge's settings are copied like a model's, so a mark on the judge refuses
    the launch, and clearing the mark admits it again."""
    alias, judge = await _agent_and_judge_aliases(client, api_app)
    await _mark_judge(session, judge, copied_over_budget=True)

    refused = await _launch_with_judge(client, task, alias, judge)
    assert refused.status_code == 409, refused.text
    assert "32,768-byte copied budget" in refused.text

    await _mark_judge(session, judge, copied_over_budget=False)
    assert (await _launch_with_judge(client, task, alias, judge)).status_code == 202


async def test_a_regrade_onto_a_judge_marked_over_the_copied_budget_is_refused(
    client: httpx.AsyncClient, session, task, api_app, wired
) -> None:
    """The judge-only route copies the judge's load settings; a mark on the judge
    refuses the switch instead of freezing the cleared, empty settings."""
    from ge_api.services.endpoints import OVER_COPIED_BUDGET_REFUSAL
    from ge_api.services.jobs import JobSubmissionRefused, _regrade_judge_route

    _, judge = await _agent_and_judge_aliases(client, api_app)
    await _mark_judge(session, judge, copied_over_budget=True)

    with pytest.raises(JobSubmissionRefused) as refused:
        await _regrade_judge_route(
            session,
            None,
            wired,
            uuid4(),
            user_id="dev-contributor",
            judge_selector=f"openai/{judge}",
            may_spend_owner_keys=False,
        )

    assert str(refused.value) == OVER_COPIED_BUDGET_REFUSAL


async def test_a_retry_is_refused_once_its_judge_passes_the_copied_budget(
    client: httpx.AsyncClient, session, task, api_app
) -> None:
    """A run graded by a judge that was in budget at launch is not retried once a
    probe marks that judge over it, as with the agent model."""
    alias, judge = await _agent_and_judge_aliases(client, api_app)
    await _mark_judge(session, judge)
    created = await _launch_with_judge(client, task, alias, judge)
    assert created.status_code == 202, created.text
    source = await session.get(JobSubmission, UUID(created.json()["job_id"]))
    assert source is not None
    source.status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    source.finished_at = datetime.now(UTC)
    await _mark_judge(session, judge, copied_over_budget=True)

    refused = await client.post(
        f"/jobs/{source.job_id}/retry-agent", headers=as_user("dev-contributor")
    )

    assert refused.status_code == 409, refused.text
    assert "32,768-byte copied budget" in refused.text


async def test_route_admission_refuses_a_judge_marked_over_the_copied_budget(
    client: httpx.AsyncClient, session, task, api_app
) -> None:
    """The one admission check every caller shares (retry, regrade, the worker's
    Studio admission) refuses a marked judge beside an in-budget model."""
    from ge_api.services.endpoints import (
        OVER_COPIED_BUDGET_REFUSAL,
        self_hosted_route_refusal,
    )

    alias, judge = await _agent_and_judge_aliases(client, api_app)
    await _mark_judge(session, judge)
    assert (
        await self_hosted_route_refusal(
            session, user_id="dev-contributor", model=alias, judge_model=judge
        )
        is None
    )
    await _mark_judge(session, judge, copied_over_budget=True)

    refusal = await self_hosted_route_refusal(
        session, user_id="dev-contributor", model=alias, judge_model=judge
    )

    assert refusal == OVER_COPIED_BUDGET_REFUSAL


async def test_a_launch_is_refused_on_a_judge_whose_build_is_unknown(
    client: httpx.AsyncClient, session, task, api_app
) -> None:
    """A GGUF judge with no known build would grade on an unpinned one, so a launch
    naming it is refused even when its certificate was proven earlier."""
    alias, judge = await _agent_and_judge_aliases(client, api_app)
    await _mark_judge(session, judge, model_format="gguf", quantization=None)

    refused = await _launch_with_judge(client, task, alias, judge)

    assert refused.status_code == 409, refused.text
    assert "judge quantization is unknown" in refused.text


async def test_a_regrade_onto_a_judge_whose_build_is_unknown_is_refused(
    client: httpx.AsyncClient, session, task, api_app, wired
) -> None:
    """The judge-only route would freeze no build for the judge it names."""
    from ge_api.services.jobs import JobSubmissionRefused, _regrade_judge_route

    _, judge = await _agent_and_judge_aliases(client, api_app)
    await _mark_judge(session, judge, model_format="gguf", quantization=None)

    with pytest.raises(JobSubmissionRefused, match="judge quantization is unknown"):
        await _regrade_judge_route(
            session,
            None,
            wired,
            uuid4(),
            user_id="dev-contributor",
            judge_selector=f"openai/{judge}",
            may_spend_owner_keys=False,
        )


async def test_a_launch_is_refused_on_a_marked_model_whose_format_is_unknown(
    client: httpx.AsyncClient, session, task, api_app
) -> None:
    """Neither the format nor the id says GGUF, but the server stated a build that
    was rejected: the run would record no build, so the launch is refused."""
    endpoint = await _connected_endpoint(client, api_app)
    alias = endpoint["models"][0]["gateway_alias"]
    await session.execute(
        sa.update(EndpointModel)
        .where(EndpointModel.gateway_alias == alias)
        .values(model_format=None, quantization=None, quantization_unrecognized=True)
    )
    await session.commit()

    refused = await _launch(client, task, alias)

    assert refused.status_code == 409, refused.text
    assert "quantization is unknown" in refused.text


async def test_an_uncertified_judge_with_a_rejected_build_gets_one_refusal(
    client: httpx.AsyncClient, session, task, api_app
) -> None:
    """Submission and route admission judge a self-hosted judge by one decision, so an
    uncertified judge whose build is unknown is refused the same way by both."""
    from ge_api.services.endpoints import self_hosted_route_refusal

    alias, judge = await _agent_and_judge_aliases(client, api_app)
    await _mark_judge(
        session, judge, model_format="gguf", quantization_unrecognized=True
    )
    await session.execute(
        sa.update(EndpointModel)
        .where(EndpointModel.gateway_alias == judge)
        .values(judge_certified_at=None)
    )
    await session.commit()

    submitted = await _launch_with_judge(client, task, alias, judge)
    admitted = await self_hosted_route_refusal(
        session, user_id="dev-contributor", model=alias, judge_model=judge
    )

    assert submitted.status_code == 409, submitted.text
    assert admitted is not None
    assert submitted.json()["detail"] == admitted
    assert "declare it" in admitted

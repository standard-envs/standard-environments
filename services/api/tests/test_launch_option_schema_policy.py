"""Job and run-group requests enforce the same launch-option routing policy."""

from uuid import uuid4

import pytest
from pydantic import ValidationError

from ge_api.schemas import JobSubmitRequest, RunGroupLaunchRequest


@pytest.mark.parametrize("schema", [JobSubmitRequest, RunGroupLaunchRequest])
@pytest.mark.parametrize(
    ("changes", "accepted"),
    [
        ({"gateway": "litellm"}, True),
        ({"gateway": "litellm", "model_effort": "high"}, False),
        ({"gateway": "litellm", "agent_options": {"max_turns": 5}}, False),
        ({"agents": ["codex", "terminus-2"]}, False),
        ({"models": ["openrouter/a", "openrouter/b"]}, False),
        ({"agent_options": {"max_turns": 5}}, True),
        (
            {
                "agents": [],
                "targets": [{"harness": "codex", "provider_model_id": "gpt-5"}],
            },
            True,
        ),
    ],
)
def test_launch_option_route_policy_matches_between_request_kinds(
    schema, changes, accepted
):
    """Route, fanout, and exact-target admission stay aligned for both APIs."""
    body = {
        "agents": ["codex"],
        "agent_options": {"reasoning_effort": "high"},
        "sandbox": {"provider": "docker"},
        **changes,
    }
    if schema is JobSubmitRequest:
        body["task_id"] = uuid4()
    if accepted:
        schema.model_validate(body)
    else:
        with pytest.raises(ValidationError, match="launch options apply"):
            schema.model_validate(body)


@pytest.mark.parametrize("schema", [JobSubmitRequest, RunGroupLaunchRequest])
def test_gateway_schema_follows_registered_option_names(schema, monkeypatch):
    """The shared registry controls both schema admission and option publication."""
    from ge_core.harbor.launch_options import GATEWAY_OPTION_PROVIDERS

    monkeypatch.setitem(GATEWAY_OPTION_PROVIDERS, "new_effort", ("openrouter",))
    body = {
        "agents": ["codex"],
        "gateway": "litellm",
        "agent_options": {"new_effort": "high"},
        "sandbox": {"provider": "docker"},
    }
    if schema is JobSubmitRequest:
        body["task_id"] = uuid4()
    schema.model_validate(body)


def test_job_submit_request_accepts_team_agent_and_team_config() -> None:
    """`JobSubmitRequest` admits `team-agent` options and `team` sizing without caps."""
    req = JobSubmitRequest.model_validate(
        {
            "task_id": uuid4(),
            "agents": ["team-agent"],
            "gateway": "litellm",
            "models": ["openrouter/inclusionai/ling-3.0-flash-fin:free"],
            "agent_options": {"harness": "codex", "orchestration": "fixed"},
            "team": {
                "n_agents": 16,
                "budget_usd": 0.10,
                "agent_budget_usd": 0.25,
                "hub_cpus": 64,
                "hub_memory_mb": 262144,
            },
            "sandbox": {"provider": "gcpbatch"},
        }
    )
    assert req.team is not None
    assert req.team.n_agents == 16
    assert req.team.budget_usd == 0.10
    assert req.team.agent_budget_usd == 0.25
    assert req.team.hub_cpus == 64
    assert req.team.hub_memory_mb == 262144


def test_job_submit_request_rejects_invalid_team_config() -> None:
    """`team` requires `team-agent` and valid positive bounds."""
    with pytest.raises(ValidationError, match="team"):
        JobSubmitRequest.model_validate(
            {
                "task_id": uuid4(),
                "agents": ["codex"],
                "team": {"n_agents": 2},
            }
        )
    for bad_team in (
        {"n_agents": 0},
        {"budget_usd": 0},
        {"agent_budget_usd": -1},
        {"hub_cpus": 0},
        {"hub_memory_mb": 256},
    ):
        with pytest.raises(ValidationError):
            JobSubmitRequest.model_validate(
                {
                    "task_id": uuid4(),
                    "agents": ["team-agent"],
                    "team": bad_team,
                }
            )
    with pytest.raises(
        ValidationError, match="gateway routes accept registered options only"
    ):
        RunGroupLaunchRequest.model_validate(
            {
                "agents": ["team-agent"],
                "models": ["openrouter/openai/gpt-5.4"],
                "gateway": "litellm",
                "agent_options": {"harness": "codex"},
                "sandbox": {"provider": "gcpbatch"},
            }
        )

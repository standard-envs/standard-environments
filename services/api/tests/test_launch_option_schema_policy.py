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

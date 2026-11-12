"""The IAM reader over the project's recorded policy: every binding back, a refusal as the API's own message."""

import json

import httpx
import pytest
from at_support import DATA
from step_world import step_module

iam = step_module("graph.alert_triage.monitoring.iam")

# Recorded from the live policy in #1706: tests read its bindings' shape, not today's
# members, so a new developers row needs no re-recording.
POLICY = json.loads((DATA / "iam/project-policy.json").read_text())


def _client(handler):  # noqa: ANN001, ANN202
    """A reader for project `proj` answering through `handler`."""
    return iam.IamClient(
        "proj", token=lambda: "tok", base_url="https://iam.test", transport=httpx.MockTransport(handler)
    )


def test_bindings_asks_for_policy_version_3_and_returns_every_binding() -> None:
    """Version 3 is the one that returns conditional bindings."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Answer with the recorded policy."""
        seen.append(request)
        return httpx.Response(200, json=POLICY)

    client = _client(handler)
    bindings = client.bindings()
    client.close()

    assert len(bindings) == len(POLICY["bindings"]) == 36
    [request] = seen
    assert request.url.path == "/v3/projects/proj:getIamPolicy"
    assert json.loads(request.content) == {"options": {"requestedPolicyVersion": 3}}
    assert request.headers["authorization"] == "Bearer tok"


def test_a_refusal_raises_the_apis_own_message() -> None:
    """A reader without the role hears exactly what Resource Manager said."""
    refused = {
        "error": {
            "code": 403,
            "message": "The caller does not have permission",
            "status": "PERMISSION_DENIED",
        }
    }
    client = _client(lambda request: httpx.Response(403, json=refused))
    with pytest.raises(iam.IamError, match="does not have permission"):
        client.bindings()

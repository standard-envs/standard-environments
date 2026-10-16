"""Retained evidence pagination, nested provenance and malformed-input behavior."""

import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from ge_api.services.task_qa_tools import QaTools


@pytest.fixture
def evidence(monkeypatch):
    """Use the production tool projection with a controlled retained artifact."""
    turn = SimpleNamespace(evidence=[])
    tools = QaTools(None, None, None, turn, None)

    async def resolve(args):
        """Isolate pagination; retained_tools exercises real artifact authorization."""
        return object()

    monkeypatch.setattr(tools, "_trial", resolve)
    return tools


@pytest.mark.parametrize("raw", [b"{bad", b"[]", b'{"steps":[null]}', b"\xff"])
async def test_malformed_trajectory_is_unavailable_not_a_score(
    evidence, monkeypatch, raw
):
    """Bad retained data stays explicit and cannot become a successful empty trace."""
    monkeypatch.setattr("ge_api.services.task_qa_tools._download", lambda *args: raw)
    result = await evidence.trial_file(
        {"trial_id": str(uuid4()), "path": "steps/review/agent/trajectory.json"}
    )
    assert "unavailable" in result
    assert "steps" not in result
    assert result["source"]["basis"] == "retrieved"
    assert result["source"]["bytes"] == len(raw)


async def test_nested_trace_pages_preserve_session_step_and_content(
    evidence, monkeypatch
):
    """An oversized child step remains readable without losing its locator."""
    raw = json.dumps(
        {
            "session_id": "child-session",
            "steps": [
                {"step_id": 8, "source": "agent", "message": "x" * 50000},
                {"step_id": 9, "source": "agent", "message": "finished"},
            ],
        }
    ).encode()
    monkeypatch.setattr("ge_api.services.task_qa_tools._download", lambda *args: raw)
    args = {
        "trial_id": str(uuid4()),
        "path": "steps/review/agent/child/trajectory.json",
    }
    first = await evidence.trial_file(args)
    assert first["source"]["session_id"] == "child-session"
    assert first["source"]["step_ids"] == [8]
    assert first["steps"][0]["truncated"] is True
    assert first["next_offset"] == 1
    second = await evidence.trial_file({**args, "offset": first["next_offset"]})
    assert second["steps"][0]["step_id"] == 9
    assert second["next_offset"] is None
    full = await evidence.trial_file({**args, "step_index": 0, "text_offset": 48000})
    assert full["content"].endswith('"}')
    assert full["next_offset"] is None
    assert full["source"]["digest"] == first["source"]["digest"]
    assert full["source"]["path"] == args["path"]


@pytest.fixture
async def retained_tools(client, session, users, tmp_path, api_app):
    """Use a shipped Harbor tree and real trial rows, with no local source files."""
    from test_plugin_inputs import _batch_trial, _reads
    from test_trial_artifacts_api import RUNNER

    from ge_core.ports.identity import Principal, Role

    trial, job, lane_outputs = await _batch_trial(
        session, tmp_path, submitted_by=RUNNER
    )
    turn = SimpleNamespace(context={"job_ids": [str(job.job_id)]}, evidence=[])
    tools = QaTools(
        session,
        Principal(user_id=RUNNER, role=Role.CONTRIBUTOR),
        None,
        turn,
        _reads(api_app, lane_outputs),
    )
    return tools, trial


async def test_trial_evidence_projection_does_not_invoke_http_router(
    retained_tools, client, monkeypatch
):
    """The tool shares the authorized detail projection without invoking a route."""
    from test_trial_artifacts_api import RUNNER

    from ge_api.testing import as_user

    tools, trial = retained_tools
    response = await client.get(f"/trials/{trial.trial_id}", headers=as_user(RUNNER))
    assert response.status_code == 200, response.text

    async def forbidden_router(*args, **kwargs):
        """Service code cannot depend on HTTP endpoint invocation."""
        raise AssertionError("evidence service invoked the HTTP router")

    monkeypatch.setattr("ge_api.routers.trials.get_trial", forbidden_router)
    result = await tools.trials({})
    assert [item.model_dump(mode="json") for item in result["items"]] == [
        response.json()
    ]
    assert result["next_offset"] is None


async def test_selected_trial_reads_shipped_retained_file(retained_tools):
    """Real resolution serves the selected trial's scrubbed bytes and provenance."""
    from test_trial_artifacts_api import AGENT, LEAKED

    tools, trial = retained_tools
    path = f"{trial.trial_name}/agent/{AGENT}.txt"
    result = await tools.trial_file({"trial_id": str(trial.trial_id), "path": path})
    assert "thinking about the task" in result["content"]
    assert "done" in result["content"]
    assert LEAKED not in result["content"]
    assert result["source"]["trial_id"] == str(trial.trial_id)
    assert result["source"]["path"] == path
    assert result["source"]["digest"].startswith("sha256:")
    assert tools.turn.evidence == [result["source"]]


@pytest.mark.parametrize("method", ["trial_files", "trial_file"])
async def test_unselected_trial_is_refused_before_artifact_read(retained_tools, method):
    """A real readable trial remains unavailable outside this turn's selection."""
    from fastapi import HTTPException

    tools, trial = retained_tools
    tools.turn.context = {"job_ids": [str(uuid4())]}
    with pytest.raises(HTTPException) as raised:
        await getattr(tools, method)(
            {
                "trial_id": str(trial.trial_id),
                "path": f"{trial.trial_name}/agent/trajectory.json",
            }
        )
    assert raised.value.status_code == 404
    assert "outside this turn's selection" in raised.value.detail
    assert tools.turn.evidence == []


async def test_selected_private_trial_still_requires_principal_access(retained_tools):
    """Selection does not override retained-artifact authorization for another user."""
    from fastapi import HTTPException
    from test_trial_artifacts_api import STRANGER

    from ge_core.ports.identity import Principal, Role

    tools, trial = retained_tools
    tools.principal = Principal(user_id=STRANGER, role=Role.CONTRIBUTOR)
    with pytest.raises(HTTPException) as raised:
        await tools.trial_file(
            {
                "trial_id": str(trial.trial_id),
                "path": f"{trial.trial_name}/agent/trajectory.json",
            }
        )
    assert raised.value.status_code == 404
    assert "retained artifacts are unavailable" in raised.value.detail
    assert tools.turn.evidence == []


async def test_trial_outcomes_retain_citable_projection_evidence(retained_tools):
    """Outcome-only answers keep exact projection identity without reading a file."""
    from ge_api.services.task_qa import digest

    tools, trial = retained_tools
    result = await tools.trials({})
    source = result["sources"][0]
    assert source["trial_id"] == str(trial.trial_id)
    assert source["job_id"] == str(trial.job_id)
    assert source["url"] == f"/trials/{trial.trial_id}"
    projected = result["items"][0].model_dump(mode="json")
    assert source["digest"] == digest(json.dumps(projected, sort_keys=True).encode())
    assert tools.turn.evidence == [source]


async def test_implicit_trial_listing_omits_private_siblings(retained_tools, session):
    """Legacy scopes list visible siblings without attempting forbidden reads."""
    from fastapi import HTTPException

    from ge_api.db.tables import Trial
    from ge_core.models.market import CredentialSource
    from ge_core.ports.identity import Principal, Role

    tools, visible = retained_tools
    owner = tools.principal
    hidden = Trial(
        trial_id=uuid4(),
        job_id=visible.job_id,
        trial_name="private-sibling",
        task_id=visible.task_id,
        task_name=visible.task_name,
        task_digest=visible.task_digest,
        agent_name="codex",
        model_name="hidden-model",
        submitted_by=owner.user_id,
        owner_only=True,
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload={},
    )
    session.add(hidden)
    await session.commit()
    tools.principal = Principal(user_id="dev-admin", role=Role.ADMIN)
    listed = await tools.trials({})
    assert {row.trial_id for row in listed["items"]} == {visible.trial_id}
    tools.turn.context["trial_ids"] = [str(hidden.trial_id)]
    with pytest.raises(HTTPException) as error:
        await tools.trial_file(
            {"trial_id": str(hidden.trial_id), "path": "agent/trajectory.json"}
        )
    assert error.value.status_code == 404
    tools.turn.context.pop("trial_ids")
    tools.principal = owner
    owned = await tools.trials({})
    assert {row.trial_id for row in owned["items"]} == {
        visible.trial_id,
        hidden.trial_id,
    }

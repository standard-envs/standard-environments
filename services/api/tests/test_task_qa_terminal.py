"""Restored terminal reasons and proposal scopes survive later conversation changes."""

from uuid import uuid4

import pytest
import sqlalchemy as sa
from test_plugin_runs_api import ADMIN
from test_task_qa_api import candidate, message, runtime  # noqa: F401
from test_task_qa_api import qa as qa

from ge_api.db.tables.task_qa import TaskQaEvent
from ge_api.testing import as_user


@pytest.mark.parametrize("structured", [False, True])
async def test_failed_reason_survives_history_export_and_feedback(
    client, session, qa, structured
):
    """A reconnect keeps a safe actionable reason alongside the partial answer."""
    row, _ = qa
    turn, _ = await message(client, row)
    path, headers = await runtime(session, row)
    assert (await client.post(path + "/next", headers=headers)).status_code == 200
    assert (
        await client.post(
            path + "/events",
            headers=headers,
            json={
                "event_id": str(uuid4()),
                "turn_id": turn["turn_id"],
                "kind": "text",
                "payload": {"text": "Partial answer."},
            },
        )
    ).status_code == 200
    secret = "sk-proj-" + "A1b2C3d4E5f6G7h8" * 4
    reason = f"Provider rejected the request; reconnect your account. key={secret}"
    error = (
        {
            "message": reason,
            "code": "auth_failed",
            "metadata": {"api_key": "opaque-provider-credential"},
        }
        if structured
        else reason
    )
    event_id = uuid4()
    failed = await client.post(
        path + "/events",
        headers=headers,
        json={
            "event_id": str(event_id),
            "turn_id": turn["turn_id"],
            "kind": "failed",
            "payload": {"error": error},
        },
    )
    assert failed.status_code == 200, failed.text
    base = f"/task-qa/sessions/{row['session_id']}"
    restored = (await client.get(base, headers=as_user(ADMIN))).json()["turns"][0]
    assert "reconnect your account" in restored["error"]
    assert secret not in restored["error"]
    assert "opaque-provider-credential" not in restored["error"]
    assert restored["answer"] == "Partial answer."
    exported = (await client.get(base + "/export", headers=as_user(ADMIN))).json()
    assert exported["conversation"]["turns"][0]["error"] == restored["error"]
    feedback = await client.put(
        base + f"/turns/{turn['turn_id']}/feedback",
        headers=as_user(ADMIN),
        json={"value": "negative"},
    )
    assert feedback.json()["error"] == restored["error"]
    saved = await session.scalar(
        sa.select(TaskQaEvent).where(TaskQaEvent.event_id == event_id)
    )
    assert saved.payload["error"] == restored["error"]
    next_turn, _ = await message(client, row)
    assert next_turn["error"] is None

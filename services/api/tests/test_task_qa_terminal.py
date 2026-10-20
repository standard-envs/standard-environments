"""Restored terminal reasons and proposal scopes survive later conversation changes."""

from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from test_plugin_runs_api import ADMIN
from test_task_qa_api import candidate, message, runtime  # noqa: F401
from test_task_qa_api import qa as qa
from test_task_tree_api import _published_task

from ge_api.db.tables.task_qa import TaskQaEvent, TaskQaProposal
from ge_api.testing import as_user
from ge_core.models.task import TaskVisibility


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


@pytest.mark.parametrize("bounded_discovery", [False, True])
async def test_approved_experiment_uses_proposing_turn_after_selection_changes(
    client, session, qa, bundle_storage, tmp_path, monkeypatch, bounded_discovery
):
    """A proposal keeps its original task scope when later chat selection moves on."""
    from ge_api.services.authoring import _stored_harbor_digest

    row, context = qa
    route = await candidate(client, session, qa)
    assert (
        await client.post(route + "/approve", headers=as_user(ADMIN))
    ).status_code == 200
    proposal = await session.get(TaskQaProposal, UUID(route.rsplit("/", 1)[1]))
    path, headers = await runtime(session, row)
    assert (
        await client.post(
            path + "/events",
            headers=headers,
            json={
                "event_id": str(uuid4()),
                "turn_id": str(proposal.turn_id),
                "kind": "completed",
                "payload": {},
            },
        )
    ).status_code == 200
    other = await _published_task(
        session,
        bundle_storage,
        tmp_path,
        contributor_id=ADMIN,
        visibility=TaskVisibility.PRIVATE,
        name="different-scope",
    )
    (tmp_path / "different-scope" / "instruction.md").write_text("A different task.\n")
    stored = await bundle_storage.put_dir_layered(tmp_path / "different-scope")
    other.archive_digest = stored.digest
    other.digest = await _stored_harbor_digest(bundle_storage, other.archive_digest)
    await session.commit()
    changed = await client.put(
        f"/task-qa/sessions/{row['session_id']}/context",
        headers=as_user(ADMIN),
        json={
            "expected_revision": row["context_revision"],
            "context": {
                "task_ids": [str(other.task_id)],
                "editable_paths": [f"{other.task_id}/instruction.md"],
            },
        },
    )
    assert changed.status_code == 200, changed.text
    reads = []
    if bounded_discovery:
        from test_prompt_discovery import _task_configs

        from ge_api import prompt_listing_limits
        from ge_api.db.tables import DraftRevision, Task, TaskDraft

        original = bundle_storage.get_prefix
        task = await session.get_one(Task, UUID(context["task_ids"][0]))
        revision_digest = await session.scalar(
            sa.select(DraftRevision.manifest_digest)
            .join(TaskDraft, TaskDraft.current_revision_id == DraftRevision.revision_id)
            .where(TaskDraft.base_task_id == task.task_id)
        )
        assert task.archive_digest is not None and revision_digest is not None
        manifests = {task.archive_digest, revision_digest}
        configs = await _task_configs(bundle_storage, [task.archive_digest])
        allowance = (
            sum([len(await original(key, 16 * 1024 * 1024 + 1)) for key in manifests])
            + sum(configs.values())
            + 1
        )
        monkeypatch.setattr(prompt_listing_limits, "MAX_MANIFEST_READ_BYTES", allowance)

        async def observed(key, max_bytes):
            """Measure comparison manifests/configs, including the unrelated task."""
            raw = await original(key, max_bytes)
            if key in manifests or key in configs or key == other.archive_digest:
                reads.append((key, len(raw)))
            return raw

        monkeypatch.setattr(bundle_storage, "get_prefix", observed)
    prepared = await client.post(route + "/experiment", headers=as_user(ADMIN))
    assert prepared.status_code == 200, prepared.text
    assert prepared.json()["task_ids"] == context["task_ids"]
    assert set(prepared.json()["task_drafts"]) == set(context["task_ids"])
    assert prepared.json()["affected_task_ids"] == context["task_ids"]
    if bounded_discovery:
        assert other.archive_digest not in {key for key, _ in reads}
        assert sum(size for _, size in reads) <= allowance


async def test_experiment_refuses_proposal_from_another_session(
    client, session, qa, bundle_storage
):
    """A valid proposal cannot configure an experiment through another conversation."""
    from fastapi import HTTPException

    from ge_api.db.tables.task_qa import TaskQaSession
    from ge_api.services.task_qa_comparisons import prepare_experiment
    from ge_core.ports.identity import Principal, Role

    route = await candidate(client, session, qa)
    assert (
        await client.post(route + "/approve", headers=as_user(ADMIN))
    ).status_code == 200
    proposal = await session.get(TaskQaProposal, UUID(route.rsplit("/", 1)[1]))
    created = await client.post(
        "/task-qa/sessions", headers=as_user(ADMIN), json={"context": qa[1]}
    )
    assert created.status_code == 201, created.text
    other = await session.get(TaskQaSession, UUID(created.json()["session_id"]))
    with pytest.raises(HTTPException) as raised:
        await prepare_experiment(
            session,
            bundle_storage,
            Principal(user_id=ADMIN, role=Role.ADMIN),
            None,
            other,
            proposal,
            "test",
            None,
        )
    assert raised.value.status_code == 404

"""Conversation generations are isolated from other workers and container leases."""

import json
from uuid import uuid4

from test_plugin_run_activities import (
    ADMIN,
    FakeJobs,
    FakeSecrets,
    _deps,
    _seed,
)
from test_plugin_run_activities import sessions as sessions
from test_plugin_run_activities import store as store

from ge_api.db.tables import Analysis, PluginSettings
from ge_api.db.tables.task_qa import TaskQaSession, TaskQaTurn
from ge_core.plugin_session import SESSION_ORDER_ENV, SessionOrder
from ge_worker.task_qa import TaskQaActivities


async def seed_conversation(sessions, store):
    """Reuse real credential registration, with a separate conversational setting."""
    analysis_id = await _seed(sessions, store)
    async with sessions() as db, db.begin():
        analysis = await db.get(Analysis, analysis_id)
        db.add(
            PluginSettings(
                plugin="task-qa",
                launch="admins",
                agent="codex",
                model="gpt-6-luna",
                credential_id=analysis.credential_id,
            )
        )
        row = TaskQaSession(
            owner_id=ADMIN,
            plugin_version="0.1.0",
            agent="codex",
            model="gpt-6-luna",
            credential_id=analysis.credential_id,
            status="starting",
            generation=1,
            deployment="qa-test",
            context={},
        )
        db.add(row)
        await db.flush()
        db.add(
            TaskQaTurn(
                session_id=row.session_id,
                request_id=uuid4(),
                message="Inspect the task",
                context={},
                context_revision=1,
            )
        )
        return row.session_id


async def test_generation_order_keeps_capability_out_of_cloud_run_env(
    sessions, store, tmp_path
):
    """Only the generation's Secret Manager reader receives its credential and token."""
    session_id = await seed_conversation(sessions, store)
    jobs, secrets = FakeJobs(), FakeSecrets()
    activities = TaskQaActivities(
        _deps(sessions, store, tmp_path, jobs, secrets),
        None,
        "test",
        "qa-test",
        "https://api.example.test",
        sessions,
    )
    execution = await activities.launch(str(session_id), 1)
    env, timeout = jobs.runs[0]
    order = SessionOrder.model_validate_json(env[SESSION_ORDER_ENV])
    private = json.loads(secrets.versions[f"ge-task-qa-{session_id}-1"][0])
    assert private["capability"] not in env[SESSION_ORDER_ENV]
    assert private["credential"] not in env[SESSION_ORDER_ENV]
    assert order.session_id == session_id and timeout == 7200
    async with sessions() as db, db.begin():
        row = await db.get(TaskQaSession, session_id)
        row.generation, row.status = 2, "starting"
        row.token_hash = "new-lease"
    await activities.finish(str(session_id), 1, execution, "old runtime failed")
    async with sessions() as db:
        row = await db.get(TaskQaSession, session_id)
        assert row.token_hash == "new-lease" and row.status == "starting"
    assert secrets.deleted == [f"ge-task-qa-{session_id}-1"]


async def test_failed_runtime_marks_active_turn_and_keeps_history(
    sessions, store, tmp_path
):
    """Failure is explicit rather than leaving the UI streaming indefinitely."""
    session_id = await seed_conversation(sessions, store)
    jobs, secrets = FakeJobs(), FakeSecrets()
    activities = TaskQaActivities(
        _deps(sessions, store, tmp_path, jobs, secrets),
        None,
        "test",
        "qa-test",
        "https://api.example.test",
        sessions,
    )
    await activities.finish(str(session_id), 1, "", "runtime unavailable")
    async with sessions() as db:
        row = await db.get(TaskQaSession, session_id)
        assert row.status == "failed" and row.error == "runtime unavailable"
        assert row.token_hash is None


async def test_other_deployment_cannot_launch_conversation(sessions, store, tmp_path):
    """A worker never claims another stack's private session."""
    session_id = await seed_conversation(sessions, store)
    jobs, secrets = FakeJobs(), FakeSecrets()
    activities = TaskQaActivities(
        _deps(sessions, store, tmp_path, jobs, secrets),
        None,
        "test",
        "other-stack",
        "https://api.example.test",
        sessions,
    )
    assert await activities.launch(str(session_id), 1) == ""
    assert jobs.runs == []


async def test_finish_recovers_execution_after_lost_launch_response(
    sessions, store, tmp_path
):
    """A failed activity response still leaves a durable execution to cancel."""
    session_id = await seed_conversation(sessions, store)
    jobs, secrets = FakeJobs(), FakeSecrets()
    activities = TaskQaActivities(
        _deps(sessions, store, tmp_path, jobs, secrets),
        None,
        "test",
        "qa-test",
        "https://api.example.test",
        sessions,
    )
    execution = await activities.launch(str(session_id), 1)
    await activities.finish(str(session_id), 1, "", "launch response lost")
    assert execution in jobs.cancelled

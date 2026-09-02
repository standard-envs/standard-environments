from __future__ import annotations

import asyncio
import os
import threading
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from ge_api.db.tables import (
    Job,
    JobSubmission,
    Task,
    TaskShare,
    Trial,
    ValidityGateResult,
    ValidityGateRun,
)
from ge_api.services.authoring import create_or_resume_draft
from ge_api.services.bundles import ingest_bundle
from ge_api.services.trial_stream import resolve_trial_stream
from ge_api.services.trial_stream_auth_cache import (
    TrialStreamAuthorizationCache,
    trial_stream_authorization_cache,
)
from ge_api.services.visibility import grant_share, revoke_share
from ge_api.testing import as_user, write_bundle
from ge_core.live_trajectory import (
    LiveStreamMeta,
    LiveStreamState,
    append_step,
    make_stream_ref,
    read_meta,
    write_authoritative,
    write_meta,
)
from ge_core.models.market import CredentialSource
from ge_core.models.review import ReviewState
from ge_core.models.task import GateRung, TaskVisibility
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus

CONTRIBUTOR = Principal(user_id="dev-contributor", role=Role.CONTRIBUTOR)
REVIEWER = Principal(user_id="dev-reviewer", role=Role.CONTRIBUTOR)
FINAL_TRIAL_ID = UUID("11111111-2222-4333-8444-555555555555")
OTHER_TRIAL_ID = UUID("aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee")


async def test_stream_authorization_cache_is_ttl_bounded_and_invalidatable() -> None:
    cache = TrialStreamAuthorizationCache(ttl_seconds=30)
    checks = 0

    async def check() -> bool:
        nonlocal checks
        checks += 1
        return True

    key = ("dev-reviewer", uuid4())
    assert await cache.authorize(key, check)
    assert await cache.authorize(key, check)
    assert checks == 1

    cache.invalidate()
    assert await cache.authorize(key, check)
    assert checks == 2


async def test_stream_authorization_cache_discards_expired_entries(monkeypatch) -> None:
    import ge_api.services.trial_stream_auth_cache as auth_cache_module

    now = 100.0
    monkeypatch.setattr(auth_cache_module.time, "monotonic", lambda: now)
    cache = TrialStreamAuthorizationCache(ttl_seconds=1)
    expired_key = ("dev-reviewer", uuid4())
    current_key = ("dev-reviewer", uuid4())

    async def allowed() -> bool:
        return True

    assert await cache.authorize(expired_key, allowed)
    now += 2
    assert await cache.authorize(current_key, allowed)

    assert expired_key not in cache._entries
    assert current_key in cache._entries


@pytest.fixture
async def stream_task(session, users, bundle_storage, tmp_path) -> Task:
    result = await ingest_bundle(
        session,
        bundle_storage,
        CONTRIBUTOR,
        write_bundle(tmp_path / "bundle"),
    )
    return result.task


async def _stream_job(session, task: Task, tmp_path: Path):
    job_id = uuid4()
    output = tmp_path / "jobs" / str(job_id)
    trial = output / "widget__live"
    trial.mkdir(parents=True)
    output.chmod(0o700)
    job = JobSubmission(
        job_id=job_id,
        task_id=task.task_id,
        env=[],
        credentials=[],
        submitted_by="dev-contributor",
        status=RunStatus.RUNNING,
        environment="docker",
        harbor_job_config={},
        output_dir=str(output),
        external_ref="4242",
    )
    session.add(job)
    await session.flush()
    return job, trial


def _terminal_stream(
    job: JobSubmission,
    trial: Path,
    *,
    state: LiveStreamState = LiveStreamState.COMPLETE,
    trial_id: UUID | None = FINAL_TRIAL_ID,
) -> str:
    stream_ref = make_stream_ref(job.job_id, trial.name)
    append_step(
        trial,
        {
            "step_id": 1,
            "timestamp": "2026-08-19T19:02:25Z",
            "source": "user",
            "message": "task",
        },
    )
    append_step(
        trial,
        {
            "step_id": 2,
            "timestamp": "2026-08-19T19:02:26Z",
            "source": "agent",
            "message": "preview answer",
        },
    )
    trajectory = {
        "schema_version": "ATIF-v1.7",
        "steps": [
            {
                "step_id": 1,
                "timestamp": "2026-08-19T19:02:25Z",
                "source": "user",
                "message": "task",
            },
            {
                "step_id": 2,
                "timestamp": "2026-08-19T19:02:26Z",
                "source": "agent",
                "message": "authoritative answer",
            },
        ],
        "final_metrics": {"total_cost_usd": 0.25, "total_steps": 2},
    }
    write_authoritative(trial, trajectory, stream_ref=stream_ref)
    write_meta(
        trial,
        LiveStreamMeta(
            stream_ref=stream_ref,
            trial_name=trial.name,
            agent_name="codex",
            model_name="gpt-5.2",
            state=state,
            last_step_id=2,
            trial_id=trial_id,
        ),
    )
    return stream_ref


async def test_job_read_discovers_live_stream_and_resume_returns_terminal_atif(
    client, session, users, stream_task, tmp_path
) -> None:
    job, trial = await _stream_job(session, stream_task, tmp_path)
    stream_ref = _terminal_stream(job, trial)

    job_response = await client.get(
        f"/jobs/{job.job_id}", headers=as_user("dev-contributor")
    )
    response = await client.get(
        f"/trials/{stream_ref}/stream",
        headers={**as_user("dev-contributor"), "Last-Event-ID": "1"},
    )

    assert job_response.status_code == 200, job_response.text
    assert job_response.json()["live_trial_ids"] == [stream_ref]
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["cache-control"] == "private, no-store"
    assert response.headers["vary"].lower() == "x-dev-user"
    assert response.headers["x-accel-buffering"] == "no"
    assert "id: 1\n" not in response.text
    assert response.text.count("id: 2\n") == 1
    assert '"message":"preview answer"' in response.text
    assert '"message":"authoritative answer"' in response.text
    assert "event: complete" in response.text


async def test_task_workspace_exposes_active_gate_rung_live_stream(
    client, session, users, stream_task, tmp_path
) -> None:
    job, trial = await _stream_job(session, stream_task, tmp_path)
    job.kind = "validity_gate"
    nop_run = ValidityGateRun(
        job_id=job.job_id,
        task_id=stream_task.task_id,
        digest=stream_task.digest,
        rung=GateRung.NOP,
        oracle_authorized=False,
        quality_estimated_usd=0.0,
    )
    session.add(nop_run)
    await session.flush()
    stream_ref = _terminal_stream(
        job,
        trial,
        state=LiveStreamState.RUNNING,
        trial_id=None,
    )

    response = await client.get(
        f"/tasks/{stream_task.task_id}/workspace",
        headers=as_user(users["contributor"]),
    )

    assert response.status_code == 200, response.text
    rungs = response.json()["validity_gate"]["rungs"]
    assert rungs[0] == {
        "rung": "nop",
        "status": "running",
        "job_id": str(job.job_id),
        "trial_id": None,
        "live_trial_ids": [stream_ref],
        "environment": "docker",
        "region": None,
    }
    assert rungs[1]["live_trial_ids"] == []

    stream_task.state = ReviewState.ACCEPTED
    stream_task.visibility = TaskVisibility.LISTED
    await session.flush()
    other_reader = await client.get(
        f"/tasks/{stream_task.task_id}/workspace",
        headers=as_user(users["reviewer"]),
    )
    assert other_reader.status_code == 200, other_reader.text
    assert other_reader.json()["validity_gate"]["rungs"][0]["live_trial_ids"] == []

    job.status = RunStatus.SUCCEEDED
    nop_run.result_recorded_at = datetime.now(UTC)
    gate = await session.get(ValidityGateResult, stream_task.task_id)
    assert gate is not None
    gate.nop_reward = 0.0
    gate.nop_exceptions = 0
    oracle_job, oracle_trial = await _stream_job(session, stream_task, tmp_path)
    oracle_job.kind = "validity_gate"
    session.add(
        ValidityGateRun(
            job_id=oracle_job.job_id,
            task_id=stream_task.task_id,
            digest=stream_task.digest,
            rung=GateRung.ORACLE,
            oracle_authorized=True,
            predecessor_job_id=job.job_id,
            quality_estimated_usd=0.0,
        )
    )
    await session.flush()
    await session.refresh(gate)
    oracle_stream_ref = _terminal_stream(
        oracle_job,
        oracle_trial,
        state=LiveStreamState.RUNNING,
        trial_id=None,
    )

    oracle_response = await client.get(
        f"/tasks/{stream_task.task_id}/workspace",
        headers=as_user(users["contributor"]),
    )

    assert oracle_response.status_code == 200, oracle_response.text
    oracle_rungs = oracle_response.json()["validity_gate"]["rungs"]
    assert oracle_rungs[0]["status"] == "pass"
    assert oracle_rungs[0]["live_trial_ids"] == []
    assert oracle_rungs[1]["status"] == "running"
    assert oracle_rungs[1]["live_trial_ids"] == [oracle_stream_ref]


async def test_stream_forwards_verifier_phase_and_judge_attempt_steps(
    client, session, users, stream_task, tmp_path
) -> None:
    job, trial = await _stream_job(session, stream_task, tmp_path)
    stream_ref = _terminal_stream(job, trial)
    append_step(
        trial,
        {
            "step_id": 3,
            "timestamp": None,
            "source": "system",
            "message": "Judge quality scored after 3 attempts (2 retries).",
            "extra": {
                "phase": "verifier",
                "status": "scored",
                "kind": "judge_attempts",
                "attempts": 3,
                "retries": 2,
            },
        },
    )
    meta = read_meta(trial)
    assert meta is not None
    write_meta(trial, meta.model_copy(update={"last_step_id": 3}))

    response = await client.get(
        f"/trials/{stream_ref}/stream",
        headers={**as_user("dev-contributor"), "Last-Event-ID": "2"},
    )

    assert response.status_code == 200, response.text
    assert "id: 3\nevent: step" in response.text
    assert '"phase":"verifier"' in response.text
    assert '"attempts":3' in response.text
    assert "event: complete" in response.text


async def test_stream_auth_failures_are_private_and_do_not_poison_owner_read(
    client, session, users, stream_task, tmp_path
) -> None:
    job, trial = await _stream_job(session, stream_task, tmp_path)
    stream_ref = _terminal_stream(job, trial)
    uri = f"/trials/{stream_ref}/stream"

    unauthorized = await client.get(
        uri, headers={"Authorization": "Bearer invalid-stream-token"}
    )
    hidden = await client.get(uri, headers=as_user("dev-reviewer"))
    owner = await client.get(uri, headers=as_user("dev-contributor"))

    assert unauthorized.status_code == 401
    assert hidden.status_code == 404
    for response in (unauthorized, hidden, owner):
        assert response.headers["cache-control"] == "private, no-store"
        assert response.headers["vary"].lower() == "x-dev-user"
    assert owner.status_code == 200, owner.text
    assert "authoritative answer" in owner.text


async def test_draft_gate_stream_follows_current_editor_authorization(
    api_app, client, session, users, bundle_storage, tmp_path, monkeypatch
) -> None:
    from ge_api.deps import get_session

    request_session_closes = 0
    auth_sessions_opened = 0
    auth_sessions_closed = 0

    class _NoCloseSession:
        def __getattr__(self, name):
            return getattr(session, name)

        async def close(self) -> None:
            nonlocal request_session_closes
            request_session_closes += 1
            return None

    async def stream_session():
        yield _NoCloseSession()

    class _AuthSessionScope:
        async def __aenter__(self):
            nonlocal auth_sessions_opened
            auth_sessions_opened += 1
            return session

        async def __aexit__(self, *exc) -> None:
            nonlocal auth_sessions_closed
            auth_sessions_closed += 1

    def auth_sessionmaker():
        return _AuthSessionScope()

    api_app.dependency_overrides[get_session] = stream_session
    monkeypatch.setattr(api_app.state, "sessionmaker", auth_sessionmaker, raising=False)
    task = (
        await ingest_bundle(
            session,
            bundle_storage,
            CONTRIBUTOR,
            write_bundle(tmp_path / "draft-stream-bundle", name="stream/draft"),
            layered=True,
        )
    ).task
    task.visibility = TaskVisibility.COLLABORATIVE
    session.add(
        TaskShare(
            task_id=task.task_id,
            user_id="dev-reviewer",
            can_edit=True,
            granted_by="dev-contributor",
        )
    )
    draft = await create_or_resume_draft(
        session, bundle_storage, CONTRIBUTOR, task.task_id
    )
    job_id = uuid4()
    output = tmp_path / "draft-stream-jobs" / str(job_id)
    trial_dir = output / "nop__live"
    trial_dir.mkdir(parents=True)
    output.chmod(0o700)
    job = JobSubmission(
        job_id=job_id,
        task_id=None,
        env=[],
        credentials=[],
        submitted_by="dev-reviewer",
        status=RunStatus.RUNNING,
        environment="docker",
        harbor_job_config={},
        output_dir=str(output),
        external_ref="draft-stream",
    )
    session.add(job)
    await session.flush()
    session.add(
        ValidityGateRun(
            job_id=job_id,
            task_id=None,
            draft_revision_id=draft.current_revision_id,
            digest=draft.harbor_digest,
            rung=GateRung.NOP,
            oracle_authorized=False,
            quality_estimated_usd=0.0,
        )
    )
    await session.flush()
    stream_ref = _terminal_stream(job, trial_dir, state=LiveStreamState.RUNNING)
    gate_path = f"/drafts/{draft.draft_id}/revisions/{draft.current_revision_id}/gate"
    stream_path = f"/trials/{stream_ref}/stream"

    owner_gate = await client.get(gate_path, headers=as_user("dev-contributor"))
    editor_gate = await client.get(gate_path, headers=as_user("dev-reviewer"))
    assert owner_gate.status_code == 200, owner_gate.text
    assert owner_gate.json()["active_live_trial_ids"] == [stream_ref]
    assert editor_gate.status_code == 200, editor_gate.text
    assert editor_gate.json()["active_live_trial_ids"] == [stream_ref]
    assert await resolve_trial_stream(session, CONTRIBUTOR, stream_ref) is not None
    assert await resolve_trial_stream(session, REVIEWER, stream_ref) is not None

    active_stream = asyncio.create_task(
        client.get(stream_path, headers=as_user("dev-reviewer"))
    )
    try:
        await asyncio.sleep(0.1)
        assert not active_stream.done()
        assert await revoke_share(session, task, CONTRIBUTOR, "dev-reviewer")
        revoked_open_stream = await asyncio.wait_for(
            asyncio.shield(active_stream), timeout=2
        )
    finally:
        if not active_stream.done():
            running = read_meta(trial_dir)
            assert running is not None
            write_meta(
                trial_dir,
                running.model_copy(update={"state": LiveStreamState.COMPLETE}),
            )
            with suppress(asyncio.CancelledError, TimeoutError):
                await active_stream

    assert revoked_open_stream.status_code == 200
    assert request_session_closes == 1
    assert auth_sessions_opened >= 1
    assert auth_sessions_closed == auth_sessions_opened
    assert '"state":"running"' in revoked_open_stream.text
    assert "event: complete" not in revoked_open_stream.text
    revoked_gate = await client.get(gate_path, headers=as_user("dev-reviewer"))
    revoked_stream = await client.get(stream_path, headers=as_user("dev-reviewer"))
    assert revoked_gate.status_code == 404
    assert revoked_stream.status_code == 404


async def test_share_cache_is_invalidated_again_after_commit_and_not_rollback(
    session, users, stream_task
) -> None:
    stream_task.visibility = TaskVisibility.COLLABORATIVE
    session.add(
        TaskShare(
            task_id=stream_task.task_id,
            user_id="dev-reviewer",
            can_edit=True,
            granted_by="dev-contributor",
        )
    )
    await session.commit()
    key = ("dev-reviewer", stream_task.task_id)

    async def allowed() -> bool:
        return True

    async def denied() -> bool:
        return False

    trial_stream_authorization_cache.invalidate()
    try:
        assert await revoke_share(session, stream_task, CONTRIBUTOR, "dev-reviewer")
        assert await trial_stream_authorization_cache.authorize(key, allowed)
        await session.commit()
        assert not await trial_stream_authorization_cache.authorize(key, denied)

        await grant_share(
            session, stream_task, CONTRIBUTOR, "dev-reviewer", can_edit=True
        )
        await session.rollback()
        assert await trial_stream_authorization_cache.authorize(key, allowed)
        await session.commit()
        assert await trial_stream_authorization_cache.authorize(key, denied)
    finally:
        trial_stream_authorization_cache.invalidate()


async def test_nested_share_boundaries_leave_invalidation_for_outer_transaction(
    session, users, stream_task
) -> None:
    stream_task.visibility = TaskVisibility.COLLABORATIVE
    session.add(
        TaskShare(
            task_id=stream_task.task_id,
            user_id="dev-reviewer",
            can_edit=True,
            granted_by="dev-contributor",
        )
    )
    await session.commit()
    key = ("dev-reviewer", stream_task.task_id)

    async def allowed() -> bool:
        return True

    async def denied() -> bool:
        return False

    trial_stream_authorization_cache.invalidate()
    try:
        savepoint = await session.begin_nested()
        assert await revoke_share(session, stream_task, CONTRIBUTOR, "dev-reviewer")
        assert await trial_stream_authorization_cache.authorize(key, allowed)
        await savepoint.commit()
        assert await trial_stream_authorization_cache.authorize(key, denied)
        await session.commit()
        assert not await trial_stream_authorization_cache.authorize(key, denied)

        savepoint = await session.begin_nested()
        await grant_share(
            session, stream_task, CONTRIBUTOR, "dev-reviewer", can_edit=True
        )
        assert await trial_stream_authorization_cache.authorize(key, allowed)
        await savepoint.rollback()
        assert await trial_stream_authorization_cache.authorize(key, denied)
        await session.commit()
        assert not await trial_stream_authorization_cache.authorize(key, denied)
    finally:
        trial_stream_authorization_cache.invalidate()


async def test_completed_trial_uuid_resolves_the_same_authoritative_stream(
    client, session, users, stream_task, tmp_path
) -> None:
    job, trial_dir = await _stream_job(session, stream_task, tmp_path)
    _terminal_stream(job, trial_dir)
    session.add(Job(job_id=job.job_id, harbor_payload={}, n_total_trials=1))
    session.add(
        Trial(
            trial_id=FINAL_TRIAL_ID,
            job_id=job.job_id,
            trial_name=trial_dir.name,
            task_id=stream_task.task_id,
            task_name=stream_task.qualified_name,
            agent_name="codex",
            submitted_by="dev-contributor",
            credential_source=CredentialSource.UNKNOWN,
            harbor_payload={},
        )
    )
    await session.flush()

    response = await client.get(
        f"/trials/{FINAL_TRIAL_ID}/stream", headers=as_user("dev-contributor")
    )

    assert response.status_code == 200, response.text
    assert "event: complete" in response.text
    assert '"message":"authoritative answer"' in response.text


async def test_ordinary_completed_trial_uuid_remains_owned_by_the_trial_submitter(
    session, users, stream_task, tmp_path
) -> None:
    job, trial_dir = await _stream_job(session, stream_task, tmp_path)
    _terminal_stream(job, trial_dir)
    session.add(Job(job_id=job.job_id, harbor_payload={}, n_total_trials=1))
    session.add(
        Trial(
            trial_id=FINAL_TRIAL_ID,
            job_id=job.job_id,
            trial_name=trial_dir.name,
            task_id=stream_task.task_id,
            task_name=stream_task.qualified_name,
            agent_name="codex",
            submitted_by="dev-reviewer",
            credential_source=CredentialSource.UNKNOWN,
            harbor_payload={},
        )
    )
    await session.flush()

    assert await resolve_trial_stream(session, CONTRIBUTOR, str(FINAL_TRIAL_ID)) is None
    assert (
        await resolve_trial_stream(session, REVIEWER, str(FINAL_TRIAL_ID)) is not None
    )


async def test_trial_uuid_must_match_the_worker_sealed_uuid(
    client, session, users, stream_task, tmp_path
) -> None:
    job, trial_dir = await _stream_job(session, stream_task, tmp_path)
    _terminal_stream(job, trial_dir)
    session.add(Job(job_id=job.job_id, harbor_payload={}, n_total_trials=2))
    for trial_id in (FINAL_TRIAL_ID, OTHER_TRIAL_ID):
        session.add(
            Trial(
                trial_id=trial_id,
                job_id=job.job_id,
                trial_name=trial_dir.name,
                task_id=stream_task.task_id,
                task_name=stream_task.qualified_name,
                agent_name="codex",
                submitted_by="dev-contributor",
                credential_source=CredentialSource.UNKNOWN,
                harbor_payload={},
            )
        )
    await session.flush()

    assert await resolve_trial_stream(session, CONTRIBUTOR, str(OTHER_TRIAL_ID)) is None

    matching = await client.get(
        f"/trials/{FINAL_TRIAL_ID}/stream", headers=as_user("dev-contributor")
    )
    mismatched = await client.get(
        f"/trials/{OTHER_TRIAL_ID}/stream", headers=as_user("dev-contributor")
    )
    meta = read_meta(trial_dir)
    assert meta is not None
    write_meta(trial_dir, meta.model_copy(update={"trial_id": None}))
    missing = await client.get(
        f"/trials/{FINAL_TRIAL_ID}/stream", headers=as_user("dev-contributor")
    )

    assert matching.status_code == 200
    assert mismatched.status_code == 404
    assert missing.status_code == 404


@pytest.mark.parametrize("state", [LiveStreamState.FAILED, LiveStreamState.CANCELLED])
async def test_non_success_terminal_stream_keeps_authoritative_atif(
    client, session, users, stream_task, tmp_path, state
) -> None:
    job, trial = await _stream_job(session, stream_task, tmp_path)
    stream_ref = _terminal_stream(job, trial, state=state)

    response = await client.get(
        f"/trials/{stream_ref}/stream", headers=as_user("dev-contributor")
    )

    assert response.status_code == 200, response.text
    assert f"event: {state.value}" in response.text
    assert f'"state":"{state.value}"' in response.text
    assert '"message":"authoritative answer"' in response.text


async def test_stream_refuses_a_hardlinked_authoritative_copy(
    client, session, users, stream_task, tmp_path
) -> None:
    job, trial = await _stream_job(session, stream_task, tmp_path)
    stream_ref = _terminal_stream(job, trial)
    os.link(
        trial / ".ge-live" / "trajectory.json",
        tmp_path / "attacker-hardlink.json",
    )

    response = await client.get(
        f"/trials/{stream_ref}/stream", headers=as_user("dev-contributor")
    )

    assert response.status_code == 200
    assert "event: failed" in response.text
    assert "authoritative trajectory unavailable" in response.text
    assert "authoritative answer" not in response.text


async def test_job_live_discovery_does_not_block_unrelated_requests(
    client, session, users, stream_task, tmp_path, monkeypatch
) -> None:
    import ge_api.routers.jobs as jobs_router

    job, _ = await _stream_job(session, stream_task, tmp_path)
    entered = threading.Event()
    release = threading.Event()
    timed_out = False

    def blocking_discovery(*_args):
        nonlocal timed_out
        entered.set()
        if not release.wait(timeout=1):
            timed_out = True
        return []

    monkeypatch.setattr(jobs_router, "list_live_streams", blocking_discovery)
    request = asyncio.create_task(
        client.get(f"/jobs/{job.job_id}", headers=as_user("dev-contributor"))
    )
    try:
        for _ in range(100):
            if entered.is_set():
                break
            await asyncio.sleep(0.01)
        assert entered.is_set()
        assert not timed_out
        health = await client.get("/health")
        assert health.status_code == 200
    finally:
        release.set()
    response = await request
    assert response.status_code == 200


async def test_stream_file_reads_do_not_block_unrelated_requests(
    client, session, users, stream_task, tmp_path, monkeypatch
) -> None:
    import ge_api.routers.trials as trials_router

    job, trial = await _stream_job(session, stream_task, tmp_path)
    stream_ref = _terminal_stream(job, trial)
    entered = threading.Event()
    release = threading.Event()
    timed_out = False
    original_read_steps = trials_router.read_steps

    def blocking_read_steps(*args, **kwargs):
        nonlocal timed_out
        entered.set()
        if not release.wait(timeout=1):
            timed_out = True
        return original_read_steps(*args, **kwargs)

    monkeypatch.setattr(trials_router, "read_steps", blocking_read_steps)
    request = asyncio.create_task(
        client.get(f"/trials/{stream_ref}/stream", headers=as_user("dev-contributor"))
    )
    try:
        for _ in range(100):
            if entered.is_set():
                break
            await asyncio.sleep(0.01)
        assert entered.is_set()
        assert not timed_out
        health = await client.get("/health")
        assert health.status_code == 200
    finally:
        release.set()
    response = await request
    assert response.status_code == 200


async def test_degraded_stream_recovers_on_the_same_connection(
    client, session, users, stream_task, tmp_path, monkeypatch
) -> None:
    import ge_api.routers.trials as trials_router

    job, trial = await _stream_job(session, stream_task, tmp_path)
    stream_ref = _terminal_stream(
        job, trial, state=LiveStreamState.DEGRADED, trial_id=None
    )
    degraded = read_meta(trial)
    assert degraded is not None
    running = degraded.model_copy(
        update={"state": LiveStreamState.RUNNING, "detail": None}
    )
    complete = running.model_copy(
        update={"state": LiveStreamState.COMPLETE, "trial_id": FINAL_TRIAL_ID}
    )

    async def changed_files(*_args, **_kwargs):
        yield {(object(), "watcher-ready")}
        await asyncio.sleep(0.01)
        write_meta(trial, running)
        yield {(object(), "meta.json")}
        await asyncio.sleep(0.01)
        write_meta(trial, complete)
        yield {(object(), "meta.json")}

    monkeypatch.setattr(trials_router, "awatch", changed_files)

    response = await client.get(
        f"/trials/{stream_ref}/stream", headers=as_user("dev-contributor")
    )

    assert response.status_code == 200, response.text
    assert "event: degraded" in response.text
    assert '"state":"running"' in response.text
    assert "event: complete" in response.text
    assert '"message":"authoritative answer"' in response.text


async def test_stream_reads_terminal_meta_after_watcher_starts(
    client, session, users, stream_task, tmp_path, monkeypatch
) -> None:
    import ge_api.routers.trials as trials_router

    job, trial = await _stream_job(session, stream_task, tmp_path)
    stream_ref = _terminal_stream(job, trial, state=LiveStreamState.RUNNING)
    running = read_meta(trial)
    assert running is not None
    complete = running.model_copy(update={"state": LiveStreamState.COMPLETE})

    async def changed_during_startup(*_args, **_kwargs):
        write_meta(trial, complete)
        yield {(object(), "meta.json")}

    monkeypatch.setattr(trials_router, "awatch", changed_during_startup)

    response = await client.get(
        f"/trials/{stream_ref}/stream", headers=as_user("dev-contributor")
    )

    assert response.status_code == 200, response.text
    assert '"state":"running"' not in response.text
    assert "event: complete" in response.text
    assert '"message":"authoritative answer"' in response.text


async def test_running_stream_reads_files_only_when_they_change(
    client, session, users, stream_task, tmp_path, monkeypatch
) -> None:
    import ge_api.routers.trials as trials_router

    job, trial = await _stream_job(session, stream_task, tmp_path)
    stream_ref = _terminal_stream(job, trial, state=LiveStreamState.RUNNING)
    running = read_meta(trial)
    assert running is not None
    complete = running.model_copy(update={"state": LiveStreamState.COMPLETE})
    reads = 0
    original_read_meta = trials_router.read_meta

    def counted_read_meta(path):
        nonlocal reads
        reads += 1
        return original_read_meta(path)

    monkeypatch.setattr(trials_router, "read_meta", counted_read_meta)

    async def finish_stream() -> None:
        await asyncio.sleep(1.1)
        write_meta(trial, complete)

    finish = asyncio.create_task(finish_stream())
    try:
        response = await client.get(
            f"/trials/{stream_ref}/stream", headers=as_user("dev-contributor")
        )
    finally:
        await finish

    assert response.status_code == 200, response.text
    assert "event: complete" in response.text
    assert reads <= 2


def test_stream_openapi_declares_only_sse_response(api_app) -> None:
    operation = api_app.openapi()["paths"]["/trials/{trial_id}/stream"]["get"]

    assert set(operation["responses"]["200"]["content"]) == {"text/event-stream"}

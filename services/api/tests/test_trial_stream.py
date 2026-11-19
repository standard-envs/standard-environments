from __future__ import annotations

import asyncio
import json
import os
import shutil
import threading
from contextlib import suppress
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from ge_api.db.tables import (
    Job,
    JobSubmission,
    Task,
    TaskShare,
    Trial,
    ValidityGateRun,
)
from ge_api.services.authoring import create_or_resume_draft
from ge_api.services.bundles import ingest_bundle
from ge_api.services.cli_run_artifact_storage import store_cli_trial_artifacts
from ge_api.services.task_qa_commands import COMMAND_CHANNEL, command_wakes
from ge_api.services.trial_stream import current_attempt_failure, resolve_trial_stream
from ge_api.services.visibility import revoke_share
from ge_api.testing import as_user, write_bundle
from ge_core.harbor.attempt_outcome import ATTEMPT_FAILURE_KEY, ATTEMPT_OUTCOME_KEY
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
from ge_core.models.task import GateRung, TaskVisibility
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus

CONTRIBUTOR = Principal(user_id="dev-contributor", role=Role.CONTRIBUTOR)
REVIEWER = Principal(user_id="dev-reviewer", role=Role.CONTRIBUTOR)
FINAL_TRIAL_ID = UUID("11111111-2222-4333-8444-555555555555")
OTHER_TRIAL_ID = UUID("aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee")


@pytest.fixture
async def client(api_app, session):
    """Use the fixture session for most requests; the isolated close test
    replaces it."""
    import httpx

    class _SameSessionScope:
        async def __aenter__(self):
            return session

        async def __aexit__(self, *exc) -> None:
            return None

    api_app.state.sessionmaker = lambda: _SameSessionScope()

    transport = httpx.ASGITransport(app=api_app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as http_client:
        yield http_client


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


async def _add_failed_attempt_trial(
    session, job: JobSubmission, trial: Path, task: Task
) -> None:
    """Ingest's committed shape: a `jobs` row plus the failed `Trial` (166)."""
    session.add(Job(job_id=job.job_id, harbor_payload={}, n_total_trials=1))
    session.add(
        Trial(
            trial_id=FINAL_TRIAL_ID,
            job_id=job.job_id,
            trial_name=trial.name,
            task_name=task.name,
            agent_name="codex",
            submitted_by=job.submitted_by,
            credential_source=CredentialSource.UNKNOWN,
            harbor_payload={
                ATTEMPT_OUTCOME_KEY: "failed",
                ATTEMPT_FAILURE_KEY: {"code": "agent_no_model_calls"},
            },
        )
    )
    await session.flush()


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


_GOOSE_FIXTURE = (
    Path(__file__).parents[3]
    / "packages"
    / "ge-core"
    / "tests"
    / "fixtures"
    / "goose-1.49-stream.jsonl"
)


async def test_terminal_stream_projects_an_oversize_goose_step_not_the_raw_document(
    client, session, users, stream_task, tmp_path, monkeypatch
) -> None:
    """The SSE `complete` event must never ship Harbor's raw sealed document
    for a registered projector's single-oversize-step shape (181): that is
    exactly the ~25 MB single line that froze the trial page's tab."""
    import ge_api.services.trial_artifacts as trial_artifacts_module

    monkeypatch.setattr(trial_artifacts_module, "MAX_ARTIFACT_BYTES", 10)
    job, trial = await _stream_job(session, stream_task, tmp_path)
    (trial / "agent").mkdir(parents=True)
    (trial / "agent" / "goose.txt").write_text(_GOOSE_FIXTURE.read_text())
    (trial / "agent" / "trajectory.json").write_text(
        '{"schema_version":"ATIF-v1.2","agent":{"name":"goose"},'
        '"steps":[{"step_id":1,"source":"agent",'
        '"message":"RAW SEALED DOCUMENT SHOULD NOT APPEAR padding padding"}]}'
    )
    stream_ref = make_stream_ref(job.job_id, trial.name)
    write_authoritative(
        trial,
        {
            "schema_version": "ATIF-v1.2",
            "agent": {"name": "goose"},
            "steps": [
                {
                    "step_id": 1,
                    "source": "agent",
                    "message": "RAW SEALED DOCUMENT SHOULD NOT APPEAR",
                }
            ],
        },
        stream_ref=stream_ref,
    )
    write_meta(
        trial,
        LiveStreamMeta(
            stream_ref=stream_ref,
            trial_name=trial.name,
            agent_name="goose",
            model_name="openrouter/inclusionai/ling-3.0-flash-fin:free",
            state=LiveStreamState.COMPLETE,
            last_step_id=0,
            trial_id=FINAL_TRIAL_ID,
        ),
    )

    response = await client.get(
        f"/trials/{stream_ref}/stream", headers=as_user("dev-contributor")
    )

    assert response.status_code == 200, response.text
    assert "event: complete" in response.text
    assert "RAW SEALED DOCUMENT SHOULD NOT APPEAR" not in response.text
    assert "goose is ready" in response.text
    assert "understanding the task" in response.text


async def test_terminal_stream_keeps_authoritative_metadata_when_projecting(
    client, session, users, stream_task, tmp_path, monkeypatch
) -> None:
    """Re-folding replaces the steps, never the sealed document's top-level
    metadata such as final_metrics (PR 243, Codex P2)."""
    import ge_api.services.trial_artifacts as trial_artifacts_module

    monkeypatch.setattr(trial_artifacts_module, "MAX_ARTIFACT_BYTES", 10)
    job, trial = await _stream_job(session, stream_task, tmp_path)
    (trial / "agent").mkdir(parents=True)
    (trial / "agent" / "goose.txt").write_text(_GOOSE_FIXTURE.read_text())
    (trial / "agent" / "trajectory.json").write_text(
        '{"schema_version":"ATIF-v1.2","agent":{"name":"goose"},'
        '"steps":[{"step_id":1,"source":"agent","message":"RAW padding padding"}]}'
    )
    stream_ref = make_stream_ref(job.job_id, trial.name)
    write_authoritative(
        trial,
        {
            "schema_version": "ATIF-v1.2",
            "agent": {"name": "goose", "version": "1.49.0"},
            "final_metrics": {"total_cost_usd": 1.25, "marker": "KEEP-FINAL-METRICS"},
            "steps": [{"step_id": 1, "source": "agent", "message": "RAW SEALED"}],
        },
        stream_ref=stream_ref,
    )
    write_meta(
        trial,
        LiveStreamMeta(
            stream_ref=stream_ref,
            trial_name=trial.name,
            agent_name="goose",
            model_name="openrouter/inclusionai/ling-3.0-flash-fin:free",
            state=LiveStreamState.COMPLETE,
            last_step_id=0,
            trial_id=FINAL_TRIAL_ID,
        ),
    )

    response = await client.get(
        f"/trials/{stream_ref}/stream", headers=as_user("dev-contributor")
    )

    assert response.status_code == 200, response.text
    assert "KEEP-FINAL-METRICS" in response.text
    assert (
        '"version": "1.49.0"' in response.text or '"version":"1.49.0"' in response.text
    )
    assert "RAW SEALED" not in response.text
    assert "goose is ready" in response.text


async def test_terminal_stream_carries_the_whole_raw_fallback(
    client, session, users, stream_task, tmp_path
) -> None:
    """Thousands of steps and a large `agent.extra` all reach the terminal event:
    no step is elided and no string is cut."""
    job, trial = await _stream_job(session, stream_task, tmp_path)
    stream_ref = make_stream_ref(job.job_id, trial.name)
    steps = [
        {"step_id": i, "source": "agent", "message": f"STEP-{i} " + "s" * 100}
        for i in range(1, 2_001)
    ]
    write_authoritative(
        trial,
        {
            "schema_version": "ATIF-v1.2",
            "agent": {"name": "codex", "extra": {"blob": "EXTRA-" + "e" * 5_000}},
            "steps": steps,
            "final_metrics": {"notes": "METRIC-" + "m" * 5_000},
        },
        stream_ref=stream_ref,
    )
    write_meta(
        trial,
        LiveStreamMeta(
            stream_ref=stream_ref,
            trial_name=trial.name,
            agent_name="codex",
            model_name="gpt-5.2",
            state=LiveStreamState.COMPLETE,
            last_step_id=0,
            trial_id=FINAL_TRIAL_ID,
        ),
    )

    response = await client.get(
        f"/trials/{stream_ref}/stream", headers=as_user("dev-contributor")
    )

    assert response.status_code == 200, response.text
    lines = response.text.splitlines()
    complete = lines[lines.index("event: complete") + 1]
    assert "STEP-1 " in complete
    assert "STEP-2000 " in complete
    assert "not shown" not in complete
    assert "EXTRA-" + "e" * 5_000 in complete
    assert "METRIC-" + "m" * 5_000 in complete


async def test_projected_terminal_document_carries_every_turn(
    client, session, users, stream_task, tmp_path
) -> None:
    """Every projected turn and the sealed metadata reach the terminal event."""
    job, trial = await _stream_job(session, stream_task, tmp_path)
    (trial / "agent").mkdir(parents=True)
    turns = [
        json.dumps(
            {
                "type": "message",
                "message": {
                    "id": f"g{i}",
                    "role": "assistant",
                    "created": i,
                    "content": [{"type": "text", "text": f"TURN-{i} " + "t" * 200}],
                },
            }
        )
        for i in range(1, 501)
    ]
    (trial / "agent" / "goose.txt").write_text("\n".join(turns) + "\n")
    (trial / "agent" / "trajectory.json").write_text(
        '{"schema_version":"ATIF-v1.2","agent":{"name":"goose"},'
        '"steps":[{"step_id":1,"source":"agent","message":"padding padding"}]}'
    )
    stream_ref = make_stream_ref(job.job_id, trial.name)
    write_authoritative(
        trial,
        {
            "schema_version": "ATIF-v1.2",
            "agent": {"name": "goose", "extra": {"blob": "EXTRA-" + "e" * 5_000}},
            "steps": [{"step_id": 1, "source": "agent", "message": "x" * 40}],
        },
        stream_ref=stream_ref,
    )
    write_meta(
        trial,
        LiveStreamMeta(
            stream_ref=stream_ref,
            trial_name=trial.name,
            agent_name="goose",
            model_name="openrouter/inclusionai/ling-3.0-flash-fin:free",
            state=LiveStreamState.COMPLETE,
            last_step_id=0,
            trial_id=FINAL_TRIAL_ID,
        ),
    )

    response = await client.get(
        f"/trials/{stream_ref}/stream", headers=as_user("dev-contributor")
    )

    assert response.status_code == 200, response.text
    lines = response.text.splitlines()
    complete = lines[lines.index("event: complete") + 1]
    assert "TURN-1 " in complete
    assert "TURN-500 " in complete
    assert "not shown" not in complete
    assert "EXTRA-" + "e" * 5_000 in complete


async def test_projected_terminal_agent_keeps_folded_values_over_empty_sealed_ones(
    client, session, users, stream_task, tmp_path, monkeypatch
) -> None:
    """A sealed agent block with empty fields defers to the fold's values; a
    non-empty sealed field still wins (PR 243, Codex)."""
    import ge_api.services.trial_artifacts as trial_artifacts_module

    monkeypatch.setattr(trial_artifacts_module, "MAX_ARTIFACT_BYTES", 10)
    job, trial = await _stream_job(session, stream_task, tmp_path)
    (trial / "agent").mkdir(parents=True)
    (trial / "agent" / "goose.txt").write_text(
        '{"type":"message","message":{"id":"g","role":"assistant","created":1,'
        '"content":[{"type":"text","text":"folded hello"}]}}\n'
    )
    (trial / "agent" / "trajectory.json").write_text(
        '{"schema_version":"ATIF-v1.2","agent":{"name":"goose"},'
        '"steps":[{"step_id":1,"source":"agent","message":"padding padding"}]}'
    )
    stream_ref = make_stream_ref(job.job_id, trial.name)
    write_authoritative(
        trial,
        {
            "schema_version": "ATIF-v1.2",
            "agent": {
                "name": "sealed-goose",
                "version": None,
                "model_name": "",
                "extra": {},
            },
            "steps": [{"step_id": 1, "source": "agent", "message": "x" * 40}],
        },
        stream_ref=stream_ref,
    )
    write_meta(
        trial,
        LiveStreamMeta(
            stream_ref=stream_ref,
            trial_name=trial.name,
            agent_name="goose",
            model_name="openrouter/inclusionai/ling-3.0-flash-fin:free",
            state=LiveStreamState.COMPLETE,
            last_step_id=0,
            trial_id=FINAL_TRIAL_ID,
        ),
    )

    response = await client.get(
        f"/trials/{stream_ref}/stream", headers=as_user("dev-contributor")
    )

    assert response.status_code == 200, response.text
    lines = response.text.splitlines()
    complete = lines[lines.index("event: complete") + 1]
    document = json.loads(complete.removeprefix("data: "))["trajectory"]
    assert document["agent"]["name"] == "sealed-goose"
    assert document["agent"]["version"] == "unknown"  # folded, not the sealed None
    assert document["steps"][0]["message"] == "folded hello"


async def test_terminal_stream_carries_the_sealed_document_whole_without_projection(
    client, session, users, stream_task, tmp_path
) -> None:
    """No projection (the harness left no transcript to fold): the sealed
    document's long message and nested argument both reach the terminal event whole."""
    job, trial = await _stream_job(session, stream_task, tmp_path)
    (trial / "agent").mkdir(parents=True)
    huge = "RAW-" + "z" * 50_000
    nested = "ARG-" + "y" * 50_000
    (trial / "agent" / "trajectory.json").write_text(
        '{"schema_version":"ATIF-v1.2","agent":{"name":"goose"},'
        '"steps":[{"step_id":1,"source":"agent","message":"padding padding"}]}'
    )
    stream_ref = make_stream_ref(job.job_id, trial.name)
    write_authoritative(
        trial,
        {
            "schema_version": "ATIF-v1.2",
            "agent": {"name": "goose"},
            "steps": [
                {
                    "step_id": 1,
                    "source": "agent",
                    "message": huge,
                    "tool_calls": [
                        {
                            "tool_call_id": "c1",
                            "function_name": "f",
                            "arguments": {"body": nested},
                        }
                    ],
                }
            ],
        },
        stream_ref=stream_ref,
    )
    write_meta(
        trial,
        LiveStreamMeta(
            stream_ref=stream_ref,
            trial_name=trial.name,
            agent_name="goose",
            model_name="openrouter/inclusionai/ling-3.0-flash-fin:free",
            state=LiveStreamState.COMPLETE,
            last_step_id=0,
            trial_id=FINAL_TRIAL_ID,
        ),
    )

    response = await client.get(
        f"/trials/{stream_ref}/stream", headers=as_user("dev-contributor")
    )

    assert response.status_code == 200, response.text
    assert "event: complete" in response.text
    assert huge in response.text
    assert nested in response.text
    assert "not shown" not in response.text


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


async def test_an_open_local_stream_closes_from_the_database_once_the_folder_ships(
    client, api_app, isolated_engine, bundle_storage, tmp_path
) -> None:
    """457: the docker lane removes its folder after the ship; a connection
    open at that moment closes `complete` from the database, never `failed`."""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from ge_api.db.session import SESSION_AUTOFLUSH
    from ge_api.db.tables import Contributor, User, UserCapability
    from ge_api.deps import get_session
    from ge_core.models.user import Capability, ContributorStatus

    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=SESSION_AUTOFLUSH
    )
    api_app.dependency_overrides.pop(get_session, None)
    api_app.state.sessionmaker = factory

    async with factory() as setup:
        setup.add_all(
            [
                User(
                    user_id="dev-contributor",
                    role=Role.CONTRIBUTOR,
                    display_name="Dev Contributor",
                ),
                User(
                    user_id="dev-reviewer",
                    role=Role.CONTRIBUTOR,
                    display_name="Dev Reviewer",
                ),
                User(user_id="dev-lab", role=Role.LAB, display_name="Dev Lab"),
                User(user_id="dev-dev", role=Role.DEV, display_name="Dev Friend"),
                User(user_id="dev-admin", role=Role.ADMIN, display_name="Dev Admin"),
            ]
        )
        await setup.flush()
        setup.add(
            UserCapability(user_id="dev-reviewer", capability=Capability.CAN_REVIEW)
        )
        setup.add_all(
            [
                Contributor(
                    user_id="dev-contributor",
                    handle="dev-contributor",
                    status=ContributorStatus.ACTIVE,
                ),
                Contributor(
                    user_id="dev-reviewer",
                    handle="dev-reviewer",
                    status=ContributorStatus.CORE,
                ),
            ]
        )
        await setup.flush()
        task = (
            await ingest_bundle(
                setup,
                bundle_storage,
                CONTRIBUTOR,
                write_bundle(tmp_path / "bundle"),
            )
        ).task
        job, trial = await _stream_job(setup, task, tmp_path)
        stream_ref = _terminal_stream(job, trial, state=LiveStreamState.RUNNING)
        setup.add(Job(job_id=job.job_id, n_total_trials=1))
        await setup.commit()

    open_stream = asyncio.create_task(
        client.get(
            f"/trials/{stream_ref}/stream",
            headers={**as_user("dev-contributor"), "Last-Event-ID": "2"},
        )
    )
    await asyncio.sleep(0.2)
    assert not open_stream.done()

    # The worker's terminal pass: ingested, acked, folder shipped and gone.
    async with factory() as mutation:
        mutation.add(
            Trial(
                trial_id=FINAL_TRIAL_ID,
                job_id=job.job_id,
                trial_name=trial.name,
                task_name="acme/widget",
                agent_name="codex",
                submitted_by="dev-contributor",
                credential_source=CredentialSource.UNKNOWN,
                harbor_payload={},
            )
        )
        persisted_job = await mutation.get(JobSubmission, job.job_id)
        assert persisted_job is not None
        persisted_job.status = RunStatus.SUCCEEDED
        await mutation.commit()
    shutil.rmtree(trial.parent)

    response = await asyncio.wait_for(open_stream, timeout=10)

    assert response.status_code == 200, response.text
    assert "live preview unavailable" not in response.text
    assert 'event: complete\ndata: {"state":"complete"' in response.text
    assert '"trajectory":null' in response.text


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
    first_reauthorization = asyncio.Event()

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
            first_reauthorization.set()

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
    await session.flush()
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
        # 2 s flaked 1 run in 4 on a loaded machine; the wait is an upper bound only.
        await asyncio.wait_for(first_reauthorization.wait(), timeout=15)
        assert not active_stream.done()
        assert await revoke_share(session, task, CONTRIBUTOR, "dev-reviewer")
        # This session never commits, so the `task_shares` trigger sends nothing; the
        # hint it would send is delivered by hand (the real trigger path is covered by
        # test_trial_stream_invalidation.py).
        command_wakes.receive(None, 0, COMMAND_CHANNEL, f"task:{task.task_id}")
        revoked_open_stream = await asyncio.wait_for(
            asyncio.shield(active_stream), timeout=15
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


async def test_imported_trial_stream_recovers_its_cross_host_snapshot(
    client, session, users, stream_task, tmp_path, api_app
) -> None:
    """Imported trial stream recovers its cross host snapshot."""
    job, trial_dir = await _stream_job(session, stream_task, tmp_path)
    _terminal_stream(SimpleNamespace(job_id=uuid4()), trial_dir)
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
    stored = await store_cli_trial_artifacts(
        api_app.state.services.storage,
        tmp_path / "import-cache",
        projected_job_id=job.job_id,
        trial_name=trial_dir.name,
        source_job_dir=Path(job.output_dir),
        source_trial_dir=trial_dir,
    )
    shutil.rmtree(Path(job.output_dir))
    assert not (tmp_path / "import-cache").exists()  # the import keeps nothing
    job.output_dir = f"/other-host/cli-cache/{stored.snapshot_digest.replace(':', '-')}"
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


def _terminal_stream_without_trajectory(job: JobSubmission, trial: Path) -> str:
    """A raw-floor agent (pi, aider, ...): completed, no `trajectory.json` (419)."""
    stream_ref = make_stream_ref(job.job_id, trial.name)
    append_step(
        trial,
        {
            "step_id": 1,
            "timestamp": "2026-09-16T17:19:00Z",
            "source": "agent",
            "message": "raw floor output",
        },
    )
    write_meta(
        trial,
        LiveStreamMeta(
            stream_ref=stream_ref,
            trial_name=trial.name,
            agent_name="pi",
            model_name="pi-0.85.1",
            state=LiveStreamState.COMPLETE,
            last_step_id=1,
            trial_id=FINAL_TRIAL_ID,
        ),
    )
    return stream_ref


async def test_stream_completes_a_finished_trial_with_no_authoritative_trajectory(
    client, session, users, stream_task, tmp_path
) -> None:
    """419 finding 1: an absent trajectory (no ATIF projector for this agent)
    is not a refusal — the trial still ends `complete`, not `failed`."""
    job, trial = await _stream_job(session, stream_task, tmp_path)
    stream_ref = _terminal_stream_without_trajectory(job, trial)

    response = await client.get(
        f"/trials/{stream_ref}/stream", headers=as_user("dev-contributor")
    )

    assert response.status_code == 200, response.text
    assert "event: complete" in response.text
    assert "event: failed" not in response.text
    assert '"trajectory":null' in response.text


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
    import ge_api.services.run_outputs as live_discovery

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

    monkeypatch.setattr(live_discovery, "list_live_streams", blocking_discovery)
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


async def test_current_attempt_failure_rereads_after_resolve(
    session, users, stream_task, tmp_path
) -> None:
    """166: `resolve_trial_stream`'s snapshot freezes before ingest commits the
    failure, so the COMPLETE branch must re-read rather than trust it."""
    job, trial = await _stream_job(session, stream_task, tmp_path)
    stream_ref = _terminal_stream(job, trial, trial_id=None)

    resolved = await resolve_trial_stream(session, CONTRIBUTOR, stream_ref)
    assert resolved is not None
    assert resolved.attempt_failure is None

    await _add_failed_attempt_trial(session, job, trial, stream_task)

    assert resolved.attempt_failure is None
    assert await current_attempt_failure(session, FINAL_TRIAL_ID, CONTRIBUTOR) == {
        "code": "agent_no_model_calls"
    }


async def test_a_shared_reader_gets_the_failure_code_and_not_its_detail(
    session, users, stream_task, tmp_path
) -> None:
    """Review, PR 1299: the trial read blanks this detail for a non-owner, and the
    stream handed it to any shared reader, now including a grader's last line."""
    job, trial = await _stream_job(session, stream_task, tmp_path)
    await _add_failed_attempt_trial(session, job, trial, stream_task)
    row = await session.get(Trial, FINAL_TRIAL_ID)
    row.harbor_payload = {
        **row.harbor_payload,
        ATTEMPT_FAILURE_KEY: {
            "phase": "verifier",
            "code": "verifier_not_scored",
            "message": "connect to 10.0.0.7 refused",
            "retryable": True,
        },
    }
    await session.flush()

    owner = await current_attempt_failure(session, FINAL_TRIAL_ID, CONTRIBUTOR)
    shared = await current_attempt_failure(session, FINAL_TRIAL_ID, REVIEWER)

    assert owner["message"] == "connect to 10.0.0.7 refused"
    assert shared == {
        "phase": "verifier",
        "code": "verifier_not_scored",
        "retryable": True,
    }


async def test_stream_emits_failed_when_attempt_failure_commits_after_resolve(
    client, session, stream_task, tmp_path, monkeypatch
) -> None:
    """166: a viewer connected before ingest finishes must still see `failed`,
    not `complete`, once the trial's failure classification lands."""
    import ge_api.routers.trials as trials_router

    job, trial = await _stream_job(session, stream_task, tmp_path)
    stream_ref = _terminal_stream(
        job, trial, state=LiveStreamState.RUNNING, trial_id=None
    )
    running = read_meta(trial)
    assert running is not None
    complete = running.model_copy(
        update={"state": LiveStreamState.COMPLETE, "trial_id": FINAL_TRIAL_ID}
    )

    async def changed_files(*_args, **_kwargs):
        yield {(object(), "watcher-ready")}
        # Ingest commits the failure after the stream already resolved.
        await _add_failed_attempt_trial(session, job, trial, stream_task)
        write_meta(trial, complete)
        yield {(object(), "meta.json")}

    monkeypatch.setattr(trials_router, "awatch", changed_files)

    response = await client.get(
        f"/trials/{stream_ref}/stream", headers=as_user("dev-contributor")
    )

    assert response.status_code == 200, response.text
    assert "event: failed" in response.text
    assert '"code":"agent_no_model_calls"' in response.text
    assert "event: complete" not in response.text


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
    initial_read = asyncio.Event()
    original_read_meta = trials_router.read_meta

    def counted_read_meta(path):
        nonlocal reads
        reads += 1
        meta = original_read_meta(path)
        if reads == 1:
            initial_read.set()
        return meta

    monkeypatch.setattr(trials_router, "read_meta", counted_read_meta)

    async def changed_files(*_args, **_kwargs):
        await initial_read.wait()
        write_meta(trial, complete)
        yield {(object(), "meta.json")}

    monkeypatch.setattr(trials_router, "awatch", changed_files)

    response = await client.get(
        f"/trials/{stream_ref}/stream", headers=as_user("dev-contributor")
    )

    assert response.status_code == 200, response.text
    assert "event: complete" in response.text
    assert reads == 2


def test_stream_openapi_declares_only_sse_response(api_app) -> None:
    operation = api_app.openapi()["paths"]["/trials/{trial_id}/stream"]["get"]

    assert set(operation["responses"]["200"]["content"]) == {"text/event-stream"}


async def test_a_job_notice_seals_the_local_stream_when_the_watcher_is_deaf(
    client, session, users, stream_task, tmp_path, monkeypatch
) -> None:
    """macOS watchers can go quiet: the worker seals the trial's files, then commits the
    job, and that committed `job:<id>` notice (no timer) re-reads the meta (414)."""
    import ge_api.routers.trials as trials_router
    from ge_api.services.worker_wakes import LIVE_CHANNEL, worker_wakes

    job, trial = await _stream_job(session, stream_task, tmp_path)
    stream_ref = _terminal_stream(job, trial, state=LiveStreamState.RUNNING)
    running = read_meta(trial)
    assert running is not None
    complete = running.model_copy(update={"state": LiveStreamState.COMPLETE})
    initial_read = asyncio.Event()
    original_read_meta = trials_router.read_meta

    def read_then_announce(path):
        """Read the meta, then tell the test the open read is done."""
        meta = original_read_meta(path)
        initial_read.set()
        return meta

    monkeypatch.setattr(trials_router, "read_meta", read_then_announce)

    async def deaf_watcher(*_args, stop_event, **_kwargs):
        """A watcher that reports no change and ends when the stream stops it."""
        await stop_event.wait()
        yield set()

    monkeypatch.setattr(trials_router, "awatch", deaf_watcher)

    request = asyncio.create_task(
        client.get(f"/trials/{stream_ref}/stream", headers=as_user("dev-contributor"))
    )
    await asyncio.wait_for(initial_read.wait(), timeout=10)
    write_meta(trial, complete)  # the worker seals; the watcher says nothing
    worker_wakes.receive(None, 0, LIVE_CHANNEL, f"job:{job.job_id}")
    response = await asyncio.wait_for(request, timeout=10)

    assert response.status_code == 200, response.text
    assert "event: complete" in response.text
    assert '"message":"authoritative answer"' in response.text


async def test_the_local_stream_asks_the_watcher_for_no_timeouts(
    client, session, users, stream_task, tmp_path, monkeypatch
) -> None:
    """A watcher timeout is a poll: the stream waits on a change, not on a tick."""
    import ge_api.routers.trials as trials_router

    job, trial = await _stream_job(session, stream_task, tmp_path)
    stream_ref = _terminal_stream(job, trial, state=LiveStreamState.COMPLETE)
    asked: dict[str, object] = {}

    async def watcher(*_args, **kwargs):
        """Record what the stream asks the watcher for, then report nothing."""
        asked.update(kwargs)
        await kwargs["stop_event"].wait()
        yield set()

    monkeypatch.setattr(trials_router, "awatch", watcher)

    response = await client.get(
        f"/trials/{stream_ref}/stream", headers=as_user("dev-contributor")
    )

    assert response.status_code == 200, response.text
    assert "rust_timeout" not in asked and "yield_on_timeout" not in asked


async def test_a_cancelled_idle_local_stream_closes_its_watch(
    client, session, users, stream_task, tmp_path, monkeypatch
) -> None:
    """1794: a request cancelled while its local stream idles ends, not passing each
    cancel to a watcher that swallows it; a stream that never ends fails at a bound."""
    import ge_api.routers.trials as trials_router
    from ge_api.services.trial_stream import TrialStreamWakes

    job, trial = await _stream_job(session, stream_task, tmp_path)
    stream_ref = _terminal_stream(job, trial, state=LiveStreamState.RUNNING)
    idle = asyncio.Event()
    released = asyncio.Event()
    stops: list[asyncio.Event] = []
    swallowed = 0
    original_until_woken = TrialStreamWakes.until_woken

    async def until_woken(self, *also):
        """Say the stream is idle, then wait as it does."""
        idle.set()
        await original_until_woken(self, *also)

    # Review (PR 1834): not the real awatch, whose spin nothing in the loop can stop.
    # Its stop event is exercised unpatched by the streams in
    # test_private_execution_streams_require_owner_before_output_reads.
    async def swallowing_watcher(*_args, stop_event=None, **_kwargs):
        """awatch after its 5 s tick: it swallows each cancel and starts a new pass, and
        ends only when a pass reads its stop event without being cancelled."""
        nonlocal swallowed
        if stop_event is not None:
            stops.append(stop_event)
        while not released.is_set():
            try:
                await (stop_event or released).wait()
                await asyncio.sleep(0)  # the next pass starts before it reads the stop
                return
            except asyncio.CancelledError:
                swallowed += 1
        yield set()

    monkeypatch.setattr(TrialStreamWakes, "until_woken", until_woken)
    monkeypatch.setattr(trials_router, "awatch", swallowing_watcher)
    request = asyncio.create_task(
        client.get(f"/trials/{stream_ref}/stream", headers=as_user("dev-contributor"))
    )
    await asyncio.wait_for(idle.wait(), timeout=10)
    request.cancel()
    # asyncio.wait, unlike wait_for, returns at its timeout without awaiting the cancel.
    closed, _ = await asyncio.wait({request}, timeout=10)
    if not closed:
        released.set()  # end the watcher, so a failure here does not hang teardown
        for stop in stops:
            stop.set()
        await asyncio.wait({request}, timeout=10)

    assert closed, f"the stream never closed; its watcher swallowed {swallowed} cancels"
    assert request.cancelled()


async def test_a_watch_error_at_close_does_not_replace_a_held_cancel() -> None:
    """1794: a watch that fails as it stops must not replace the cancel the closing
    stream held back from it."""
    from ge_api.routers.trials import _close_watch

    stop = asyncio.Event()

    async def failing_watch():
        """A watch that fails a few loop passes after it is stopped."""
        await stop.wait()
        for _ in range(3):
            await asyncio.sleep(0)
        raise OSError("watched folder vanished")
        yield set()

    watcher = failing_watch()
    next_change = asyncio.create_task(anext(watcher))
    closing = asyncio.create_task(_close_watch(watcher, next_change, stop))
    await asyncio.sleep(0)  # the close is now waiting for the watch to end
    closing.cancel()
    done, _ = await asyncio.wait({closing}, timeout=10)

    assert done, "the close never ended"
    assert closing.cancelled(), f"the held cancel was lost to {closing.exception()!r}"


async def test_every_cancel_while_a_watch_closes_is_held_until_it_ends() -> None:
    """1794: a closing response cancels the stream again on each loop pass; no later
    cancel may abandon the watch before it ends, and the close then raises one."""
    from ge_api.routers.trials import _close_watch

    stop = asyncio.Event()
    ended = asyncio.Event()

    async def slow_watch():
        """A watch that ends a few loop passes after it is stopped."""
        await stop.wait()
        for _ in range(5):
            await asyncio.sleep(0)
        ended.set()
        return
        yield set()

    watcher = slow_watch()
    next_change = asyncio.create_task(anext(watcher))
    closing = asyncio.create_task(_close_watch(watcher, next_change, stop))
    await asyncio.sleep(0)  # the close is now waiting for the watch to end
    for _ in range(3):
        closing.cancel()
        await asyncio.sleep(0)
    done, _ = await asyncio.wait({closing}, timeout=10)

    assert done, "the close never ended"
    assert ended.is_set(), "a later cancel abandoned the watch before it ended"
    assert closing.cancelled()


async def test_a_status_change_on_an_unrelated_job_does_not_wake_a_quiet_stream(
    client, session, users, stream_task, tmp_path, monkeypatch
) -> None:
    """Every job status change announces `job:<id>`, so an unscoped stream would
    reauthorize on all of them: this one hears only its own viewer, job and task."""
    import ge_api.routers.trials as trials_router
    from ge_api.services.trial_stream import TrialStreamWakes
    from ge_api.services.worker_wakes import LIVE_CHANNEL, worker_wakes

    job, trial = await _stream_job(session, stream_task, tmp_path)
    stream_ref = _terminal_stream(job, trial, state=LiveStreamState.RUNNING)
    running = read_meta(trial)
    assert running is not None
    complete = running.model_copy(update={"state": LiveStreamState.COMPLETE})
    scoped = asyncio.Event()
    keys: list[UUID] = []
    original_identify = TrialStreamWakes.identify

    def identify(self, subjects):
        """Scope the stream's hints, then record its key and say it is scoped."""
        original_identify(self, subjects)
        keys.append(self.key)
        scoped.set()

    monkeypatch.setattr(TrialStreamWakes, "identify", identify)

    async def deaf_watcher(*_args, stop_event, **_kwargs):
        """A watcher that reports no change and ends when the stream stops it."""
        await stop_event.wait()
        yield set()

    monkeypatch.setattr(trials_router, "awatch", deaf_watcher)
    request = asyncio.create_task(
        client.get(f"/trials/{stream_ref}/stream", headers=as_user("dev-contributor"))
    )
    await asyncio.wait_for(scoped.wait(), timeout=10)

    def woken() -> bool:
        """Whether a hint is waiting for this stream."""
        return any(event.is_set() for event in command_wakes.streams[keys[0]])

    command_wakes.receive(None, 0, COMMAND_CHANNEL, f"job:{uuid4()}")
    command_wakes.receive(None, 0, COMMAND_CHANNEL, f"task:{uuid4()}")
    command_wakes.receive(None, 0, COMMAND_CHANNEL, f"benchmark:{uuid4()}")
    assert not woken(), "a hint about another job, task or benchmark woke the stream"
    command_wakes.receive(None, 0, COMMAND_CHANNEL, f"job:{job.job_id}")
    assert woken(), "its own job's hint must wake it"

    write_meta(trial, complete)
    worker_wakes.receive(None, 0, LIVE_CHANNEL, f"job:{job.job_id}")
    response = await asyncio.wait_for(request, timeout=10)
    assert response.status_code == 200, response.text
    assert "event: complete" in response.text


@pytest.mark.parametrize(
    "reference_kind", ["live", "uuid", "retained-live", "retained-uuid"]
)
@pytest.mark.parametrize("private", [False, True])
@pytest.mark.parametrize("viewer", ["dev-contributor", "dev-admin"])
async def test_private_execution_streams_require_owner_before_output_reads(
    client,
    session,
    users,
    stream_task,
    tmp_path,
    monkeypatch,
    reference_kind,
    private,
    viewer,
):
    """Both reference forms enforce frozen job and retained trial privacy before I/O."""
    from ge_api.services import trial_stream

    job, trial_dir = await _stream_job(session, stream_task, tmp_path)
    reference = _terminal_stream(job, trial_dir)
    if private and not reference_kind.startswith("retained"):
        job.harbor_job_config = {"skill_overlay": {"owner_only": True}}
    if reference_kind != "live":
        session.add(Job(job_id=job.job_id, harbor_payload={}, n_total_trials=1))
        session.add(
            Trial(
                trial_id=FINAL_TRIAL_ID,
                job_id=job.job_id,
                trial_name=trial_dir.name,
                task_id=stream_task.task_id,
                task_name=stream_task.qualified_name,
                agent_name="codex",
                submitted_by=job.submitted_by,
                owner_only=private,
                credential_source=CredentialSource.UNKNOWN,
                harbor_payload={},
            )
        )
    await session.flush()
    if reference_kind.endswith("uuid"):
        reference = str(FINAL_TRIAL_ID)
    denied = private and viewer != job.submitted_by
    if denied:

        async def no_output(*args, **kwargs):
            """Authorization must refuse before opening relay or local artifacts."""
            pytest.fail("opened private execution output for another admin")

        monkeypatch.setattr(trial_stream, "_open_relay", no_output)
    response = await client.get(f"/trials/{reference}/stream", headers=as_user(viewer))
    assert response.status_code == (404 if denied else 200), response.text
    if not denied:
        assert "authoritative answer" in response.text

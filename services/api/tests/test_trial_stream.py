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
from ge_api.services.trial_stream import current_attempt_failure, resolve_trial_stream
from ge_api.services.trial_stream_auth_cache import (
    TrialStreamAuthorizationCache,
    trial_stream_authorization_cache,
)
from ge_api.services.visibility import grant_share, revoke_share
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


async def test_cache_rechecks_when_invalidated_during_check() -> None:
    cache = TrialStreamAuthorizationCache(ttl_seconds=30)
    key = ("dev-reviewer", uuid4())
    first_check_started = asyncio.Event()
    release_first_check = asyncio.Event()
    checks = 0

    async def check() -> bool:
        nonlocal checks
        checks += 1
        if checks == 1:
            first_check_started.set()
            await release_first_check.wait()
            return True
        return False

    authorization = asyncio.create_task(cache.authorize(key, check))
    await first_check_started.wait()
    cache.invalidate_key(key)
    release_first_check.set()

    assert not await authorization
    assert checks == 2
    assert not await cache.authorize(key, check)
    assert checks == 2


async def test_key_invalidation_does_not_restart_unrelated_check() -> None:
    cache = TrialStreamAuthorizationCache(ttl_seconds=30)
    pending_key = ("dev-reviewer", uuid4())
    invalidated_key = ("dev-reviewer", uuid4())
    check_started = asyncio.Event()
    release_check = asyncio.Event()
    unexpected_recheck = asyncio.Event()
    checks = 0

    async def check() -> bool:
        nonlocal checks
        checks += 1
        if checks == 1:
            check_started.set()
            await release_check.wait()
        else:
            await unexpected_recheck.wait()
        return True

    authorization = asyncio.create_task(cache.authorize(pending_key, check))
    await check_started.wait()
    cache.invalidate_key(invalidated_key)
    release_check.set()

    assert await asyncio.wait_for(authorization, timeout=1)
    assert checks == 1
    assert cache._in_flight == {}


@pytest.fixture
async def client(api_app, session):
    """Shadows `ge_api.testing.client`: also wires `app.state.sessionmaker`
    to the fixture `session` (166), since a second, uncommitted connection
    can never see this test's writes -- only the shared session can."""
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


async def test_terminal_stream_bounds_the_raw_fallback_in_aggregate(
    client, session, users, stream_task, tmp_path, monkeypatch
) -> None:
    """Thousands of individually small steps, or a huge `agent.extra`, must not
    add up to an unbounded terminal event (PR 243, Codex + CodeRabbit)."""
    import ge_api.services.trial_artifacts as trial_artifacts_module

    monkeypatch.setattr(trial_artifacts_module, "MAX_FALLBACK_TOTAL_CHARS", 20_000)
    monkeypatch.setattr(trial_artifacts_module, "MAX_FALLBACK_STEP_CHARS", 500)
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
    assert len(complete) < 25_000
    assert "STEP-1 " in complete
    assert "STEP-2000 " not in complete
    assert "more steps not shown" in complete
    assert "EXTRA-eeee" in complete and "e" * 5_000 not in complete
    assert "METRIC-mmm" in complete and "m" * 5_000 not in complete


async def test_projected_terminal_document_is_bounded_in_aggregate(
    client, session, users, stream_task, tmp_path, monkeypatch
) -> None:
    """Many individually bounded projected turns, plus sealed metadata, still
    cannot make a multi-megabyte terminal event (PR 243, Codex/Greptile/Macroscope)."""
    import ge_api.services.trial_artifacts as trial_artifacts_module

    monkeypatch.setattr(trial_artifacts_module, "MAX_ARTIFACT_BYTES", 10)
    monkeypatch.setattr(trial_artifacts_module, "MAX_FALLBACK_TOTAL_CHARS", 30_000)
    monkeypatch.setattr(trial_artifacts_module, "MAX_FALLBACK_STEP_CHARS", 500)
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
    assert len(complete) < 40_000
    assert "TURN-1 " in complete
    assert "TURN-500 " not in complete
    assert "more steps not shown" in complete
    assert "EXTRA-eeee" in complete and "e" * 5_000 not in complete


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


async def test_terminal_stream_bounds_the_raw_fallback_when_projection_fails(
    client, session, users, stream_task, tmp_path, monkeypatch
) -> None:
    """No projection (unprojectable transcript) must still never ship an
    unbounded single-line document over the SSE terminal event (PR 243)."""
    import ge_api.services.trial_artifacts as trial_artifacts_module
    from ge_core.codex_projection import MAX_SUPPORTED_OVERSIZED_LINE_BYTES

    monkeypatch.setattr(trial_artifacts_module, "MAX_ARTIFACT_BYTES", 10)
    monkeypatch.setattr(trial_artifacts_module, "MAX_FALLBACK_STEP_CHARS", 1_000)
    job, trial = await _stream_job(session, stream_task, tmp_path)
    (trial / "agent").mkdir(parents=True)
    (trial / "agent" / "goose.txt").write_text(
        '{"type":"message","message":{"id":"g","role":"assistant","created":1,'
        '"content":[{"type":"text","text":"'
        + "x" * (MAX_SUPPORTED_OVERSIZED_LINE_BYTES + 1)
        + '"}]}}\n'
    )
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
    assert huge not in response.text
    assert nested not in response.text
    assert "RAW-zzz" in response.text
    assert "ARG-yyy" in response.text
    assert "more characters not shown" in response.text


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
    client, session, users, stream_task, tmp_path
) -> None:
    """457: the docker lane removes its folder after the ship; a connection
    open at that moment closes `complete` from the database, never `failed`."""
    job, trial = await _stream_job(session, stream_task, tmp_path)
    stream_ref = _terminal_stream(job, trial, state=LiveStreamState.RUNNING)
    session.add(Job(job_id=job.job_id, n_total_trials=1))
    await session.flush()

    open_stream = asyncio.create_task(
        client.get(
            f"/trials/{stream_ref}/stream",
            headers={**as_user("dev-contributor"), "Last-Event-ID": "2"},
        )
    )
    await asyncio.sleep(0.2)
    assert not open_stream.done()

    # The worker's terminal pass: ingested, acked, folder shipped and gone.
    session.add(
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
    job.status = RunStatus.SUCCEEDED
    await session.flush()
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
    assert await current_attempt_failure(session, FINAL_TRIAL_ID) == {
        "code": "agent_no_model_calls"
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


async def test_stream_notices_a_seal_the_file_watcher_never_reported(
    client, session, users, stream_task, tmp_path, monkeypatch
) -> None:
    """macOS watchers go quiet (mise.toml forces polling for the dev API); a
    quiet tick must re-read the meta or a sealed stream stays open (414)."""
    import ge_api.routers.trials as trials_router

    job, trial = await _stream_job(session, stream_task, tmp_path)
    stream_ref = _terminal_stream(job, trial, state=LiveStreamState.RUNNING)
    running = read_meta(trial)
    assert running is not None
    complete = running.model_copy(update={"state": LiveStreamState.COMPLETE})

    async def deaf_watcher(*_args, **_kwargs):
        yield set()  # a timeout tick: nothing reported
        write_meta(trial, complete)  # the worker seals; the watcher says nothing
        for _ in range(2 * trials_router._QUIET_TICKS_BEFORE_REREAD):
            yield set()

    monkeypatch.setattr(trials_router, "awatch", deaf_watcher)

    response = await client.get(
        f"/trials/{stream_ref}/stream", headers=as_user("dev-contributor")
    )

    assert response.status_code == 200, response.text
    assert "event: complete" in response.text
    assert '"message":"authoritative answer"' in response.text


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

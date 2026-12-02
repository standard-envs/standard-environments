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
from ge_api.testing import HANG_GUARD_S, as_user, write_bundle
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


async def _stream_job(session, task: Task, tmp_path: Path, *, run_folder: bool = False):
    """A running docker job with one live trial; *run_folder* puts its output where the
    lane writes it, `<run folder>/jobs/<job_id>`, so `local_run_folder` finds it."""
    job_id = uuid4()
    root = tmp_path / str(job_id) if run_folder else tmp_path
    output = root / "jobs" / str(job_id)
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




_GOOSE_FIXTURE = (
    Path(__file__).parents[3]
    / "packages"
    / "ge-core"
    / "tests"
    / "fixtures"
    / "goose-1.49-stream.jsonl"
)






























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





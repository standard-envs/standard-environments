"""457, 2304: an open local stream on the real folder watch, each row committed as the
worker commits it and the stream reading through its own sessions."""

from __future__ import annotations

import asyncio
import shutil
import threading
from collections.abc import AsyncIterator

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_trial_stream import FINAL_TRIAL_ID, _stream_job, _terminal_stream
from test_trial_stream import stream_task as stream_task  # noqa: F401
from watchfiles import Change

from ge_api.db.session import SESSION_AUTOFLUSH
from ge_api.db.tables import Job, Trial
from ge_api.deps import get_session
from ge_api.services.run_outputs import local_run_folder
from ge_api.testing import as_user
from ge_core.live_trajectory import (
    LiveStreamMeta,
    LiveStreamState,
    append_step,
    live_directory,
    write_meta,
)
from ge_core.models.market import CredentialSource
from ge_core.ports.runner import RunStatus


@pytest.fixture
async def session(isolated_engine) -> AsyncIterator[AsyncSession]:
    """Setup commits in a disposable database, so every connection reads it (2126)."""
    async with AsyncSession(
        isolated_engine, expire_on_commit=False, autoflush=SESSION_AUTOFLUSH
    ) as db:
        yield db


@pytest.fixture
async def client(api_app, isolated_engine) -> AsyncIterator[httpx.AsyncClient]:
    """Requests and the stream open their own sessions, as in production."""
    api_app.dependency_overrides.pop(get_session, None)
    api_app.state.sessionmaker = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=SESSION_AUTOFLUSH
    )
    transport = httpx.ASGITransport(app=api_app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as http_client:
        yield http_client


def _signal_first_read(monkeypatch) -> threading.Event:
    """Set once the stream's first meta read returns; it starts its watch before that
    read, so a change made after the signal can only reach it through the watch."""
    import ge_api.routers.trials as trials_router

    read = threading.Event()
    real_read_meta = trials_router.read_meta

    def read_and_signal(trial_dir):
        """The stream's own read, then the signal."""
        meta = real_read_meta(trial_dir)
        read.set()
        return meta

    monkeypatch.setattr(trials_router, "read_meta", read_and_signal)
    return read


async def test_an_open_local_stream_closes_from_the_database_once_the_folder_ships(
    client, session, users, stream_task, tmp_path, monkeypatch
) -> None:
    """457, 2304: once the docker lane removes its run folder after the ship, an open
    connection closes `complete` from the database, never `failed` or at a timeout."""
    job, trial = await _stream_job(session, stream_task, tmp_path, run_folder=True)
    stream_ref = _terminal_stream(job, trial, state=LiveStreamState.RUNNING)
    session.add(Job(job_id=job.job_id, n_total_trials=1))
    await session.commit()
    first_read = _signal_first_read(monkeypatch)

    open_stream = asyncio.create_task(
        client.get(
            f"/trials/{stream_ref}/stream",
            headers={**as_user("dev-contributor"), "Last-Event-ID": "2"},
        )
    )
    assert await asyncio.to_thread(first_read.wait, 10)
    assert not open_stream.done()

    # The worker's terminal pass: ingested and acked, then the folder shipped and gone.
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
    await session.commit()
    run_folder = local_run_folder(job)
    assert run_folder is not None
    shutil.rmtree(run_folder)

    response = await asyncio.wait_for(open_stream, timeout=10)

    assert response.status_code == 200, response.text
    assert "live preview unavailable" not in response.text
    assert 'event: complete\ndata: {"state":"complete"' in response.text
    assert '"trajectory":null' in response.text


async def test_an_open_local_stream_sends_the_step_the_lane_appends(
    client, session, users, stream_task, tmp_path, monkeypatch
) -> None:
    """2304: a step and state the lane writes into the trial's live folder wake an open
    stream through the folder watch alone, with no `job:<id>` notice."""
    job, trial = await _stream_job(session, stream_task, tmp_path, run_folder=True)
    stream_ref = _terminal_stream(job, trial, state=LiveStreamState.RUNNING)
    session.add(Job(job_id=job.job_id, n_total_trials=1))
    await session.commit()
    first_read = _signal_first_read(monkeypatch)

    open_stream = asyncio.create_task(
        client.get(
            f"/trials/{stream_ref}/stream",
            headers={**as_user("dev-contributor"), "Last-Event-ID": "2"},
        )
    )
    assert await asyncio.to_thread(first_read.wait, 10)
    assert not open_stream.done()

    append_step(
        trial,
        {
            "step_id": 3,
            "timestamp": "2026-08-19T19:02:27Z",
            "source": "agent",
            "message": "live answer",
        },
    )
    write_meta(
        trial,
        LiveStreamMeta(
            stream_ref=stream_ref,
            trial_name=trial.name,
            agent_name="codex",
            model_name="gpt-5.2",
            state=LiveStreamState.COMPLETE,
            last_step_id=3,
            trial_id=FINAL_TRIAL_ID,
        ),
    )

    response = await asyncio.wait_for(open_stream, timeout=10)

    assert response.status_code == 200, response.text
    assert "id: 3\nevent: step" in response.text
    assert '"message":"live answer"' in response.text
    assert "event: complete" in response.text


def test_the_trial_watch_keeps_only_live_files_and_the_run_folder(
    tmp_path, monkeypatch
) -> None:
    """2304: the stream watches the live folder and the run folder's parent, flat, and
    keeps live files and the run folder, never the trial's other files or a sibling."""
    import ge_api.routers.trials as trials_router

    asked: dict[str, object] = {}

    def recording_awatch(*paths, **kwargs):
        """Record the folders and options the stream asks the watcher for."""
        asked.update(kwargs, paths=paths)

    monkeypatch.setattr(trials_router, "awatch", recording_awatch)
    run_folder = tmp_path / "job-a"
    trial = run_folder / "jobs" / "job-a" / "widget__live"
    live = live_directory(trial)
    live.mkdir(parents=True)

    trials_router._trial_folder_watch(trial, run_folder, asyncio.Event())
    kept = asked["watch_filter"]

    assert asked["paths"] == (live, tmp_path)
    assert asked["recursive"] is False
    assert kept(Change.modified, str(live / "steps.jsonl"))
    assert kept(Change.deleted, str(run_folder))
    assert not kept(Change.added, str(trial / "agent" / "codex.txt"))
    assert not kept(Change.deleted, str(tmp_path / "job-b"))


async def test_a_folder_that_ships_before_the_watch_starts_still_closes_complete(
    client, session, users, stream_task, tmp_path, monkeypatch
) -> None:
    """2304: a ship between the stream's resolve and its watch start fails the watch,
    and the stream still closes `complete` from the database."""
    import ge_api.routers.trials as trials_router

    job, trial = await _stream_job(session, stream_task, tmp_path, run_folder=True)
    stream_ref = _terminal_stream(job, trial, state=LiveStreamState.RUNNING)
    session.add(Job(job_id=job.job_id, n_total_trials=1))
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
    await session.commit()
    real_watch = trials_router._trial_folder_watch

    def ship_then_watch(trial_dir, run_folder, stop):
        """The worker removes the run folder after the resolve, before the watch."""
        shutil.rmtree(run_folder)
        return real_watch(trial_dir, run_folder, stop)

    monkeypatch.setattr(trials_router, "_trial_folder_watch", ship_then_watch)

    response = await asyncio.wait_for(
        client.get(
            f"/trials/{stream_ref}/stream",
            headers={**as_user("dev-contributor"), "Last-Event-ID": "2"},
        ),
        timeout=10,
    )

    assert response.status_code == 200, response.text
    assert 'event: complete\ndata: {"state":"complete"' in response.text
    assert '"trajectory":null' in response.text

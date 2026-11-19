"""457: an open local stream closes once the docker lane's folder ships, each row
committed as the worker commits it and the stream reading through its own sessions."""

from __future__ import annotations

import asyncio
import shutil
from collections.abc import AsyncIterator

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_trial_stream import FINAL_TRIAL_ID, _stream_job, _terminal_stream
from test_trial_stream import stream_task as stream_task  # noqa: F401

from ge_api.db.session import SESSION_AUTOFLUSH
from ge_api.db.tables import Job, Trial
from ge_api.deps import get_session
from ge_api.services.run_outputs import local_run_folder
from ge_api.testing import as_user
from ge_core.live_trajectory import LiveStreamState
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


async def test_an_open_local_stream_closes_from_the_database_once_the_folder_ships(
    client, session, users, stream_task, tmp_path
) -> None:
    """457, 2304: once the docker lane removes its run folder after the ship, an open
    connection closes `complete` from the database, never `failed` or at a timeout."""
    job, trial = await _stream_job(session, stream_task, tmp_path, run_folder=True)
    stream_ref = _terminal_stream(job, trial, state=LiveStreamState.RUNNING)
    session.add(Job(job_id=job.job_id, n_total_trials=1))
    await session.commit()

    open_stream = asyncio.create_task(
        client.get(
            f"/trials/{stream_ref}/stream",
            headers={**as_user("dev-contributor"), "Last-Event-ID": "2"},
        )
    )
    await asyncio.sleep(0.2)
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

"""Studio load outcomes belong to PostgreSQL across independent process handles."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload

from ge_api.db.tables import EndpointModel, ModelEndpoint, User
from ge_api.services import studio_control as control
from ge_api.services.live_changes import LIVE_CHANNEL
from ge_api.services.worker_wakes import worker_wakes
from ge_core.adapters.local_secrets import LocalFileSecretStore
from ge_core.adapters.self_hosted_probe import HttpResponse
from ge_core.adapters.studio_control import StudioLoadOptions
from ge_core.config import Settings
from ge_core.models.self_hosted import EndpointAccess, EndpointStatus, ServerKind
from ge_core.ports.identity import Role


@pytest.fixture(autouse=True)
def _studio_listener_available():
    """Make load cancellation available and disconnect it after each scenario."""
    worker_wakes.resync()
    try:
        yield
    finally:
        worker_wakes.disconnect()


class StudioServer:
    """Serve a deterministic failed load and idle live Studio snapshots."""

    def __init__(self) -> None:
        """Record load dispatches separately from read-only snapshots."""
        self.loads = 0
        self.progress = {"phase": None}

    async def request(self, method: str, url: str, **kwargs) -> HttpResponse:
        """Expose a failure that cannot be reconstructed from Studio's idle state."""
        del kwargs
        if method == "POST" and url.endswith("/v1/load"):
            self.loads += 1
            return HttpResponse(500, b'{"error":{"message":"GPU memory exhausted"}}')
        if url.endswith("/v1/status"):
            body = {"active_model": None, "model_identifier": None, "loaded": []}
        elif url.endswith("/v1/load-progress"):
            body = self.progress
        else:
            body = {}
        return HttpResponse(200, json.dumps(body).encode())


class StudioResolver:
    """Keep the fixture's public destination deterministic without DNS."""

    async def resolve(self, host: str) -> tuple[str, ...]:
        """Return a public address accepted by production target validation."""
        del host
        return ("1.1.1.1",)


class AfterTheLease(datetime):
    """A clock already past every Studio load lease, so a lease reads as lapsed."""

    @classmethod
    def now(cls, tz=None):
        """Return the real time moved beyond the longest lease a load is given."""
        return datetime.now(tz) + timedelta(seconds=control._SETTINGS_LEASE_SECONDS + 1)


async def _seed(factory) -> tuple[UUID, str]:
    """Commit the owner and endpoint before separate process sessions use them."""
    owner = f"studio-owner-{uuid4().hex}"
    alias = f"sh-{uuid4().hex[:8]}-qwen"
    async with factory() as session:
        session.add(User(user_id=owner, role=Role.CONTRIBUTOR, display_name="Owner"))
        await session.flush()
        endpoint = ModelEndpoint(
            user_id=owner,
            label="Studio load jobs",
            access=EndpointAccess.PUBLIC_URL,
            public_url="https://studio.example.com",
            status=EndpointStatus.CONNECTED,
            server_kind=ServerKind.UNSLOTH_STUDIO,
        )
        session.add(endpoint)
        await session.flush()
        session.add(
            EndpointModel(
                endpoint_id=endpoint.endpoint_id,
                model_id="unsloth/qwen",
                display_name="Qwen",
                gateway_alias=alias,
                loaded=False,
                seen_at=datetime.now(UTC),
            )
        )
        await session.commit()
        return endpoint.endpoint_id, alias


async def _endpoint(session: AsyncSession, endpoint_id: UUID) -> ModelEndpoint:
    """Read the same endpoint afresh as an independent API or worker process."""
    endpoint = await session.scalar(
        sa.select(ModelEndpoint)
        .options(selectinload(ModelEndpoint.models), selectinload(ModelEndpoint.slot))
        .where(ModelEndpoint.endpoint_id == endpoint_id)
    )
    assert endpoint is not None
    return endpoint


async def test_studio_load_status_shared_between_api_and_worker(
    isolated_engine, tmp_path
) -> None:
    """A second process must report the first process's failure, identity and error."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    endpoint_id, alias = await _seed(factory)
    store = LocalFileSecretStore(tmp_path / "secrets")
    settings = Settings(_env_file=None)
    server = StudioServer()
    api_jobs = {}
    async with factory() as session:
        job = await control.begin_load(
            session,
            store,
            settings,
            StudioResolver(),
            server,
            None,
            await _endpoint(session, endpoint_id),
            alias,
            StudioLoadOptions(4096, 1),
            jobs=api_jobs,
            sessionmaker=factory,
        )
        assert api_jobs == {}
        await session.commit()
        task = api_jobs[endpoint_id]
    assert isinstance(task, asyncio.Task)
    await asyncio.wait_for(task, timeout=10)
    async with factory() as reader:
        view = await control.progress(
            reader,
            store,
            settings,
            StudioResolver(),
            server,
            await _endpoint(reader, endpoint_id),
            alias,
        )
    assert server.loads == 1
    assert view.state == "failed"
    assert view.job is not None
    assert view.job.error == "GPU memory exhausted"
    assert view.job.load_request_id == job.load_request_id


@pytest.fixture
async def studio(isolated_engine, tmp_path) -> SimpleNamespace:
    """Give independent sessions committed endpoint data and a controllable Studio."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    endpoint_id, alias = await _seed(factory)
    return SimpleNamespace(
        engine=isolated_engine,
        factory=factory,
        endpoint_id=endpoint_id,
        alias=alias,
        store=LocalFileSecretStore(tmp_path / "secrets"),
        settings=Settings(_env_file=None),
        resolver=StudioResolver(),
        server=StudioServer(),
        proxy=None,
    )


async def _reserve(studio, session, jobs, *, started_by_worker=False):
    """Reserve through the production API service inside a caller-owned transaction."""
    return await control.begin_load(
        session,
        studio.store,
        studio.settings,
        studio.resolver,
        studio.server,
        studio.proxy,
        await _endpoint(session, studio.endpoint_id),
        studio.alias,
        StudioLoadOptions(4096, 1),
        started_by_worker=started_by_worker,
        jobs=jobs,
        sessionmaker=studio.factory,
    )


async def _start(studio, jobs, *, started_by_worker=False):
    """Reserve a load and commit before its process-local task may dispatch."""
    async with studio.factory() as session:
        job = await _reserve(studio, session, jobs, started_by_worker=started_by_worker)
        assert studio.endpoint_id not in jobs
        await session.commit()
        return job


async def _progress(studio):
    """Read progress in a fresh process session without task handles."""
    async with studio.factory() as session:
        return await control.progress(
            session,
            studio.store,
            studio.settings,
            studio.resolver,
            studio.server,
            await _endpoint(session, studio.endpoint_id),
            studio.alias,
        )


async def _outcome(studio, jobs):
    """Ask worker admission about the same unloaded alias after a restart."""
    from ge_worker.studio_admission import _studio_load_outcome

    async with studio.factory() as session:
        outcome = await _studio_load_outcome(
            session,
            endpoint_id=studio.endpoint_id,
            gateway_alias=studio.alias,
            model_name="Qwen",
            label="Studio load jobs",
            endpoint_in_use=False,
            store=studio.store,
            settings=studio.settings,
            resolver=studio.resolver,
            transport=studio.server,
            proxy=None,
            sessionmaker=studio.factory,
            jobs=jobs,
        )
        await session.commit()
        return outcome


async def test_studio_load_outcome_survives_restart(studio) -> None:
    """A terminal failure remains visible to repeated restarted worker readers."""
    jobs = {}
    started = await _start(studio, jobs, started_by_worker=True)
    task = jobs[studio.endpoint_id]
    assert isinstance(task, asyncio.Task)
    await asyncio.wait_for(task, timeout=10)
    jobs.clear()
    for _ in range(2):
        outcome = await _outcome(studio, {})
        assert outcome.failed
        assert "GPU memory exhausted" in outcome.reason
        view = await _progress(studio)
        assert view.state == "failed"
        assert view.job.load_request_id == started.load_request_id
    assert studio.server.loads == 1


async def test_expired_lease_reports_interrupted_without_duplicate_load(studio) -> None:
    """Expired reads report interruption; admission starts one new fenced request."""
    from ge_api.db.tables.studio_load_jobs import StudioLoadJob

    studio.server = HeldStudioServer()
    old_jobs, new_jobs = {}, {}
    old = await _start(studio, old_jobs)
    old_task = old_jobs[studio.endpoint_id]
    new_task = None
    try:
        assert await asyncio.wait_for(studio.server.started.get(), timeout=10) == 0
        expiry = datetime.now(UTC) - timedelta(seconds=1)
        async with studio.factory() as writer:
            endpoint = await writer.get(ModelEndpoint, studio.endpoint_id)
            endpoint.studio_load_expires_at = expiry
            await writer.commit()
        for _ in range(2):
            view = await _progress(studio)
            assert view.state == "failed"
            assert "interrupted" in view.job.error.lower()
            assert view.job.load_request_id == old.load_request_id
        async with studio.factory() as reader:
            row = await reader.get(StudioLoadJob, studio.endpoint_id)
            endpoint = await reader.get(ModelEndpoint, studio.endpoint_id)
            assert row.state == "loading"
            assert row.started_at == old.started_at
            assert endpoint.studio_load_expires_at == expiry
        assert studio.server.loads == 1
        outcome = await _outcome(studio, new_jobs)
        assert not outcome.failed
        new_task = new_jobs[studio.endpoint_id]
        assert await asyncio.wait_for(studio.server.started.get(), timeout=10) == 1
        joined = await _outcome(studio, {})
        assert not joined.failed
        async with studio.factory() as writer:
            row = await writer.get(StudioLoadJob, studio.endpoint_id)
            endpoint = await writer.get(ModelEndpoint, studio.endpoint_id)
            new_request_id, lease = row.load_request_id, endpoint.studio_load_expires_at
            assert new_request_id != old.load_request_id
            assert row.state == "loading"
            await writer.execute(
                sa.update(EndpointModel)
                .where(EndpointModel.endpoint_id == studio.endpoint_id)
                .values(loaded=True)
            )
            await writer.commit()
        assert studio.server.loads == 2
        studio.server.release[0].set()
        await asyncio.wait_for(old_task, timeout=10)
        async with studio.factory() as reader:
            row = await reader.get(StudioLoadJob, studio.endpoint_id)
            endpoint = await reader.get(ModelEndpoint, studio.endpoint_id)
            assert row.load_request_id == new_request_id
            assert row.state == "loading"
            assert row.error is None
            assert endpoint.studio_load_expires_at == lease
            assert (
                await reader.scalar(
                    sa.select(EndpointModel.loaded).where(
                        EndpointModel.endpoint_id == studio.endpoint_id
                    )
                )
                is True
            )
    finally:
        studio.server.release[0].set()
        studio.server.release[1].set()
        tasks = [old_task, *([new_task] if new_task is not None else [])]
        await asyncio.wait_for(asyncio.gather(*tasks), timeout=10)


async def test_load_reservation_rollback_never_dispatches_or_wakes(
    studio, monkeypatch
) -> None:
    """A rolled-back request leaves no row, lease, HTTP load or dispatcher wake."""
    from ge_api.db import session as db_session
    from ge_api.db.tables.studio_load_jobs import StudioLoadJob

    wakes = []

    async def wake() -> None:
        """Record actual after-commit dispatcher callbacks."""
        wakes.append("wake")

    monkeypatch.setattr(db_session, "_waker", wake)
    jobs = {}
    async with _heard(studio.engine) as heard, studio.factory() as writer:
        await _reserve(studio, writer, jobs)
        assert await _sent(studio.factory, heard) == []
        assert studio.server.loads == 0
        assert jobs == {}
        await writer.rollback()
        assert await _sent(studio.factory, heard) == []
    async with studio.factory() as reader:
        assert await reader.get(StudioLoadJob, studio.endpoint_id) is None
        endpoint = await reader.get(ModelEndpoint, studio.endpoint_id)
        assert endpoint.studio_load_expires_at is None
    assert studio.server.loads == 0
    assert jobs == {}
    assert wakes == []


async def test_savepoint_release_dispatches_only_after_outer_commit(studio) -> None:
    """A savepoint release keeps the load dormant until its outer commit."""
    from ge_api.db.tables.studio_load_jobs import StudioLoadJob

    jobs = {}
    async with _heard(studio.engine) as heard, studio.factory() as writer:
        async with writer.begin_nested():
            started = await _reserve(studio, writer, jobs)
            assert jobs == {}
        assert await _sent(studio.factory, heard) == []
        assert jobs == {}
        assert studio.server.loads == 0
        async with studio.factory() as reader:
            assert await reader.get(StudioLoadJob, studio.endpoint_id) is None
        await writer.commit()
        task = jobs[studio.endpoint_id]
    assert isinstance(task, asyncio.Task)
    await asyncio.wait_for(task, timeout=10)
    assert studio.server.loads == 1
    view = await _progress(studio)
    assert view.state == "failed"
    assert view.job.load_request_id == started.load_request_id


@pytest.mark.parametrize("rollback_savepoint", [True, False])
async def test_rolled_back_reservation_never_dispatches_after_savepoint(
    studio, rollback_savepoint: bool
) -> None:
    """Rolling back either the child or parent prevents the child's later dispatch."""
    from ge_api.db.tables.studio_load_jobs import StudioLoadJob

    jobs = {}
    async with _heard(studio.engine) as heard, studio.factory() as writer:
        child = await writer.begin_nested()
        await _reserve(studio, writer, jobs)
        assert jobs == {}
        if rollback_savepoint:
            await child.rollback()
            await writer.commit()
        else:
            await child.commit()
            assert jobs == {}
            await writer.rollback()
        assert await _sent(studio.factory, heard) == []
    async with studio.factory() as reader:
        assert await reader.get(StudioLoadJob, studio.endpoint_id) is None
        endpoint = await reader.get(ModelEndpoint, studio.endpoint_id)
        assert endpoint.studio_load_expires_at is None
    assert jobs == {}
    assert studio.server.loads == 0


class HeldStudioServer(StudioServer):
    """Hold both load requests so a stale reply can arrive after replacement."""

    def __init__(self) -> None:
        """Use event handshakes rather than repeated state reads."""
        super().__init__()
        self.started: asyncio.Queue[int] = asyncio.Queue()
        self.release = [asyncio.Event(), asyncio.Event()]

    async def request(self, method: str, url: str, **kwargs) -> HttpResponse:
        """Model a request already accepted upstream even if its caller cancels."""
        if method == "POST" and url.endswith("/v1/load"):
            index = self.loads
            self.loads += 1
            self.started.put_nowait(index)
            try:
                await self.release[index].wait()
            except asyncio.CancelledError:
                await self.release[index].wait()
            return HttpResponse(500, b'{"error":{"message":"late load failure"}}')
        return await super().request(method, url, **kwargs)


async def test_stale_load_cannot_overwrite_new_request(studio) -> None:
    """A late failed task cannot alter the replacement's outcome, lease or flags."""
    from ge_api.db.tables.studio_load_jobs import StudioLoadJob

    studio.server = HeldStudioServer()
    old_jobs, new_jobs = {}, {}
    try:
        await _start(studio, old_jobs)
        old_task = old_jobs[studio.endpoint_id]
        assert await asyncio.wait_for(studio.server.started.get(), timeout=10) == 0
        async with studio.factory() as writer:
            endpoint = await writer.get(ModelEndpoint, studio.endpoint_id)
            endpoint.studio_load_expires_at = datetime.now(UTC) - timedelta(seconds=1)
            await writer.commit()
        new = await _start(studio, new_jobs)
        assert await asyncio.wait_for(studio.server.started.get(), timeout=10) == 1
        async with studio.factory() as writer:
            endpoint = await writer.get(ModelEndpoint, studio.endpoint_id)
            lease = endpoint.studio_load_expires_at
            await writer.execute(
                sa.update(EndpointModel)
                .where(EndpointModel.endpoint_id == studio.endpoint_id)
                .values(loaded=True)
            )
            await writer.commit()
        studio.server.release[0].set()
        await asyncio.wait_for(old_task, timeout=10)
        async with studio.factory() as reader:
            row = await reader.get(StudioLoadJob, studio.endpoint_id)
            endpoint = await reader.get(ModelEndpoint, studio.endpoint_id)
            loaded = await reader.scalar(
                sa.select(EndpointModel.loaded).where(
                    EndpointModel.endpoint_id == studio.endpoint_id
                )
            )
            assert row.load_request_id == new.load_request_id
            assert row.state == "loading"
            assert row.error is None
            assert endpoint.studio_load_expires_at == lease
            assert loaded is True
    finally:
        studio.server.release[0].set()
        studio.server.release[1].set()
        started = [*old_jobs.values(), *new_jobs.values()]
        await asyncio.wait_for(asyncio.gather(*started, return_exceptions=True), 10)


class AcceptingStudioServer(StudioServer):
    """Accept a load only once released, so its lease can lapse in flight."""

    def __init__(self) -> None:
        """Expose the dispatch and the release as event handshakes."""
        super().__init__()
        self.reached = asyncio.Event()
        self.release = asyncio.Event()

    async def request(self, method: str, url: str, **kwargs) -> HttpResponse:
        """Hold the load request, then answer it as a loaded model."""
        if method == "POST" and url.endswith("/v1/load"):
            self.loads += 1
            self.reached.set()
            await self.release.wait()
            return HttpResponse(200, b"{}")
        return await super().request(method, url, **kwargs)


async def test_stop_loads_awaits_an_evicted_load_still_cleaning_up(studio) -> None:
    """Shutdown waits for an evicted task's cleanup, though the registry dropped it."""
    from ge_api.routers.studio_control import stop_loads

    studio.server = AcceptingStudioServer()
    jobs = {}
    await _start(studio, jobs)
    evicted = jobs[studio.endpoint_id]
    await asyncio.wait_for(studio.server.reached.wait(), timeout=10)
    async with studio.factory() as holder:
        # The cancelled task's cleanup takes this endpoint lock, so it waits here.
        await holder.execute(
            sa.text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
            {"key": f"endpoint:{studio.endpoint_id}"},
        )
        async with studio.factory() as evictor:
            await control.evict_job(
                evictor, jobs, studio.endpoint_id, gateway_alias=studio.alias
            )
            await evictor.commit()
        assert jobs == {}
        stopping = asyncio.create_task(
            stop_loads(SimpleNamespace(state=SimpleNamespace(studio_loads=jobs)))
        )
        try:
            # A bounded negative wait: only the held cleanup can keep shutdown waiting.
            done, _ = await asyncio.wait({stopping}, timeout=1)
            assert not done, "stop_loads returned while an evicted load was cleaning up"
        finally:
            await holder.rollback()
            await asyncio.wait_for(stopping, 10)
    assert evicted.done()


async def test_shutdown_skips_a_load_from_another_loop() -> None:
    """A task left pending by another loop is not cancelled from this loop."""

    async def finish() -> None:
        """Await the stranded task from its own loop once it was cancelled."""
        await asyncio.gather(stranded, return_exceptions=True)

    other = asyncio.new_event_loop()
    stranded = other.create_task(asyncio.Event().wait())
    await asyncio.to_thread(other.run_until_complete, asyncio.sleep(0))
    control._started_loads.add(stranded)
    try:
        await control.cancel_loads()
        assert not stranded.cancelling()
    finally:
        control._started_loads.discard(stranded)
        stranded.cancel()
        await asyncio.to_thread(other.run_until_complete, finish())
        other.close()


async def test_a_load_finishing_after_its_lease_lapsed_clears_the_stale_flags(
    studio, monkeypatch
) -> None:
    """A lapsed lease clears the loaded flags and leaves the row interrupted."""
    from ge_api.db.tables.studio_load_jobs import StudioLoadJob

    studio.server = AcceptingStudioServer()
    async with studio.factory() as writer:
        await writer.execute(
            sa.update(EndpointModel)
            .where(EndpointModel.endpoint_id == studio.endpoint_id)
            .values(loaded=True)
        )
        await writer.commit()
    jobs = {}
    first = await _start(studio, jobs, started_by_worker=True)
    task = jobs[studio.endpoint_id]
    await asyncio.wait_for(studio.server.reached.wait(), timeout=10)
    monkeypatch.setattr(control, "datetime", AfterTheLease)
    studio.server.release.set()
    await asyncio.wait_for(task, timeout=10)
    monkeypatch.undo()
    async with studio.factory() as reader:
        row = await reader.get(StudioLoadJob, studio.endpoint_id)
        endpoint = await reader.get(ModelEndpoint, studio.endpoint_id)
        loaded = await reader.scalar(
            sa.select(EndpointModel.loaded).where(
                EndpointModel.endpoint_id == studio.endpoint_id
            )
        )
    assert loaded is False
    assert row is not None and row.state == "loading" and row.started_by_worker
    assert endpoint.studio_load_expires_at is None
    # Worker admission treats it as interrupted: no failure to consume, a fresh load.
    new_jobs = {}
    outcome = await _outcome(studio, new_jobs)
    assert not outcome.failed
    assert studio.endpoint_id in new_jobs
    await asyncio.gather(*new_jobs.values(), return_exceptions=True)
    async with studio.factory() as reader:
        current = await reader.get(StudioLoadJob, studio.endpoint_id)
    assert current.failure_consumed_by_job_id is None
    assert current.load_request_id != first.load_request_id
    assert studio.server.loads == 2


@asynccontextmanager
async def _heard(engine, *, deliver=False) -> AsyncIterator[asyncio.Queue[str]]:
    """Listen on an independent Postgres connection for committed page events."""
    async with engine.connect() as listening:
        raw = (await listening.get_raw_connection()).driver_connection
        heard: asyncio.Queue[str] = asyncio.Queue()

        def receive(_connection, _pid, _channel, payload: str) -> None:
            """Collect delivered subjects without changing application state."""
            heard.put_nowait(payload)
            if deliver:
                worker_wakes.receive(_connection, _pid, _channel, payload)

        await raw.add_listener(LIVE_CHANNEL, receive)
        try:
            yield heard
        finally:
            await raw.remove_listener(LIVE_CHANNEL, receive)


async def _sent(factory, heard) -> list[str]:
    """Drain notifications up to a unique committed marker without timed polling."""
    marker = f"test-marker:{uuid4().hex}"
    async with factory() as marker_session:
        await marker_session.execute(sa.select(sa.func.pg_notify(LIVE_CHANNEL, marker)))
        await marker_session.commit()
    subjects = []
    while (subject := await asyncio.wait_for(heard.get(), timeout=5)) != marker:
        subjects.append(subject)
    return subjects


class CancellableStudioServer(StudioServer):
    """Keep a dispatched upstream load pending until its caller cancels it."""

    def __init__(self) -> None:
        """Expose event handshakes for dispatch and observed cancellation."""
        super().__init__()
        self.started = asyncio.Event()
        self.cancelled = asyncio.Event()

    async def request(self, method: str, url: str, **kwargs) -> HttpResponse:
        """Propagate cancellation from the first process's task to its transport."""
        if method == "POST" and url.endswith("/v1/load"):
            self.loads += 1
            self.started.set()
            try:
                await asyncio.Event().wait()
            finally:
                self.cancelled.set()
        return await super().request(method, url, **kwargs)


@pytest.mark.parametrize("endpoint_wide", [False, True])
async def test_committed_eviction_cancels_a_load_in_another_process(
    studio, endpoint_wide: bool
) -> None:
    """Owner commit events cancel remote handles; rollback and other aliases do not."""
    from ge_api.db.tables.studio_load_jobs import StudioLoadJob

    studio.server = CancellableStudioServer()
    initiator_jobs, evictor_jobs = {}, {}
    async with _heard(studio.engine, deliver=True) as heard:
        started = await _start(studio, initiator_jobs)
        task = initiator_jobs[studio.endpoint_id]
        try:
            await asyncio.wait_for(studio.server.started.wait(), timeout=5)
            await _sent(studio.factory, heard)
            async with studio.factory() as evictor:
                await control.evict_job(
                    evictor,
                    evictor_jobs,
                    studio.endpoint_id,
                    gateway_alias=studio.alias,
                )
                await evictor.flush()
                assert await _sent(studio.factory, heard) == []
                assert not task.done()
                await evictor.rollback()
            assert await _sent(studio.factory, heard) == []
            assert not task.done()
            async with studio.factory() as evictor:
                await control.evict_job(
                    evictor,
                    evictor_jobs,
                    studio.endpoint_id,
                    gateway_alias="sh-another-alias",
                )
                await evictor.commit()
            assert await _sent(studio.factory, heard) == []
            assert not task.done()
            async with studio.factory() as reader:
                row = await reader.get(StudioLoadJob, studio.endpoint_id)
                assert row.load_request_id == started.load_request_id
                assert row.gateway_alias == studio.alias
            async with studio.factory() as evictor:
                await control.evict_job(
                    evictor,
                    evictor_jobs,
                    studio.endpoint_id,
                    gateway_alias=None if endpoint_wide else studio.alias,
                )
                await evictor.commit()
            subjects = await _sent(studio.factory, heard)
            async with studio.factory() as reader:
                endpoint = await reader.get(ModelEndpoint, studio.endpoint_id)
                assert subjects == [f"endpoints:{endpoint.user_id}"]
                assert await reader.get(StudioLoadJob, studio.endpoint_id) is None
                assert endpoint.studio_load_expires_at is None
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=5)
            assert studio.server.cancelled.is_set()
            assert initiator_jobs == {}
            assert evictor_jobs == {}
            assert studio.server.loads == 1
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


async def test_studio_load_events_are_owner_scoped_and_commit_only(studio) -> None:
    """Committed load inserts, outcomes and deletions notify only their owner."""
    from ge_api.db.tables.studio_load_jobs import StudioLoadJob

    async with studio.factory() as reader:
        owner = (await reader.get(ModelEndpoint, studio.endpoint_id)).user_id
    async with _heard(studio.engine) as heard, studio.factory() as writer:
        row = StudioLoadJob(
            endpoint_id=studio.endpoint_id,
            load_request_id="req-events",
            gateway_alias=studio.alias,
            model_id="unsloth/qwen",
            started_at=datetime.now(UTC),
            state="loading",
        )
        writer.add(row)
        await writer.flush()
        assert await _sent(studio.factory, heard) == []
        await writer.rollback()
        assert await _sent(studio.factory, heard) == []
        writer.add(
            StudioLoadJob(
                endpoint_id=studio.endpoint_id,
                load_request_id="req-events",
                gateway_alias=studio.alias,
                model_id="unsloth/qwen",
                started_at=datetime.now(UTC),
                state="loading",
            )
        )
        await writer.commit()
        assert await _sent(studio.factory, heard) == [f"endpoints:{owner}"]
        update = sa.update(StudioLoadJob).where(
            StudioLoadJob.endpoint_id == studio.endpoint_id
        )
        await writer.execute(update.values(state="failed", error="rolled back"))
        await writer.rollback()
        assert await _sent(studio.factory, heard) == []
        await writer.execute(update.values(state="failed", error="GPU exhausted"))
        await writer.commit()
        assert await _sent(studio.factory, heard) == [f"endpoints:{owner}"]
        delete = sa.delete(StudioLoadJob).where(
            StudioLoadJob.endpoint_id == studio.endpoint_id
        )
        await writer.execute(delete)
        await writer.rollback()
        assert await _sent(studio.factory, heard) == []
        await writer.execute(delete)
        await writer.commit()
        assert await _sent(studio.factory, heard) == [f"endpoints:{owner}"]


async def test_hidden_load_origin_and_consumption_do_not_wake_owner(studio) -> None:
    """Hidden bookkeeping commits send no page event and outlive a deleted consumer."""
    from ge_api.db.tables import JobSubmission
    from ge_api.db.tables.studio_load_jobs import StudioLoadJob
    from ge_core.ports.runner import RunStatus

    consumer = uuid4()
    async with studio.factory() as seed:
        endpoint = await seed.get(ModelEndpoint, studio.endpoint_id)
        seed.add(
            JobSubmission(
                job_id=consumer,
                submitted_by=endpoint.user_id,
                status=RunStatus.PENDING,
                harbor_job_config={},
            )
        )
        seed.add(
            StudioLoadJob(
                endpoint_id=studio.endpoint_id,
                load_request_id="req-hidden-bookkeeping",
                gateway_alias=studio.alias,
                model_id="unsloth/qwen",
                started_at=datetime.now(UTC),
                state="failed",
                error="GPU exhausted",
            )
        )
        await seed.commit()
    async with _heard(studio.engine) as heard, studio.factory() as writer:
        update = sa.update(StudioLoadJob).where(
            StudioLoadJob.endpoint_id == studio.endpoint_id
        )
        await writer.execute(update.values(started_by_worker=True))
        await writer.commit()
        assert await _sent(studio.factory, heard) == []
        await writer.execute(update.values(failure_consumed_by_job_id=consumer))
        await writer.commit()
        assert await _sent(studio.factory, heard) == []
        await writer.execute(
            sa.delete(JobSubmission).where(JobSubmission.job_id == consumer)
        )
        await writer.commit()
    async with studio.factory() as reader:
        assert await reader.get(JobSubmission, consumer) is None
        row = await reader.get(StudioLoadJob, studio.endpoint_id)
        assert row.started_by_worker is True
        assert row.failure_consumed_by_job_id == consumer
        assert row.load_request_id == "req-hidden-bookkeeping"
        assert row.gateway_alias == studio.alias
        assert row.state == "failed"
        assert row.error == "GPU exhausted"


async def test_load_phase_and_bytes_are_live_reads_without_writes(studio) -> None:
    """A restarted reader samples changing progress without storing or notifying it."""
    from ge_api.db.tables.studio_load_jobs import StudioLoadJob

    async with studio.factory() as writer:
        writer.add(
            StudioLoadJob(
                endpoint_id=studio.endpoint_id,
                load_request_id="req-progress",
                gateway_alias=studio.alias,
                model_id="unsloth/qwen",
                started_at=datetime.now(UTC),
                state="loading",
            )
        )
        endpoint = await writer.get(ModelEndpoint, studio.endpoint_id)
        endpoint.studio_load_expires_at = datetime.now(UTC) + timedelta(minutes=10)
        await writer.commit()
    async with _heard(studio.engine) as heard:
        for loaded, phase in ((10, "mmap"), (80, "loading")):
            studio.server.progress = {
                "phase": phase,
                "bytes_loaded": loaded,
                "bytes_total": 100,
                "fraction": loaded / 100,
            }
            view = await _progress(studio)
            assert view.state == "loading"
            assert view.progress.phase == phase
            assert view.progress.bytes_loaded == loaded
            assert view.progress.bytes_total == 100
            assert await _sent(studio.factory, heard) == []
    async with studio.factory() as reader:
        row = await reader.get(StudioLoadJob, studio.endpoint_id)
        assert row.state == "loading"
        assert row.load_request_id == "req-progress"
        columns = set(
            await reader.scalars(
                sa.text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = 'studio_load_jobs'"
                )
            )
        )
        assert not {"phase", "bytes_loaded", "bytes_total", "fraction"} & columns
    assert studio.server.loads == 0


async def test_api_shutdown_awaits_active_studio_load_cancellation() -> None:
    """Shutdown waits for active load cleanup before returning."""
    from ge_api.routers import studio_control as studio_control_router

    stop_loads = studio_control_router.stop_loads
    entered = asyncio.Event()
    cancelling = asyncio.Event()
    finish_cleanup = asyncio.Event()
    closed = asyncio.Event()

    async def active_load() -> None:
        """Hold cancellation cleanup until the lifecycle test permits completion."""
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelling.set()
            await finish_cleanup.wait()
            closed.set()

    load_task = asyncio.create_task(active_load())
    jobs = {uuid4(): load_task}
    app = SimpleNamespace(state=SimpleNamespace(studio_loads=jobs))
    await asyncio.wait_for(entered.wait(), timeout=5)
    shutdown = asyncio.create_task(stop_loads(app))
    try:
        await asyncio.wait_for(cancelling.wait(), timeout=5)
        assert not shutdown.done()
        assert not closed.is_set()
        finish_cleanup.set()
        await asyncio.wait_for(shutdown, timeout=5)
        assert closed.is_set()
        assert load_task.done()
        assert jobs == {}
    finally:
        finish_cleanup.set()
        await asyncio.gather(load_task, shutdown, return_exceptions=True)


class LoadedStudioServer(StudioServer):
    """Answer a successful load with consistent live and catalog model facts."""

    async def request(self, method: str, url: str, **kwargs) -> HttpResponse:
        """Expose the real adapter responses needed for successful verification."""
        if method == "POST" and url.endswith("/v1/load"):
            self.loads += 1
            body = {"model": "unsloth/qwen"}
        elif url.endswith("/v1/status"):
            body = {
                "active_model": "unsloth/qwen",
                "model_identifier": "unsloth/qwen",
                "is_gguf": True,
                "gguf_variant": "UD-IQ1_M",
                "context_length": 4096,
                "parallel_slots": 1,
            }
        elif url.endswith("/v1/models"):
            body = {
                "data": [
                    {
                        "id": "unsloth/qwen",
                        "object": "model",
                        "owned_by": "unsloth-studio",
                        "loaded": True,
                        "quant": "UD-IQ1_M",
                        "display_name": "Qwen",
                    }
                ],
            }
        elif url.endswith("/v1/messages"):
            return HttpResponse(400, b"{}")
        else:
            return await super().request(method, url, **kwargs)
        return HttpResponse(200, json.dumps(body).encode())


class LapsingAfterStatusServer(LoadedStudioServer):
    """Answer a clean verification, then lapse the lease before the locked recheck."""

    def __init__(self, monkeypatch) -> None:
        """Keep the patcher that moves the clock once status was served."""
        super().__init__()
        self.monkeypatch = monkeypatch

    async def request(self, method: str, url: str, **kwargs) -> HttpResponse:
        """Serve the live status, then read every later clock as past the lease."""
        response = await super().request(method, url, **kwargs)
        if url.endswith("/v1/status"):
            self.monkeypatch.setattr(control, "datetime", AfterTheLease)
        return response


async def test_a_lease_lapsing_after_a_clean_verification_ends_interrupted(
    studio, monkeypatch
) -> None:
    """A lapse between the clean snapshot and the locked recheck commits nothing."""
    from ge_api.db.tables.studio_load_jobs import StudioLoadJob

    studio.server = LapsingAfterStatusServer(monkeypatch)
    jobs = {}
    first = await _start(studio, jobs, started_by_worker=True)
    await asyncio.wait_for(jobs[studio.endpoint_id], timeout=10)
    monkeypatch.undo()
    async with studio.factory() as reader:
        row = await reader.get(StudioLoadJob, studio.endpoint_id)
        endpoint = await reader.get(ModelEndpoint, studio.endpoint_id)
    assert row is not None and row.state == "loading"
    assert row.load_request_id == first.load_request_id
    assert endpoint.studio_load_expires_at is None
    new_jobs = {}
    outcome = await _outcome(studio, new_jobs)
    assert not outcome.failed
    await asyncio.gather(*new_jobs.values(), return_exceptions=True)


@pytest.mark.parametrize("outcome", ["loaded", "failed", "cancelled"])
async def test_finished_studio_task_handles_retire(studio, outcome: str) -> None:
    """Real task handles retire after success, failure or cancellation."""
    import httpx

    from ge_api.db.tables.studio_load_jobs import StudioLoadJob
    from ge_core.adapters.litellm_proxy import LiteLlmProxyClient

    def gateway(request: httpx.Request) -> httpx.Response:
        """Accept real catalog registration and gateway credential writes."""
        body = (
            {"key": "sk-virtual", "token_id": "tok-1"}
            if request.url.path == "/key/generate"
            else {}
        )
        return httpx.Response(200, json=body)

    if outcome == "loaded":
        studio.server = LoadedStudioServer()
    elif outcome == "cancelled":
        studio.server = CancellableStudioServer()
    async with httpx.AsyncClient(transport=httpx.MockTransport(gateway)) as http:
        studio.proxy = LiteLlmProxyClient(
            base_url="http://localhost:4000", master_key="sk-master", http=http
        )
        jobs = {}
        started = await _start(studio, jobs)
        task = jobs[studio.endpoint_id]
        assert isinstance(task, asyncio.Task)
        if outcome == "cancelled":
            await asyncio.wait_for(studio.server.started.wait(), timeout=5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=10)
        else:
            await asyncio.wait_for(task, timeout=10)
        assert task.done()
        assert jobs == {}
        async with studio.factory() as reader:
            row = await reader.get(StudioLoadJob, studio.endpoint_id)
            assert row.load_request_id == started.load_request_id
            assert row.state == ("loading" if outcome == "cancelled" else outcome)
            if outcome == "cancelled":
                endpoint = await reader.get(ModelEndpoint, studio.endpoint_id)
                assert endpoint.studio_load_expires_at is None
        if outcome == "cancelled":
            view = await _progress(studio)
            assert view.state == "failed"
            assert view.job.load_request_id == started.load_request_id
            assert view.job.interrupted is True
            assert "interrupted" in view.job.error.lower()


async def test_post_load_probe_does_not_block_endpoint_edits(
    studio, monkeypatch
) -> None:
    """A slow post-load Studio probe must leave the owner's endpoint editable."""
    from ge_api.db.tables.studio_load_jobs import StudioLoadJob
    from ge_core.adapters.self_hosted_probe import ProbeTarget
    from ge_core.adapters.studio_control import StudioControlError

    lease = datetime.now(UTC) + timedelta(minutes=10)
    async with studio.factory() as writer:
        writer.add(
            StudioLoadJob(
                endpoint_id=studio.endpoint_id,
                load_request_id="req-probe-edit",
                gateway_alias=studio.alias,
                model_id="unsloth/qwen",
                started_at=datetime.now(UTC),
                state="loading",
            )
        )
        endpoint = await writer.get(ModelEndpoint, studio.endpoint_id)
        endpoint.studio_load_expires_at = lease
        routing = control.routing_snapshot(endpoint)
        await writer.commit()

    probing = asyncio.Event()
    release = asyncio.Event()

    async def held_probe(*args, **kwargs):
        """Hold the service at its Studio I/O boundary until the edit finishes."""
        probing.set()
        await release.wait()
        raise StudioControlError(503, "probe released after the edit attempt")

    monkeypatch.setattr(control, "probe_now", held_probe)
    refresh = asyncio.create_task(
        control._refresh_loaded(
            studio.factory,
            studio.endpoint_id,
            "req-probe-edit",
            lease,
            routing,
            studio.store,
            studio.settings,
            studio.resolver,
            studio.server,
            None,
            ProbeTarget("https://studio.example.com", "1.1.1.1"),
            StudioLoadOptions(4096, 1),
            (),
        )
    )
    try:
        await asyncio.wait_for(probing.wait(), timeout=5)
        async with studio.factory() as editor:
            await editor.execute(sa.text("SET LOCAL lock_timeout = '1s'"))
            await editor.execute(
                sa.update(ModelEndpoint)
                .where(ModelEndpoint.endpoint_id == studio.endpoint_id)
                .values(label="Edited while Studio probe is blocked")
            )
            await editor.commit()
        async with studio.factory() as reader:
            endpoint = await reader.get(ModelEndpoint, studio.endpoint_id)
            assert endpoint.label == "Edited while Studio probe is blocked"
        assert not release.is_set()
    finally:
        release.set()
        await asyncio.wait_for(refresh, timeout=5)


async def test_studio_load_releases_database_connection_during_dispatch(studio) -> None:
    """A blocked Studio load must leave the process's only DB connection usable."""
    from sqlalchemy.ext.asyncio import create_async_engine

    started = asyncio.Event()
    release = asyncio.Event()

    class HeldLoadStudio(StudioServer):
        """Keep the real load service waiting at its upstream HTTP call."""

        async def request(self, method: str, url: str, **kwargs) -> HttpResponse:
            """Hold a dispatched load without occupying an unrelated DB reader."""
            if method == "POST" and url.endswith("/v1/load"):
                started.set()
                await release.wait()
                return HttpResponse(500, b'{"error":{"message":"load released"}}')
            return await super().request(method, url, **kwargs)

    engine = create_async_engine(studio.engine.url, pool_size=1, max_overflow=0)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    jobs = {}
    task = None
    try:
        async with factory() as writer:
            await control.begin_load(
                writer,
                studio.store,
                studio.settings,
                studio.resolver,
                HeldLoadStudio(),
                None,
                await _endpoint(writer, studio.endpoint_id),
                studio.alias,
                StudioLoadOptions(4096, 1),
                jobs=jobs,
                sessionmaker=factory,
            )
            await writer.commit()
            task = jobs[studio.endpoint_id]
        await asyncio.wait_for(started.wait(), timeout=5)
        async with factory() as reader:
            answer = await asyncio.wait_for(reader.scalar(sa.select(sa.literal(1))), 1)
        assert answer == 1
        assert not release.is_set()
    finally:
        release.set()
        if task is not None:
            await asyncio.wait_for(task, timeout=10)
        await engine.dispose()

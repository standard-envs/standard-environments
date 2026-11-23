"""A delayed worker status reply cannot undo committed Studio failure cleanup."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker

from ge_api.db.tables import EndpointModel, ModelEndpoint, StudioLoadJob, User
from ge_api.services.studio_control import _finish_load
from ge_core.adapters.local_secrets import LocalFileSecretStore
from ge_core.adapters.self_hosted_probe import HttpResponse
from ge_core.config import Settings
from ge_core.models.self_hosted import EndpointAccess, EndpointStatus, ServerKind
from ge_core.ports.identity import Role
from ge_worker.studio_admission import _refresh_lane_facts


class HeldStatus:
    """Hold one already-started status read whose stale answer names model B."""

    def __init__(self) -> None:
        """Expose deterministic fetch and release handshakes."""
        self.reached = asyncio.Event()
        self.release = asyncio.Event()
        self.calls = 0

    async def request(self, method: str, url: str, **kwargs) -> HttpResponse:
        """Return the captured stale observation after the API commits cleanup."""
        del kwargs
        assert method == "GET" and url.endswith("/v1/status")
        self.calls += 1
        self.reached.set()
        await self.release.wait()
        return HttpResponse(
            200,
            json.dumps(
                {
                    "active_model": "test/model-b",
                    "model_identifier": "test/model-b",
                    "is_gguf": True,
                    "gguf_variant": "Q4_K_M",
                    "context_length": 8192,
                    "parallel_slots": 4,
                }
            ).encode(),
        )


class PublicResolver:
    """Resolve the fixture destination without external DNS."""

    async def resolve(self, host: str) -> tuple[str, ...]:
        """Return a public address accepted by the production probe target checks."""
        del host
        return ("1.1.1.1",)


async def _seed_pending_load(factory, endpoint_id):
    """Commit the request identity and lease required by B's fenced failure cleanup."""
    request_id = f"req-cleanup-{uuid4().hex}"
    async with factory.begin() as seed:
        endpoint = await seed.get(ModelEndpoint, endpoint_id)
        lease = endpoint.studio_load_expires_at or (
            datetime.now(UTC) + timedelta(minutes=10)
        )
        endpoint.studio_load_expires_at = lease
        model = await seed.scalar(
            sa.select(EndpointModel).where(
                EndpointModel.endpoint_id == endpoint_id,
                EndpointModel.model_id == "test/model-b",
            )
        )
        seed.add(
            StudioLoadJob(
                endpoint_id=endpoint_id,
                load_request_id=request_id,
                gateway_alias=model.gateway_alias,
                model_id=model.model_id,
                started_at=datetime.now(UTC),
                state="loading",
            )
        )
    return request_id, lease


async def test_stale_worker_refresh_cannot_overwrite_api_load_cleanup(
    isolated_engine, tmp_path
) -> None:
    """A late status reply preserves the API's cleared model flags and lease."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    endpoint_id = uuid4()
    owner = f"refresh-fence-owner-{uuid4()}"
    before = datetime.now(UTC)
    lease = before + timedelta(minutes=10)
    async with factory.begin() as seed:
        seed.add(User(user_id=owner, role=Role.CONTRIBUTOR))
        await seed.flush()
        seed.add(
            ModelEndpoint(
                endpoint_id=endpoint_id,
                user_id=owner,
                label="Studio refresh fence",
                access=EndpointAccess.PUBLIC_URL,
                public_url="https://studio.example.com",
                status=EndpointStatus.CONNECTED,
                server_kind=ServerKind.UNSLOTH_STUDIO,
                studio_lane_refreshed_at=before - timedelta(hours=1),
                studio_load_expires_at=lease,
            )
        )
        await seed.flush()
        for suffix, loaded in (("a", True), ("b", False)):
            seed.add(
                EndpointModel(
                    endpoint_id=endpoint_id,
                    model_id=f"test/model-{suffix}",
                    display_name=f"Model {suffix.upper()}",
                    gateway_alias=f"sh-{uuid4().hex[:8]}-model-{suffix}",
                    seen_at=before,
                    loaded=loaded,
                    context_length=4096,
                    parallel_slots=1,
                )
            )
    request_id, _ = await _seed_pending_load(factory, endpoint_id)
    transport = HeldStatus()
    store = LocalFileSecretStore(tmp_path / "secrets")

    async def refresh_in_worker() -> None:
        """Use the real admission lock and independent worker transaction."""
        async with factory() as worker:
            await worker.execute(
                sa.text(
                    "SELECT pg_advisory_xact_lock(hashtext(current_database()), :key)"
                ),
                {"key": 0x474521},
            )
            await _refresh_lane_facts(
                worker,
                {endpoint_id},
                store=store,
                settings=Settings(_env_file=None),
                resolver=PublicResolver(),
                transport=transport,
            )
            await worker.commit()

    async def stored_facts():
        """Read committed flags, lease and refresh stamp through a fresh connection."""
        async with factory() as reader:
            endpoint = await reader.get(ModelEndpoint, endpoint_id)
            models = (
                await reader.scalars(
                    sa.select(EndpointModel)
                    .where(EndpointModel.endpoint_id == endpoint_id)
                    .order_by(EndpointModel.model_id)
                )
            ).all()
            return (
                models[0].loaded,
                models[1].loaded,
                endpoint.studio_lane_refreshed_at,
                endpoint.studio_load_expires_at,
            )

    worker_task = asyncio.create_task(refresh_in_worker())
    try:
        await asyncio.wait_for(transport.reached.wait(), timeout=5)
        await asyncio.wait_for(
            _finish_load(
                factory,
                endpoint_id,
                request_id,
                lease,
                "failed",
                "load failed after dispatch",
                clear_loaded=True,
            ),
            timeout=5,
        )
        assert await stored_facts() == (False, False, before - timedelta(hours=1), None)
        async with factory() as reader:
            outcome = await reader.get(StudioLoadJob, endpoint_id)
            assert outcome.state == "failed"
            assert outcome.error == "load failed after dispatch"
        transport.release.set()
        await asyncio.wait_for(worker_task, timeout=5)
        assert transport.calls == 1
        facts = await stored_facts()
        assert (facts[0], facts[1], facts[3]) == (False, False, None)
        assert facts[2] >= before
    finally:
        transport.release.set()
        if not worker_task.done():
            worker_task.cancel()
        await asyncio.gather(worker_task, return_exceptions=True)


async def _seed_refresh_endpoint(factory, *, stamp=None):
    """Commit two models and a due endpoint for independent writer sessions."""
    owner, endpoint_id = f"counter-owner-{uuid4()}", uuid4()
    async with factory.begin() as seed:
        seed.add(User(user_id=owner, role=Role.CONTRIBUTOR))
        await seed.flush()
        seed.add(
            ModelEndpoint(
                endpoint_id=endpoint_id,
                user_id=owner,
                label="counter-fence",
                access=EndpointAccess.PUBLIC_URL,
                public_url="https://studio.example.com",
                status=EndpointStatus.CONNECTED,
                server_kind=ServerKind.UNSLOTH_STUDIO,
                studio_lane_refreshed_at=stamp,
            )
        )
        await seed.flush()
        for suffix, loaded in (("a", True), ("b", False)):
            seed.add(
                EndpointModel(
                    endpoint_id=endpoint_id,
                    model_id=f"test/model-{suffix}",
                    display_name=suffix,
                    gateway_alias=f"sh-{uuid4().hex[:8]}-{suffix}",
                    seen_at=datetime.now(UTC),
                    loaded=loaded,
                    context_length=4096,
                    parallel_slots=1,
                )
            )
    return endpoint_id


async def _refresh_locked(worker, endpoint_id, transport, store):
    """Exercise the real refresh while its caller owns admission's transaction lock."""
    await worker.execute(
        sa.text("SELECT pg_advisory_xact_lock(hashtext(current_database()), :key)"),
        {"key": 0x474521},
    )
    await _refresh_lane_facts(
        worker,
        {endpoint_id},
        store=store,
        settings=Settings(_env_file=None),
        resolver=PublicResolver(),
        transport=transport,
    )


async def test_invalidation_fences_a_refresh_that_started_with_null_stamp(
    isolated_engine, tmp_path
) -> None:
    """Invalidation advances the counter and defeats a delayed probe."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    endpoint_id = await _seed_refresh_endpoint(factory)
    request_id, lease = await _seed_pending_load(factory, endpoint_id)
    transport = HeldStatus()
    store = LocalFileSecretStore(tmp_path / "secrets")

    async def refresh() -> None:
        """Hold an actual status read across the API's loaded-fact invalidation."""
        async with factory() as worker:
            await _refresh_locked(worker, endpoint_id, transport, store)
            await worker.commit()

    worker_task = asyncio.create_task(refresh())
    try:
        await asyncio.wait_for(transport.reached.wait(), timeout=5)
        async with factory() as before:
            endpoint = await before.get(ModelEndpoint, endpoint_id)
            assert endpoint.studio_lane_refreshed_at is None
            assert endpoint.studio_loaded_facts_version == 0
        await asyncio.wait_for(
            _finish_load(
                factory,
                endpoint_id,
                request_id,
                lease,
                "failed",
                "load failed after dispatch",
                clear_loaded=True,
            ),
            timeout=5,
        )
        async with factory() as cleared:
            endpoint = await cleared.get(ModelEndpoint, endpoint_id)
            assert endpoint.studio_lane_refreshed_at is None
            assert endpoint.studio_loaded_facts_version == 1
            assert endpoint.studio_load_expires_at is None
        transport.release.set()
        await asyncio.wait_for(worker_task, timeout=5)
        async with factory() as reader:
            endpoint = await reader.get(ModelEndpoint, endpoint_id)
            loaded = list(
                await reader.scalars(
                    sa.select(EndpointModel.loaded)
                    .where(EndpointModel.endpoint_id == endpoint_id)
                    .order_by(EndpointModel.model_id)
                )
            )
            assert loaded == [False, False]
            assert endpoint.studio_lane_refreshed_at is not None
            assert endpoint.studio_loaded_facts_version == 1
        assert transport.calls == 1
    finally:
        transport.release.set()
        if not worker_task.done():
            worker_task.cancel()
        await asyncio.gather(worker_task, return_exceptions=True)


async def test_worker_publication_lock_ends_at_admission_commit(
    isolated_engine, tmp_path
) -> None:
    """API writes run during I/O and wait only from publication until commit."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    endpoint_id = await _seed_refresh_endpoint(factory)
    transport = HeldStatus()
    store = LocalFileSecretStore(tmp_path / "secrets")
    published, release_commit = asyncio.Event(), asyncio.Event()
    change = sa.update(ModelEndpoint).where(ModelEndpoint.endpoint_id == endpoint_id)

    async def refresh() -> None:
        """Pause after real publication while admission still owns its transaction."""
        async with factory() as worker:
            await _refresh_locked(worker, endpoint_id, transport, store)
            published.set()
            await release_commit.wait()
            await worker.commit()

    worker_task = asyncio.create_task(refresh())
    try:
        await asyncio.wait_for(transport.reached.wait(), timeout=5)
        async with factory() as during_io:
            await during_io.execute(sa.text("SET LOCAL lock_timeout = '500ms'"))
            await during_io.execute(change.values(label="API changed during probe"))
            await during_io.commit()
        transport.release.set()
        await asyncio.wait_for(published.wait(), timeout=5)
        async with factory() as blocked:
            await blocked.execute(sa.text("SET LOCAL lock_timeout = '100ms'"))
            with pytest.raises(DBAPIError) as error:
                await blocked.execute(change.values(label="not committed yet"))
            assert error.value.orig.sqlstate == "55P03"
            await blocked.rollback()
        assert not worker_task.done()
        release_commit.set()
        await asyncio.wait_for(worker_task, timeout=5)
        async with factory() as after_commit:
            await after_commit.execute(sa.text("SET LOCAL lock_timeout = '500ms'"))
            await after_commit.execute(change.values(label="API changed after commit"))
            await after_commit.commit()
        async with factory() as reader:
            endpoint = await reader.get(ModelEndpoint, endpoint_id)
            assert endpoint.label == "API changed after commit"
            assert endpoint.studio_lane_refreshed_at is not None
            assert (
                await reader.scalar(
                    sa.select(EndpointModel.loaded).where(
                        EndpointModel.endpoint_id == endpoint_id,
                        EndpointModel.model_id == "test/model-b",
                    )
                )
                is True
            )
        assert transport.calls == 1
    finally:
        transport.release.set()
        release_commit.set()
        if not worker_task.done():
            worker_task.cancel()
        await asyncio.gather(worker_task, return_exceptions=True)


async def test_loaded_facts_counter_and_stamp_do_not_wake_owner(
    isolated_engine,
) -> None:
    """Counter and stamp bookkeeping sends no owner notice without fact changes."""
    from ge_api.services.live_changes import LIVE_CHANNEL

    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    endpoint_id = await _seed_refresh_endpoint(
        factory, stamp=datetime.now(UTC) - timedelta(hours=1)
    )
    heard = asyncio.Queue()

    def receive(_connection, _pid, _channel, payload):
        """Record committed subjects through an explicit marker barrier."""
        heard.put_nowait(payload)

    async with isolated_engine.connect() as listening:
        raw = (await listening.get_raw_connection()).driver_connection
        await raw.add_listener(LIVE_CHANNEL, receive)
        try:
            marker = f"counter-marker:{uuid4()}"
            async with factory() as writer:
                await writer.execute(
                    sa.update(ModelEndpoint)
                    .where(ModelEndpoint.endpoint_id == endpoint_id)
                    .values(
                        studio_lane_refreshed_at=None,
                        studio_loaded_facts_version=ModelEndpoint.studio_loaded_facts_version
                        + 1,
                    )
                )
                await writer.execute(sa.select(sa.func.pg_notify(LIVE_CHANNEL, marker)))
                await writer.commit()
            subjects = []
            while (subject := await asyncio.wait_for(heard.get(), 5)) != marker:
                subjects.append(subject)
            assert subjects == []
            async with factory() as reader:
                endpoint = await reader.get(ModelEndpoint, endpoint_id)
                assert endpoint.studio_loaded_facts_version == 1
                assert endpoint.studio_lane_refreshed_at is None
        finally:
            await raw.remove_listener(LIVE_CHANNEL, receive)


async def test_second_admission_pass_does_not_probe_while_holding_published_row(
    isolated_engine, tmp_path, bundle_storage, monkeypatch
) -> None:
    """Real joint admission probes once before publication and never under its locks."""
    from dataclasses import replace

    from test_job_submission import FakeRunner, make_service
    from test_studio_lane_admission import _job

    from ge_core.ports.runner import RunStatus
    from ge_worker import studio_admission

    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    endpoint_a = await _seed_refresh_endpoint(factory)
    endpoint_b = await _seed_refresh_endpoint(factory)
    async with factory.begin() as configure:
        await configure.execute(
            sa.update(ModelEndpoint)
            .where(ModelEndpoint.endpoint_id == endpoint_b)
            .values(public_url="https://studio-b.example.com")
        )
        for endpoint_id in (endpoint_a, endpoint_b):
            endpoint = await configure.get(ModelEndpoint, endpoint_id)
            alias = await configure.scalar(
                sa.select(EndpointModel.gateway_alias).where(
                    EndpointModel.endpoint_id == endpoint_id,
                    EndpointModel.model_id == "test/model-a",
                )
            )
            pending = _job(status=RunStatus.PENDING, alias=alias)
            pending.submitted_by = endpoint.user_id
            configure.add(pending)

    class JointStatus:
        """Hold B's first probe and detect network reads retaining A's row lock."""

        def __init__(self) -> None:
            """Expose the first pass without requiring an artificial second one."""
            self.a_calls = 0
            self.b_calls = 0
            self.first_b = asyncio.Event()
            self.release = asyncio.Event()
            self.api_blockers = []

        async def request(self, method: str, url: str, **kwargs) -> HttpResponse:
            """Attempt an independent API update during every actual Studio read."""
            del kwargs
            assert method == "GET" and url.endswith("/v1/status")
            async with factory() as api_a:
                await api_a.execute(sa.text("SET LOCAL lock_timeout = '100ms'"))
                try:
                    await api_a.execute(
                        sa.update(ModelEndpoint)
                        .where(ModelEndpoint.endpoint_id == endpoint_a)
                        .values(label="API writes during Studio request")
                    )
                    await api_a.commit()
                except DBAPIError as error:
                    self.api_blockers.append(error.orig.sqlstate)
            if "studio-b.example.com" in url:
                self.b_calls += 1
                if self.b_calls == 1:
                    self.first_b.set()
                    await self.release.wait()
            else:
                self.a_calls += 1
            return HttpResponse(
                200,
                json.dumps(
                    {
                        "active_model": "test/model-a",
                        "model_identifier": "test/model-a",
                        "is_gguf": True,
                        "gguf_variant": "Q4_K_M",
                        "context_length": 4096,
                        "parallel_slots": 1,
                    }
                ).encode(),
            )

    transport = JointStatus()
    monkeypatch.setattr(studio_admission, "HttpxEndpointTransport", lambda: transport)
    monkeypatch.setattr(studio_admission, "Resolver", PublicResolver)
    store = LocalFileSecretStore(tmp_path / "secrets")
    joint_finished, release_commit = asyncio.Event(), asyncio.Event()

    async def joint_admission() -> None:
        """Run the actual settling and final load passes before one admission commit."""
        async with factory() as worker:
            runner = FakeRunner()
            service = make_service(
                worker, runner, data_dir=tmp_path / "worker", storage=bundle_storage
            )
            service._services = replace(  # noqa: SLF001
                service._services,
                runners={"gcpbatch": runner},
                secrets=store,  # noqa: SLF001
            )
            await worker.execute(
                sa.text(
                    "SELECT pg_advisory_xact_lock(hashtext(current_database()), :key)"
                ),
                {"key": 0x474521},
            )
            await service._joint_admission(worker)  # noqa: SLF001
            joint_finished.set()
            await release_commit.wait()
            await worker.commit()

    async with factory() as held_b:
        worker_task = asyncio.create_task(joint_admission())
        try:
            await asyncio.wait_for(transport.first_b.wait(), timeout=5)
            await asyncio.wait_for(
                held_b.execute(
                    sa.update(ModelEndpoint)
                    .where(ModelEndpoint.endpoint_id == endpoint_b)
                    .values(probed_at=datetime.now(UTC))
                ),
                timeout=5,
            )
            async with factory() as api_a:
                await api_a.execute(sa.text("SET LOCAL lock_timeout = '100ms'"))
                await api_a.execute(
                    sa.update(ModelEndpoint)
                    .where(ModelEndpoint.endpoint_id == endpoint_a)
                    .values(label="API writes A while B response is held")
                )
                await api_a.commit()
            transport.release.set()
            await asyncio.wait_for(joint_finished.wait(), timeout=5)
            assert transport.api_blockers == []
            assert transport.a_calls == 1
            assert transport.b_calls == 1
            assert not worker_task.done()
            release_commit.set()
            await asyncio.wait_for(worker_task, timeout=5)
            async with factory() as reader:
                a = await reader.get(ModelEndpoint, endpoint_a)
                b = await reader.get(ModelEndpoint, endpoint_b)
                assert a.studio_lane_refreshed_at is not None
                assert b.studio_lane_refreshed_at is None
        finally:
            transport.release.set()
            release_commit.set()
            await held_b.rollback()
            await asyncio.wait_for(worker_task, timeout=5)

"""An unloaded (or staged) Studio target loads itself at admission instead
of only waiting (ticket 423). Field shapes mirror the recorded fixtures in
`packages/ge-core/tests/fixtures/studio_control/` (`v1_status_loaded.json`,
`v1_load_response_flashnext_64k.json`); the fake server here is stateful
because these scenarios span several calls whose answers must change
together (idle -> loading -> loaded), which a single static fixture cannot
express."""

from __future__ import annotations

import asyncio
import contextlib
import json
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_studio_lane_admission import _endpoint, _job

from ge_api.db.tables import StudioLoadJob as StudioLoadJobRow
from ge_api.db.tables.endpoints import ModelEndpoint
from ge_api.db.tables.gateway_routes import JobGatewayRoute
from ge_api.services.worker_wakes import worker_wakes
from ge_core.adapters.self_hosted_probe import HttpResponse
from ge_core.config import Settings
from ge_core.models.load_settings import published_load_settings
from ge_core.models.self_hosted import EndpointStatus
from ge_core.ports.runner import RunStatus
from ge_worker.studio_admission import _studio_load_outcome, studio_admission_for_tick


class _StudioServer:
    """One Studio endpoint. `/v1/status` always answers with whichever
    model `/v1/load` most recently loaded, so a probe after a load sees the
    real state -- the same invariant the real server has."""

    def __init__(
        self, model_id: str, display_name: str, *, parallel_slots: int = 4
    ) -> None:
        self.model_id = model_id
        self.display_name = display_name
        self.parallel_slots = parallel_slots
        #: The GGUF variant every route reports, as the recorded fixtures do.
        self.quant = "UD-IQ1_M"
        self.active_model: str | None = None
        self.context_length: int | None = None
        self.fail_load = False
        self.fail_message: str | None = None
        #: Set to block `/v1/load` forever, simulating a load that never
        #: returns; an expired durable lease is reported as interrupted on read.
        self.hang_load: asyncio.Event | None = None
        self.load_started = asyncio.Event()
        self.calls: list[tuple[str, str]] = []
        #: Every `/v1/load` body, and the body of the last load that was accepted.
        self.load_bodies: list[dict] = []
        self.loaded_with: dict = {}

    async def request(
        self,
        method: str,
        url: str,
        *,
        headers,
        resolved_ip: str,
        server_hostname: str,
        json_body=None,
    ) -> HttpResponse:
        _origin, _, raw_path = url.split("://", 1)[1].partition("/")
        path = f"/{raw_path}"
        self.calls.append((method, path))
        if method == "POST" and path == "/v1/load":
            self.load_bodies.append(dict(json_body))
            self.load_started.set()
            if self.hang_load is not None:
                await self.hang_load.wait()
            if self.fail_load:
                message = self.fail_message or "out of memory"
                return HttpResponse(
                    500, json.dumps({"error": {"message": message}}).encode()
                )
            self.active_model = json_body["model_path"]
            self.context_length = json_body["max_seq_length"]
            self.parallel_slots = json_body["n_parallel"]
            self.loaded_with = dict(json_body)
            body = {
                "model": self.active_model,
                "display_name": self.display_name,
                "context_length": json_body["max_seq_length"],
                "native_context_length": json_body["max_seq_length"],
                "parallel_slots": self.parallel_slots,
                "gguf_variant": self.quant,
            }
            return HttpResponse(200, json.dumps(body).encode())
        if method == "GET" and path == "/v1/status":
            body = {
                "active_model": self.active_model,
                "model_identifier": self.active_model,
                "loaded": [],
                "context_length": self.context_length,
                "is_gguf": self.active_model is not None,
                "gguf_variant": self.quant if self.active_model else None,
                "llama_cpp_installed_tag": "b10909",
                "parallel_slots": self.parallel_slots if self.active_model else None,
                # As recorded 2026-10-04 and 2026-10-07: the two modes read "auto"
                # when unset, the KV cache type and the argument list read null.
                "cache_type_kv": self.loaded_with.get("cache_type_kv"),
                "speculative_type": self.loaded_with.get("speculative_type", "auto"),
                "gpu_memory_mode": self.loaded_with.get("gpu_memory_mode", "auto"),
                "requested_llama_extra_args": self.loaded_with.get("llama_extra_args"),
            }
            return HttpResponse(200, json.dumps(body).encode())
        if method == "GET" and path == "/v1/models":
            body = {
                "data": [
                    {
                        "id": self.model_id,
                        "object": "model",
                        "owned_by": "unsloth-studio",
                        "loaded": self.active_model == self.model_id,
                        "quant": self.quant,
                        "display_name": self.display_name,
                    }
                ]
            }
            return HttpResponse(200, json.dumps(body).encode())
        if method == "GET" and path == "/v1/load-progress":
            done = self.active_model is not None
            body = {
                "phase": "ready" if done else "downloading",
                "bytes_loaded": 1 if done else 0,
                "bytes_total": 1,
                "fraction": 1.0 if done else 0.0,
            }
            return HttpResponse(200, json.dumps(body).encode())
        if method == "POST" and path == "/v1/messages":
            return HttpResponse(400, b"{}")
        return HttpResponse(404, b"{}")


class _FakeResolver:
    async def resolve(self, host: str) -> tuple[str, ...]:
        return ("93.184.216.34",)


class _UnusedStore:
    """The test endpoints carry no `upstream_key_secret_ref`; asserts the
    load path never needs a secret for a keyless endpoint."""

    async def get(self, ref: str) -> str:
        raise AssertionError("store.get must not be called for a keyless endpoint")


async def _tick(
    session,
    *,
    sessionmaker: async_sessionmaker,
    load_jobs: dict[UUID, asyncio.Task[None]],
    transport: _StudioServer,
    settings: Settings | None = None,
    claim_kinds: list[str] | None = None,
    claim_environments: list[str] | None = None,
):
    """Run one admission transaction and release its load tasks only on commit."""
    session.info.setdefault("studio_load_task_maps", []).append(load_jobs)
    had_local_loads = bool(load_jobs)
    admission = await studio_admission_for_tick(
        session,
        store=_UnusedStore(),
        settings=settings or Settings(),
        resolver=_FakeResolver(),
        transport=transport,
        proxy=None,
        sessionmaker=sessionmaker,
        load_jobs=load_jobs,
        claim_kinds=claim_kinds,
        claim_environments=claim_environments,
    )
    if not had_local_loads:
        assert load_jobs == {}
    await session.commit()
    return admission


@pytest.fixture
async def session(isolated_engine):
    """Use real outer commits in a newly created physical test database."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    async with factory() as committed_session:
        try:
            yield committed_session
        finally:
            # An uncommitted tick holds the endpoint row lock a cancelled load needs.
            await committed_session.rollback()
            tasks = {
                task
                for jobs in committed_session.info.get("studio_load_task_maps", [])
                for task in jobs.values()
            }
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


@pytest.fixture(autouse=True)
def _studio_listener_available():
    """Allow active loads to subscribe to cancellation events during each test."""
    worker_wakes.resync()
    try:
        yield
    finally:
        worker_wakes.disconnect()


async def _session_bound_sessionmaker(session) -> async_sessionmaker:
    """Give background loads independent connections to the test's physical database."""
    return async_sessionmaker(
        bind=session.bind, expire_on_commit=False, autoflush=False
    )


async def _stored_load(session, endpoint_id: UUID) -> StudioLoadJobRow:
    """Read the durable load outcome after a background transaction finishes."""
    row = await session.get(StudioLoadJobRow, endpoint_id, populate_existing=True)
    assert row is not None
    return row


async def _seed_load(
    session,
    endpoint,
    alias: str,
    *,
    minutes: int = 0,
    state: str = "loading",
    request_id: str | None = None,
    error: str | None = None,
) -> StudioLoadJobRow:
    """Write the identity and lease shape a committed Studio load owns."""
    now = datetime.now(UTC)
    endpoint.studio_load_expires_at = (
        now + timedelta(minutes=15 - minutes) if state == "loading" else None
    )
    row = StudioLoadJobRow(
        endpoint_id=endpoint.endpoint_id,
        load_request_id=request_id or f"req-{alias}",
        gateway_alias=alias,
        model_id=f"unsloth/{alias}",
        started_at=now - timedelta(minutes=minutes),
        state=state,
        error=error,
    )
    session.add(row)
    await session.flush()
    return row


async def test_an_unloaded_model_starts_one_load_and_admits_after_the_status_flips(
    session, users
) -> None:
    alias = "sh-00000100-model"
    model_id = f"unsloth/{alias}"
    endpoint, _model = await _endpoint(
        session,
        users,
        label="studio-load-a",
        alias=alias,
        parallel_slots=None,
        loaded=False,
    )
    job = _job(status=RunStatus.PENDING, alias=alias)
    session.add(job)
    await session.flush()

    server = _StudioServer(model_id, alias)
    sessionmaker = await _session_bound_sessionmaker(session)
    load_jobs: dict[UUID, asyncio.Task[None]] = {}

    first = await _tick(
        session, sessionmaker=sessionmaker, load_jobs=load_jobs, transport=server
    )

    assert first.blocked_job_ids == [job.job_id]
    assert first.wait_reasons[job.job_id] == f"loading {alias} on studio-load-a"
    assert first.load_failures == {}
    tracked = load_jobs[endpoint.endpoint_id]
    assert isinstance(tracked, asyncio.Task)
    await tracked
    assert (await _stored_load(session, endpoint.endpoint_id)).state == "loaded"
    await session.refresh(_model)
    assert _model.requested_load_options is None
    assert sum(1 for call in server.calls if call == ("POST", "/v1/load")) == 1

    second = await _tick(
        session, sessionmaker=sessionmaker, load_jobs=load_jobs, transport=server
    )

    assert second.blocked_job_ids == []
    assert second.reservations.get(job.job_id) == 1
    # Still exactly one load call -- the second tick admitted from the
    # refreshed row, it did not start a second load.
    assert sum(1 for call in server.calls if call == ("POST", "/v1/load")) == 1


async def test_a_model_unloaded_again_after_loading_gets_a_fresh_load(
    session, users
) -> None:
    """Addendum finding 2: a model that was loaded can go unloaded again
    (idle TTL, a restart, another load evicting it) with the worker having
    unloaded nothing itself. A stale "loaded" entry in the process-local
    registry must not block that -- a later candidate for the same alias
    starts a genuinely new load rather than reporting a phantom "loading"
    forever."""
    alias = "sh-00000106-model"
    model_id = f"unsloth/{alias}"
    endpoint, _model = await _endpoint(
        session,
        users,
        label="studio-load-f",
        alias=alias,
        parallel_slots=4,
        loaded=False,
    )
    first_job = _job(status=RunStatus.PENDING, alias=alias)
    session.add(first_job)
    await session.flush()

    server = _StudioServer(model_id, alias)
    sessionmaker = await _session_bound_sessionmaker(session)
    load_jobs: dict[UUID, asyncio.Task[None]] = {}

    first = await _tick(
        session, sessionmaker=sessionmaker, load_jobs=load_jobs, transport=server
    )
    assert first.blocked_job_ids == [first_job.job_id]
    await load_jobs[endpoint.endpoint_id]
    assert (await _stored_load(session, endpoint.endpoint_id)).state == "loaded"

    second = await _tick(
        session, sessionmaker=sessionmaker, load_jobs=load_jobs, transport=server
    )
    assert second.reservations.get(first_job.job_id) == 1

    # Studio unloads it on its own -- idle TTL, a restart, whatever the
    # cause; the worker never called `/v1/unload`.
    server.active_model = None
    # This later candidate arrives after the existing status-refresh window.
    await session.execute(
        sa.update(ModelEndpoint)
        .where(ModelEndpoint.endpoint_id == endpoint.endpoint_id)
        .values(studio_lane_refreshed_at=datetime.now(UTC) - timedelta(minutes=1))
    )
    second_job = _job(status=RunStatus.PENDING, alias=alias)
    session.add(second_job)
    await session.flush()

    third = await _tick(
        session, sessionmaker=sessionmaker, load_jobs=load_jobs, transport=server
    )

    # `first_job` was never claimed (this test drives admission directly, not
    # a full worker tick), so it is still a PENDING candidate too -- both
    # jobs wait on the fresh load.
    assert set(third.blocked_job_ids) == {first_job.job_id, second_job.job_id}
    assert third.wait_reasons[second_job.job_id] == f"loading {alias} on studio-load-f"
    assert third.load_failures == {}
    tracked = load_jobs[endpoint.endpoint_id]
    assert isinstance(tracked, asyncio.Task)
    await tracked
    assert (await _stored_load(session, endpoint.endpoint_id)).state == "loaded"
    # A genuinely second load was started -- not a phantom repeat of the
    # stale "loaded" reason.
    assert sum(1 for call in server.calls if call == ("POST", "/v1/load")) == 2

    fourth = await _tick(
        session, sessionmaker=sessionmaker, load_jobs=load_jobs, transport=server
    )
    assert fourth.reservations.get(first_job.job_id) == 1
    assert fourth.reservations.get(second_job.job_id) == 1


async def test_a_staged_never_loaded_model_is_loadable_too(session, users) -> None:
    """Addendum: a model Studio has listed but never activated (`loaded`
    left NULL, distinct from an explicit `False`) counts as loadable, not
    refused -- only a gateway_alias with no EndpointModel row at all (never
    fetched) would be refused, and that case never reaches this function
    (the join that builds candidates requires the row to exist)."""
    alias = "sh-00000101-model"
    model_id = f"unsloth/{alias}"
    endpoint, _model = await _endpoint(
        session,
        users,
        label="studio-load-staged",
        alias=alias,
        parallel_slots=None,
        loaded=None,
    )
    job = _job(status=RunStatus.PENDING, alias=alias)
    session.add(job)
    await session.flush()

    server = _StudioServer(model_id, alias)
    sessionmaker = await _session_bound_sessionmaker(session)
    load_jobs: dict[UUID, asyncio.Task[None]] = {}

    admission = await _tick(
        session, sessionmaker=sessionmaker, load_jobs=load_jobs, transport=server
    )

    assert admission.blocked_job_ids == [job.job_id]
    assert admission.wait_reasons[job.job_id].startswith("loading")
    assert endpoint.endpoint_id in load_jobs
    # Await completion before the isolated database is disposed.
    await load_jobs[endpoint.endpoint_id]


async def test_two_jobs_for_the_same_model_share_one_load(session, users) -> None:
    alias = "sh-00000102-model"
    model_id = f"unsloth/{alias}"
    endpoint, _model = await _endpoint(
        session,
        users,
        label="studio-load-b",
        alias=alias,
        parallel_slots=None,
        loaded=False,
    )
    job_a = _job(status=RunStatus.PENDING, alias=alias)
    job_b = _job(status=RunStatus.PENDING, alias=alias)
    session.add_all([job_a, job_b])
    await session.flush()

    server = _StudioServer(model_id, alias)
    sessionmaker = await _session_bound_sessionmaker(session)
    load_jobs: dict[UUID, asyncio.Task[None]] = {}

    admission = await _tick(
        session, sessionmaker=sessionmaker, load_jobs=load_jobs, transport=server
    )

    assert set(admission.blocked_job_ids) == {job_a.job_id, job_b.job_id}
    assert admission.wait_reasons[job_a.job_id] == f"loading {alias} on studio-load-b"
    assert admission.wait_reasons[job_b.job_id] == f"loading {alias} on studio-load-b"
    await load_jobs[endpoint.endpoint_id]
    # Exactly one load call -- job_b joined job_a's in-flight load instead
    # of starting a second one.
    assert sum(1 for call in server.calls if call == ("POST", "/v1/load")) == 1


async def test_a_job_that_would_evict_an_in_use_model_is_held(session, users) -> None:
    """Safety: an endpoint already serving a running job must not be evicted
    to load a different model -- the candidate waits instead."""
    running_alias = "sh-00000103-running"
    wanted_alias = "sh-00000103-wanted"
    endpoint, _running_model = await _endpoint(
        session,
        users,
        label="studio-load-c",
        alias=running_alias,
        parallel_slots=2,
        loaded=True,
    )
    # A second model on the SAME endpoint, not currently loaded.
    from ge_api.db.tables import EndpointModel

    wanted_model = EndpointModel(
        endpoint_id=endpoint.endpoint_id,
        model_id=f"unsloth/{wanted_alias}",
        display_name=wanted_alias,
        gateway_alias=wanted_alias,
        parallel_slots=None,
        loaded=False,
        seen_at=datetime.now(UTC),
    )
    session.add(wanted_model)
    running = _job(status=RunStatus.RUNNING, alias=running_alias, n_concurrent_trials=1)
    pending = _job(status=RunStatus.PENDING, alias=wanted_alias)
    session.add_all([running, pending])
    await session.flush()

    server = _StudioServer(f"unsloth/{wanted_alias}", wanted_alias)
    sessionmaker = await _session_bound_sessionmaker(session)
    load_jobs: dict[UUID, asyncio.Task[None]] = {}

    admission = await _tick(
        session, sessionmaker=sessionmaker, load_jobs=load_jobs, transport=server
    )

    assert admission.blocked_job_ids == [pending.job_id]
    assert admission.wait_reasons[pending.job_id] == (
        f"waiting for studio-load-c's current model to finish before loading "
        f"{wanted_alias}"
    )
    assert admission.load_failures == {}
    # No load was ever attempted -- the running job's model was protected.
    assert endpoint.endpoint_id not in load_jobs
    assert all(call != ("POST", "/v1/load") for call in server.calls)


async def test_a_failed_load_fails_the_job(session, users) -> None:
    alias = "sh-00000104-model"
    model_id = f"unsloth/{alias}"
    endpoint, _model = await _endpoint(
        session,
        users,
        label="studio-load-d",
        alias=alias,
        parallel_slots=None,
        loaded=False,
    )
    job = _job(status=RunStatus.PENDING, alias=alias)
    session.add(job)
    await session.flush()

    server = _StudioServer(model_id, alias)
    server.fail_load = True
    sessionmaker = await _session_bound_sessionmaker(session)
    load_jobs: dict[UUID, asyncio.Task[None]] = {}

    first = await _tick(
        session, sessionmaker=sessionmaker, load_jobs=load_jobs, transport=server
    )
    assert first.blocked_job_ids == [job.job_id]
    await load_jobs[endpoint.endpoint_id]
    assert (await _stored_load(session, endpoint.endpoint_id)).state == "failed"

    second = await _tick(
        session, sessionmaker=sessionmaker, load_jobs=load_jobs, transport=server
    )

    assert second.blocked_job_ids == []
    assert job.job_id in second.load_failures
    reason, retryable = second.load_failures[job.job_id]
    assert "out of memory" in reason
    assert retryable is True
    # The finished task handle retires; the durable failure remains readable.
    assert endpoint.endpoint_id not in load_jobs


async def test_the_automatic_load_sends_the_settings_the_model_was_last_loaded_with(
    session, users
) -> None:
    """The worker's own load sends the model's remembered settings to Studio."""
    alias = "sh-00000120-model"
    endpoint, model = await _endpoint(
        session,
        users,
        label="studio-load-settings",
        alias=alias,
        parallel_slots=2,
        loaded=False,
    )
    model.context_length = 32768
    model.quantization = "UD-IQ1_M"
    model.load_settings = {
        "cache_type_kv": "q8_0",
        "speculative_type": "off",
        "gpu_memory_mode": "manual",
        "llama_extra_args": ("--top-k", "1"),
    }
    job = _job(status=RunStatus.PENDING, alias=alias)
    session.add(job)
    await session.flush()

    server = _StudioServer(f"unsloth/{alias}", alias, parallel_slots=2)
    load_jobs: dict[UUID, asyncio.Task[None]] = {}
    await _tick(
        session,
        sessionmaker=await _session_bound_sessionmaker(session),
        load_jobs=load_jobs,
        transport=server,
    )
    await load_jobs[endpoint.endpoint_id]

    (sent,) = server.load_bodies
    assert sent["max_seq_length"] == 32768
    assert sent["n_parallel"] == 2
    assert sent["gguf_variant"] == "UD-IQ1_M"
    assert sent["cache_type_kv"] == "q8_0"
    assert sent["speculative_type"] == "off"
    assert sent["gpu_memory_mode"] == "manual"
    assert sent["llama_extra_args"] == ["--top-k", "1"]
    # The post-load refresh read the same settings back from the server's status.
    await session.refresh(model)
    assert model.load_settings["cache_type_kv"] == "q8_0"
    assert model.load_settings["llama_extra_args"] == ("--top-k", "1")


async def test_the_automatic_load_of_a_model_with_no_settings_clears_arguments(
    session, users
) -> None:
    """No setting is sent but the empty argument list, which stops Studio keeping
    the previous load's (measured 2026-10-07)."""
    alias = "sh-00000121-model"
    endpoint, _model = await _endpoint(
        session,
        users,
        label="studio-load-plain",
        alias=alias,
        parallel_slots=None,
        loaded=False,
    )
    session.add(_job(status=RunStatus.PENDING, alias=alias))
    await session.flush()

    server = _StudioServer(f"unsloth/{alias}", alias)
    load_jobs: dict[UUID, asyncio.Task[None]] = {}
    await _tick(
        session,
        sessionmaker=await _session_bound_sessionmaker(session),
        load_jobs=load_jobs,
        transport=server,
    )
    await load_jobs[endpoint.endpoint_id]

    (sent,) = server.load_bodies
    assert set(sent) == {
        "model_path",
        "max_seq_length",
        "n_parallel",
        "force_cancel_active",
        "load_request_id",
        "llama_extra_args",
    }
    assert sent["llama_extra_args"] == []


async def test_a_stored_argument_studio_refuses_fails_the_job_with_its_message(
    session, users
) -> None:
    """A remembered argument Studio refuses fails the job with Studio's message."""
    alias = "sh-00000122-model"
    endpoint, model = await _endpoint(
        session,
        users,
        label="studio-load-refused",
        alias=alias,
        parallel_slots=None,
        loaded=False,
    )
    model.load_settings = {"llama_extra_args": ("--port", "9")}
    job = _job(status=RunStatus.PENDING, alias=alias)
    job.gateway_route.model_load_settings = model.load_settings
    session.add(job)
    await session.flush()

    server = _StudioServer(f"unsloth/{alias}", alias)
    server.fail_load = True
    server.fail_message = "llama_extra_args: --port is managed by Unsloth"
    sessionmaker = await _session_bound_sessionmaker(session)
    load_jobs: dict[UUID, asyncio.Task[None]] = {}
    await _tick(
        session, sessionmaker=sessionmaker, load_jobs=load_jobs, transport=server
    )
    await load_jobs[endpoint.endpoint_id]
    second = await _tick(
        session, sessionmaker=sessionmaker, load_jobs=load_jobs, transport=server
    )

    reason, _retryable = second.load_failures[job.job_id]
    assert "--port is managed by Unsloth" in reason
    # One load, with the argument: no silent second try without it.
    assert [body.get("llama_extra_args") for body in server.load_bodies] == [
        ["--port", "9"]
    ]


_KEY = "hunter2-hunter2-xyz"


async def test_a_failed_loads_stored_error_masks_an_argument_studio_echoes(
    session, users
) -> None:
    """The error lands on the run, which anyone who sees the run reads, and Studio
    words it: an argument value it repeats is masked as the endpoint's key is."""
    alias = "sh-00000146-model"
    private_path = "/Users/owner/private/adapter-v7.gguf"
    endpoint, model = await _endpoint(
        session,
        users,
        label="studio-load-echo",
        alias=alias,
        parallel_slots=None,
        loaded=False,
    )
    model.load_settings = {
        "llama_extra_args": ("--lora-scaled", private_path, f"--api-key={_KEY}")
    }
    job = _job(status=RunStatus.PENDING, alias=alias)
    session.add(job)
    await session.flush()

    server = _StudioServer(f"unsloth/{alias}", alias)
    server.fail_load = True
    server.fail_message = (
        f"llama-server exited: --lora-scaled cannot open {private_path} "
        f"(--api-key={_KEY})"
    )
    sessionmaker = await _session_bound_sessionmaker(session)
    load_jobs: dict[UUID, asyncio.Task[None]] = {}
    await _tick(
        session, sessionmaker=sessionmaker, load_jobs=load_jobs, transport=server
    )
    await load_jobs[endpoint.endpoint_id]
    second = await _tick(
        session, sessionmaker=sessionmaker, load_jobs=load_jobs, transport=server
    )

    reason, _retryable = second.load_failures[job.job_id]
    # The server's own words stay; every argument token it repeated is masked.
    assert "llama-server exited:" in reason and "cannot open" in reason
    assert private_path not in reason
    assert _KEY not in reason
    assert "--lora-scaled" not in reason


async def test_the_argument_columns_bound_total_characters_not_elements(
    session, users
) -> None:
    """Two arguments over the parser's 32,768-character bound are refused by the
    table too, where a count of elements would have let them in."""
    _endpoint_row, model = await _endpoint(
        session,
        users,
        label="studio-load-bound",
        alias="sh-00000147-model",
        parallel_slots=None,
        loaded=False,
    )
    model.load_settings = {"llama_extra_args": ("a" * 16_384, "b" * 16_384)}
    await session.flush()
    with pytest.raises(IntegrityError):
        async with session.begin_nested():
            model.load_settings = {"llama_extra_args": ("a" * 16_384, "b" * 16_385)}
            await session.flush()


async def test_an_expired_load_is_replaced_before_admitting_its_job(
    session, users
) -> None:
    """A queued job replaces an expired same-alias request without retrying its id."""
    alias = "sh-00000105-model"
    model_id = f"unsloth/{alias}"
    endpoint, _model = await _endpoint(
        session,
        users,
        label="studio-load-e",
        alias=alias,
        parallel_slots=None,
        loaded=False,
    )
    job = _job(status=RunStatus.PENDING, alias=alias)
    session.add(job)
    await session.flush()

    server = _StudioServer(model_id, alias)
    server.hang_load = asyncio.Event()  # never set -- the load never returns
    sessionmaker = await _session_bound_sessionmaker(session)
    load_jobs: dict[UUID, asyncio.Task[None]] = {}

    first = await _tick(
        session, sessionmaker=sessionmaker, load_jobs=load_jobs, transport=server
    )
    assert first.blocked_job_ids == [job.job_id]
    tracked = load_jobs[endpoint.endpoint_id]
    await asyncio.wait_for(server.load_started.wait(), timeout=5)
    original_request_id = server.load_bodies[0]["load_request_id"]
    # A queued job starts a new request once the old request's lease expires.
    endpoint.studio_load_expires_at = datetime.now(UTC) - timedelta(minutes=1)
    await session.flush()
    server.hang_load = None

    second = await _tick(
        session, sessionmaker=sessionmaker, load_jobs=load_jobs, transport=server
    )

    assert second.blocked_job_ids == [job.job_id]
    assert second.reservations == {}
    assert second.load_failures == {}
    assert second.wait_reasons[job.job_id] == f"loading {alias} on studio-load-e"
    replacement = load_jobs[endpoint.endpoint_id]
    assert replacement is not tracked
    with contextlib.suppress(asyncio.CancelledError):
        await tracked
    assert tracked.cancelled()
    await replacement
    stored = await _stored_load(session, endpoint.endpoint_id)
    assert stored.state == "loaded"
    assert stored.load_request_id != original_request_id
    assert stored.gateway_alias == alias
    assert len(server.load_bodies) == 2
    assert server.load_bodies[1]["load_request_id"] == stored.load_request_id
    assert sum(call == ("POST", "/v1/load") for call in server.calls) == 2

    third = await _tick(
        session, sessionmaker=sessionmaker, load_jobs=load_jobs, transport=server
    )

    assert third.reservations == {job.job_id: 1}
    assert third.blocked_job_ids == []
    assert third.load_failures == {}
    assert sum(call == ("POST", "/v1/load") for call in server.calls) == 2


async def test_a_load_committed_after_the_candidate_read_is_not_loaded_twice(
    session, users
) -> None:
    """Controller review: red before -- a load whose commit landed between the
    candidate read and this decision was dropped as stale and loaded again."""
    alias = "sh-00000107-model"
    endpoint, _model = await _endpoint(
        session,
        users,
        label="studio-load-g",
        alias=alias,
        parallel_slots=2,
        loaded=True,
    )
    server = _StudioServer(f"unsloth/{alias}", alias)
    await _seed_load(
        session, endpoint, alias, state="loaded", request_id="req-committed"
    )
    await session.commit()
    load_jobs: dict[UUID, asyncio.Task[None]] = {}

    outcome = await _studio_load_outcome(
        session,
        endpoint_id=endpoint.endpoint_id,
        gateway_alias=alias,
        model_name=alias,
        label="studio-load-g",
        endpoint_in_use=False,
        store=_UnusedStore(),
        settings=Settings(),
        resolver=_FakeResolver(),
        transport=server,
        proxy=None,
        sessionmaker=await _session_bound_sessionmaker(session),
        jobs=load_jobs,
    )

    assert not outcome.failed
    assert (
        await _stored_load(session, endpoint.endpoint_id)
    ).load_request_id == "req-committed"
    assert load_jobs == {}
    assert all(call != ("POST", "/v1/load") for call in server.calls)


async def _second_model(session, endpoint, alias: str, *, loaded: bool, slots):
    from ge_api.db.tables import EndpointModel

    row = EndpointModel(
        endpoint_id=endpoint.endpoint_id,
        model_id=f"unsloth/{alias}",
        display_name=alias,
        gateway_alias=alias,
        parallel_slots=slots,
        loaded=loaded,
        seen_at=datetime.now(UTC),
    )
    session.add(row)
    await session.flush()
    return row


def _hung() -> asyncio.Task[None]:
    """Keep a local task handle alive until explicit cleanup or replacement."""
    return asyncio.create_task(asyncio.Event().wait())


async def _settle(task: asyncio.Task[None]) -> None:
    """Explicitly cancel a synthetic local handle before database teardown."""
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


async def test_a_loaded_alias_is_held_while_another_model_loads_on_its_endpoint(
    session, users
) -> None:
    """Codex P1: red before -- a job for the loaded model was admitted while a
    load of another model on the same box was about to evict it."""
    endpoint, _loaded = await _endpoint(
        session, users, label="studio-load-h", alias="sh-00000108-a", parallel_slots=2
    )
    await _second_model(session, endpoint, "sh-00000108-b", loaded=False, slots=None)
    job_a = _job(status=RunStatus.PENDING, alias="sh-00000108-a")
    session.add(job_a)
    await session.flush()
    await _seed_load(session, endpoint, "sh-00000108-b")
    load_jobs = {endpoint.endpoint_id: _hung()}
    server = _StudioServer("unsloth/sh-00000108-a", "sh-00000108-a")
    server.active_model = "unsloth/sh-00000108-a"

    admission = await _tick(
        session,
        sessionmaker=await _session_bound_sessionmaker(session),
        load_jobs=load_jobs,
        transport=server,
    )

    assert job_a.job_id not in admission.reservations
    assert admission.wait_reasons[job_a.job_id] == (
        "waiting for the load on studio-load-h to finish"
    )
    await _settle(load_jobs[endpoint.endpoint_id])


async def test_a_run_needing_two_models_on_one_studio_endpoint_fails(
    session, users
) -> None:
    """Codex P2: red before -- the worker swapped the agent and judge models
    in and out forever; one Studio endpoint serves one model at a time."""
    endpoint, _agent = await _endpoint(
        session,
        users,
        label="studio-load-i",
        alias="sh-00000109-a",
        parallel_slots=None,
        loaded=False,
    )
    await _second_model(session, endpoint, "sh-00000109-j", loaded=False, slots=None)
    job = _job(
        status=RunStatus.PENDING, alias="sh-00000109-a", judge_alias="sh-00000109-j"
    )
    session.add(job)
    await session.flush()
    server = _StudioServer("unsloth/sh-00000109-a", "sh-00000109-a")
    load_jobs: dict[UUID, asyncio.Task[None]] = {}

    admission = await _tick(
        session,
        sessionmaker=await _session_bound_sessionmaker(session),
        load_jobs=load_jobs,
        transport=server,
    )

    assert admission.load_failures[job.job_id] == (
        "this run needs two models loaded on studio-load-i at once",
        False,
    )
    assert load_jobs == {}
    assert all(call != ("POST", "/v1/load") for call in server.calls)


async def test_a_worker_never_loads_for_a_kind_it_does_not_claim(
    session, users
) -> None:
    """Codex P1: red before -- every worker pool started loads for jobs it
    could never claim, outside the registry of the pool that would."""
    alias = "sh-00000110-model"
    endpoint, _model = await _endpoint(
        session,
        users,
        label="studio-load-j",
        alias=alias,
        parallel_slots=None,
        loaded=False,
    )
    job = _job(status=RunStatus.PENDING, alias=alias)
    session.add(job)
    await session.flush()
    server = _StudioServer(f"unsloth/{alias}", alias)
    load_jobs: dict[UUID, asyncio.Task[None]] = {}

    admission = await _tick(
        session,
        sessionmaker=await _session_bound_sessionmaker(session),
        load_jobs=load_jobs,
        transport=server,
        claim_kinds=["validity_gate"],
    )

    assert admission.wait_reasons[job.job_id] == "model not loaded on studio-load-j"
    assert endpoint.endpoint_id not in load_jobs


async def test_a_worker_never_loads_for_an_environment_it_does_not_serve(
    session, users
) -> None:
    """Codex (PR 430): a split-lane worker must not swap a model for a job it
    can never claim."""
    alias = "sh-00000120-model"
    endpoint, _model = await _endpoint(
        session,
        users,
        label="studio-load-n",
        alias=alias,
        parallel_slots=None,
        loaded=False,
    )
    job = _job(status=RunStatus.PENDING, alias=alias, environment="gke", sandbox=True)
    session.add(job)
    await session.flush()
    load_jobs: dict[UUID, asyncio.Task[None]] = {}

    admission = await _tick(
        session,
        sessionmaker=await _session_bound_sessionmaker(session),
        load_jobs=load_jobs,
        transport=_StudioServer(f"unsloth/{alias}", alias),
        claim_environments=["docker", "gcpbatch"],
    )

    assert job.job_id not in admission.wait_reasons
    assert job.job_id not in admission.blocked_job_ids
    assert endpoint.endpoint_id not in load_jobs


async def test_an_unclaimable_job_leaves_an_expired_load_untouched(
    session, users
) -> None:
    """An unclaimable job does not authorize sweeping an expired durable load."""
    alias = "sh-00000121-model"
    endpoint, _model = await _endpoint(
        session,
        users,
        label="studio-load-o",
        alias=alias,
        parallel_slots=None,
        loaded=False,
    )
    job = _job(status=RunStatus.PENDING, alias=alias)
    session.add(job)
    await session.flush()
    await _seed_load(session, endpoint, alias, minutes=16)
    hung = _hung()
    load_jobs = {endpoint.endpoint_id: hung}

    server = _StudioServer(_model.model_id, _model.gateway_alias)
    await _tick(
        session,
        sessionmaker=await _session_bound_sessionmaker(session),
        load_jobs=load_jobs,
        transport=server,
        claim_kinds=["validity_gate"],
    )

    assert load_jobs[endpoint.endpoint_id] is hung
    assert not hung.done()
    stored = await _stored_load(session, endpoint.endpoint_id)
    assert stored.load_request_id == f"req-{alias}"
    assert stored.state == "loading"
    assert all(call != ("POST", "/v1/load") for call in server.calls)
    await _settle(hung)
    assert hung.cancelled()


async def test_a_hung_load_of_another_alias_is_evicted_for_the_waiting_job(
    session, users
) -> None:
    """An explicit waiting job can replace another alias after its lease expires."""
    alias = "sh-00000111-wanted"
    endpoint, _model = await _endpoint(
        session,
        users,
        label="studio-load-k",
        alias=alias,
        parallel_slots=None,
        loaded=False,
    )
    abandoned_alias = "sh-00000111-abandoned"
    await _second_model(session, endpoint, abandoned_alias, loaded=False, slots=None)
    abandoned_job = _job(status=RunStatus.PENDING, alias=abandoned_alias)
    session.add(abandoned_job)
    await session.flush()
    server = _StudioServer(f"unsloth/{alias}", alias)
    server.hang_load = asyncio.Event()
    sessionmaker = await _session_bound_sessionmaker(session)
    load_jobs: dict[UUID, asyncio.Task[None]] = {}
    first = await _tick(
        session, sessionmaker=sessionmaker, load_jobs=load_jobs, transport=server
    )
    assert first.blocked_job_ids == [abandoned_job.job_id]
    hung = load_jobs[endpoint.endpoint_id]
    await asyncio.wait_for(server.load_started.wait(), timeout=5)
    original_request_id = server.load_bodies[0]["load_request_id"]
    abandoned_job.status = RunStatus.CANCELLED
    endpoint.studio_load_expires_at = datetime.now(UTC) - timedelta(minutes=1)
    job = _job(status=RunStatus.PENDING, alias=alias)
    session.add(job)
    await session.flush()
    server.hang_load = None

    admission = await _tick(
        session,
        sessionmaker=sessionmaker,
        load_jobs=load_jobs,
        transport=server,
    )

    assert admission.blocked_job_ids == [job.job_id]
    assert admission.reservations == {}
    assert admission.load_failures == {}
    assert admission.wait_reasons[job.job_id] == f"loading {alias} on studio-load-k"
    replacement = load_jobs[endpoint.endpoint_id]
    assert replacement is not hung
    with contextlib.suppress(asyncio.CancelledError):
        await hung
    assert hung.cancelled()
    await replacement
    stored = await _stored_load(session, endpoint.endpoint_id)
    assert stored.gateway_alias == alias
    assert stored.load_request_id != original_request_id
    assert stored.state == "loaded"
    assert [body["model_path"] for body in server.load_bodies] == [
        f"unsloth/{abandoned_alias}",
        f"unsloth/{alias}",
    ]
    assert server.load_bodies[1]["load_request_id"] == stored.load_request_id
    assert sum(call == ("POST", "/v1/load") for call in server.calls) == 2


async def test_an_expired_load_without_candidates_is_not_swept(session, users) -> None:
    """With no candidate, an expired load is neither swept nor automatically retried."""
    endpoint, _model = await _endpoint(
        session,
        users,
        label="studio-load-l",
        alias="sh-00000112-model",
        parallel_slots=None,
        loaded=False,
    )
    await _seed_load(session, endpoint, "sh-00000112-model", minutes=16)
    hung = _hung()
    load_jobs = {endpoint.endpoint_id: hung}

    server = _StudioServer(_model.model_id, _model.gateway_alias)
    await _tick(
        session,
        sessionmaker=await _session_bound_sessionmaker(session),
        load_jobs=load_jobs,
        transport=server,
    )

    assert load_jobs[endpoint.endpoint_id] is hung
    assert not hung.done()
    stored = await _stored_load(session, endpoint.endpoint_id)
    assert stored.load_request_id == "req-sh-00000112-model"
    assert stored.state == "loading"
    assert all(call != ("POST", "/v1/load") for call in server.calls)
    await _settle(hung)
    assert hung.cancelled()


async def test_worker_close_cancels_an_in_flight_studio_load(tmp_path) -> None:
    """Codex P2: red before -- close() left the load task to be cut off by
    engine disposal mid-refresh."""
    from dataclasses import replace
    from unittest.mock import Mock

    from ge_core.adapters.factory import build_services
    from ge_worker.service import JobService
    from ge_worker.settings import WorkerSettings

    services = build_services(Settings(_env_file=None, data_dir=tmp_path))
    worker = JobService(Mock(), replace(services), WorkerSettings(_env_file=None))
    load = _hung()
    worker._studio_load_jobs[uuid4()] = load  # noqa: SLF001

    await worker.close()

    assert load.cancelled()
    assert worker._studio_load_jobs == {}  # noqa: SLF001


async def test_a_studio_load_error_echoing_a_key_is_scrubbed_before_it_is_stored(
    session, users
) -> None:
    """Codex security: red before -- the endpoint controls the error text, and
    an echoed key reached `last_error`, which /runs shows to non-owners."""
    alias = "sh-00000114-model"
    endpoint, _model = await _endpoint(
        session,
        users,
        label="studio-load-m",
        alias=alias,
        parallel_slots=None,
        loaded=False,
    )
    job = _job(status=RunStatus.PENDING, alias=alias)
    session.add(job)
    await session.flush()
    leaked = "sk-proj-" + "Q7wXk2Lm9" * 6
    server = _StudioServer(f"unsloth/{alias}", alias)
    server.fail_load = True
    server.fail_message = f"bad Authorization: Bearer {leaked}"
    sessionmaker = await _session_bound_sessionmaker(session)
    load_jobs: dict[UUID, asyncio.Task[None]] = {}

    await _tick(
        session, sessionmaker=sessionmaker, load_jobs=load_jobs, transport=server
    )
    await load_jobs[endpoint.endpoint_id]
    second = await _tick(
        session, sessionmaker=sessionmaker, load_jobs=load_jobs, transport=server
    )

    reason, _retryable = second.load_failures[job.job_id]
    assert leaked not in reason
    assert "redacted" in reason


async def test_a_key_shaped_catalog_label_is_scrubbed_before_the_job_records_it(
    session, users
) -> None:
    """Codex security (PR 430): the endpoint controls display_name too, and the
    assembled failure text reaches public `last_error`."""
    from ge_worker import store as worker_store

    alias = "sh-00000123-model"
    endpoint, model = await _endpoint(
        session,
        users,
        label="studio-load-q",
        alias=alias,
        parallel_slots=None,
        loaded=False,
    )
    leaked = "sk-proj-" + "Q7wXk2Lm9" * 6
    model.display_name = leaked
    job = _job(status=RunStatus.PENDING, alias=alias)
    session.add(job)
    await session.flush()
    server = _StudioServer(f"unsloth/{alias}", alias)
    server.fail_load = True
    server.fail_message = "no room"
    sessionmaker = await _session_bound_sessionmaker(session)
    load_jobs: dict[UUID, asyncio.Task[None]] = {}

    await _tick(
        session, sessionmaker=sessionmaker, load_jobs=load_jobs, transport=server
    )
    await load_jobs[endpoint.endpoint_id]
    second = await _tick(
        session, sessionmaker=sessionmaker, load_jobs=load_jobs, transport=server
    )
    reason, retryable = second.load_failures[job.job_id]
    await worker_store.fail_studio_load(
        session, job, error=reason, failure_retryable=retryable
    )

    assert leaked not in (job.last_error or "")
    assert "redacted" in (job.last_error or "")


def test_a_studio_error_is_scrubbed_of_the_endpoint_key_it_was_sent() -> None:
    from ge_api.services.studio_control import _truncate_error

    key = "studio-endpoint-key-" + "a1B2c3D4" * 3
    assert key not in _truncate_error(f"401 for {key}", (key,))


async def test_a_load_that_changes_the_quantization_fails_the_job_instead_of_admitting(
    session, users
) -> None:
    """Codex P1 (ticket 440): the post-load refresh can rewrite the alias's
    quantization; the run was frozen against the old one and must not launch."""
    alias = "sh-00000140-model"
    model_id = f"unsloth/{alias}"
    endpoint, model = await _endpoint(
        session,
        users,
        label="studio-load-q",
        alias=alias,
        parallel_slots=None,
        loaded=False,
    )
    model.quantization = "UD-IQ1_M"
    job = _job(status=RunStatus.PENDING, alias=alias)
    job.gateway_route.model_quantization = "UD-IQ1_M"
    session.add(job)
    await session.flush()
    job_id = job.job_id

    server = _StudioServer(model_id, alias)
    server.quant = "UD-Q4_K_XL"
    sessionmaker = await _session_bound_sessionmaker(session)
    load_jobs: dict[UUID, asyncio.Task[None]] = {}

    first = await _tick(
        session, sessionmaker=sessionmaker, load_jobs=load_jobs, transport=server
    )
    assert first.blocked_job_ids == [job_id]
    await load_jobs[endpoint.endpoint_id]
    assert (await _stored_load(session, endpoint.endpoint_id)).state == "failed"
    assert (
        "requested UD-IQ1_M, actual UD-Q4_K_XL"
        in (await _stored_load(session, endpoint.endpoint_id)).error
    )
    load_error = (await _stored_load(session, endpoint.endpoint_id)).error
    # The worker's next tick opens a fresh session; drop the setup's cached rows.
    session.expire_all()

    second = await _tick(
        session, sessionmaker=sessionmaker, load_jobs=load_jobs, transport=server
    )

    assert job_id not in second.reservations
    assert second.load_failures[job_id] == (
        f"loading {alias} on studio-load-q failed: {load_error}",
        True,
    )


async def test_a_route_whose_sampling_no_longer_matches_the_model_fails_the_job(
    session, users
) -> None:
    """The deployment sends the model's sampling as it stands now, so a run that
    froze other values must not launch and record what it did not use."""
    alias = "sh-00000143-model"
    model_id = f"unsloth/{alias}"
    endpoint, model = await _endpoint(
        session,
        users,
        label="studio-load-t",
        alias=alias,
        parallel_slots=None,
        loaded=False,
    )
    model.sampling = {"temperature": 1.0}
    job = _job(status=RunStatus.PENDING, alias=alias)
    job.gateway_route.model_sampling = {"temperature": 0.6, "top_p": 0.95}
    session.add(job)
    await session.flush()
    job_id = job.job_id

    server = _StudioServer(model_id, alias)
    sessionmaker = await _session_bound_sessionmaker(session)
    load_jobs: dict[UUID, asyncio.Task[None]] = {}
    first = await _tick(
        session, sessionmaker=sessionmaker, load_jobs=load_jobs, transport=server
    )
    assert first.blocked_job_ids == [job_id]
    await load_jobs[endpoint.endpoint_id]
    session.expire_all()

    second = await _tick(
        session, sessionmaker=sessionmaker, load_jobs=load_jobs, transport=server
    )

    assert job_id not in second.reservations
    assert second.load_failures[job_id] == (
        f"self-hosted model {alias} sampling changed from temperature 0.6, "
        "top_p 0.95 to temperature 1; submit a new run",
        False,
    )


async def test_a_restarted_worker_still_refuses_a_route_whose_quantization_drifted(
    session, users
) -> None:
    """PR 479 (Codex P1): the check must not depend on this process having done
    the load; a fresh registry (restart, sibling replica, manual reload) refuses too."""
    alias = "sh-00000142-model"
    model_id = f"unsloth/{alias}"
    endpoint, model = await _endpoint(
        session,
        users,
        label="studio-load-s",
        alias=alias,
        parallel_slots=None,
        loaded=False,
    )
    model.quantization = "UD-IQ1_M"
    job = _job(status=RunStatus.PENDING, alias=alias)
    job.gateway_route.model_quantization = "UD-IQ1_M"
    session.add(job)
    await session.flush()
    job_id = job.job_id

    server = _StudioServer(model_id, alias)
    sessionmaker = await _session_bound_sessionmaker(session)
    load_jobs: dict[UUID, asyncio.Task[None]] = {}
    first = await _tick(
        session, sessionmaker=sessionmaker, load_jobs=load_jobs, transport=server
    )
    assert first.blocked_job_ids == [job_id]
    await load_jobs[endpoint.endpoint_id]
    assert (await _stored_load(session, endpoint.endpoint_id)).state == "loaded"
    # Studio changes the model after the successful load, before the worker restarts.
    server.quant = "UD-Q4_K_XL"
    # The restart comes after the refresh window the first tick's status check began.
    await session.execute(
        sa.update(ModelEndpoint)
        .where(ModelEndpoint.endpoint_id == endpoint.endpoint_id)
        .values(studio_lane_refreshed_at=datetime.now(UTC) - timedelta(minutes=1))
    )
    session.expire_all()

    # The next tick runs in a process that never saw the load.
    second = await _tick(
        session, sessionmaker=sessionmaker, load_jobs={}, transport=server
    )

    assert job_id not in second.reservations
    assert second.load_failures[job_id] == (
        f"self-hosted model {alias} quantization changed from UD-IQ1_M to "
        "UD-Q4_K_XL; submit a new run",
        False,
    )


async def test_a_restart_inside_the_refresh_window_never_admits_a_drifted_route(
    session, users
) -> None:
    """Inside the window a restarted worker reads the stored load failure, refuses
    the run and starts no second load."""
    alias = "sh-00000148-model"
    model_id = f"unsloth/{alias}"
    endpoint, model = await _endpoint(
        session,
        users,
        label="studio-load-w",
        alias=alias,
        parallel_slots=None,
        loaded=False,
    )
    endpoint_id = endpoint.endpoint_id
    # A worker checked this endpoint's status just before the run arrived.
    checked_at = datetime.now(UTC)
    endpoint.studio_lane_refreshed_at = checked_at
    model.quantization = "UD-IQ1_M"
    job = _job(status=RunStatus.PENDING, alias=alias)
    job.gateway_route.model_quantization = "UD-IQ1_M"
    session.add(job)
    await session.flush()
    job_id = job.job_id

    server = _StudioServer(model_id, alias)
    server.quant = "UD-Q4_K_XL"
    sessionmaker = await _session_bound_sessionmaker(session)
    first_jobs: dict[UUID, asyncio.Task[None]] = {}
    await _tick(
        session, sessionmaker=sessionmaker, load_jobs=first_jobs, transport=server
    )
    await first_jobs[endpoint_id]
    assert (await _stored_load(session, endpoint_id)).state == "failed"
    session.expire_all()
    # The failed load keeps that check's cooldown, so no restarted worker probes.
    assert (
        await session.scalar(
            sa.select(ModelEndpoint.studio_lane_refreshed_at).where(
                ModelEndpoint.endpoint_id == endpoint_id
            )
        )
        == checked_at
    )
    # Restamp so the restart lands inside a window however long the first load took.
    await session.execute(
        sa.update(ModelEndpoint)
        .where(ModelEndpoint.endpoint_id == endpoint_id)
        .values(studio_lane_refreshed_at=datetime.now(UTC))
    )
    session.expire_all()

    restarted: dict[UUID, asyncio.Task[None]] = {}
    waiting = await _tick(
        session, sessionmaker=sessionmaker, load_jobs=restarted, transport=server
    )
    assert job_id not in waiting.reservations
    assert restarted == {}
    assert sum(call == ("POST", "/v1/load") for call in server.calls) == 1
    assert waiting.load_failures[job_id] == (
        f"loading {alias} on studio-load-w failed: Studio GGUF variant: requested "
        "UD-IQ1_M, actual UD-Q4_K_XL. Settings were not applied.",
        True,
    )
    assert (await _stored_load(session, endpoint_id)).state == "failed"


_SECRET_ARGUMENTS = ("--api-key", "sk-SECRET-VALUE")
_SECRET_FINGERPRINT = published_load_settings({"llama_extra_args": _SECRET_ARGUMENTS})[
    "llama_extra_args"
]


@pytest.mark.parametrize(
    ("frozen", "refusal"),
    [
        (
            {"cache_type_kv": "q8_0"},
            "KV cache type changed from q8_0 to q4_0; submit a new run",
        ),
        # The refusal is stored on the run, which anyone who sees the run reads.
        (
            {"cache_type_kv": "q4_0", "llama_extra_args": _SECRET_ARGUMENTS},
            f"Extra arguments changed from {_SECRET_FINGERPRINT} to none; "
            "submit a new run",
        ),
        # Speculative decoding changes speed only, so the run is admitted.
        ({"cache_type_kv": "q4_0", "speculative_type": "off"}, None),
    ],
)
async def test_admission_refuses_a_route_whose_round_defining_load_setting_changed(
    session, users, frozen: dict[str, Any], refusal: str | None
) -> None:
    """The worker reads the route's load settings itself, apart from the API's retry
    path: a changed KV cache type fails the job and a changed speed mode does not."""
    alias = "sh-00000144-model"
    endpoint, model = await _endpoint(
        session,
        users,
        label="studio-load-settings",
        alias=alias,
        parallel_slots=None,
        loaded=False,
    )
    # The model was reloaded with another KV cache type after the run was queued.
    model.load_settings = {"cache_type_kv": "q4_0"}
    job = _job(status=RunStatus.PENDING, alias=alias)
    job.gateway_route.model_load_settings = frozen
    session.add(job)
    await session.flush()
    job_id = job.job_id

    server = _StudioServer(f"unsloth/{alias}", alias)
    sessionmaker = await _session_bound_sessionmaker(session)
    load_jobs: dict[UUID, asyncio.Task[None]] = {}
    await _tick(
        session, sessionmaker=sessionmaker, load_jobs=load_jobs, transport=server
    )
    await load_jobs[endpoint.endpoint_id]
    session.expire_all()
    second = await _tick(
        session, sessionmaker=sessionmaker, load_jobs={}, transport=server
    )

    if refusal is None:
        assert job_id in second.reservations
        # The run starts on what the model holds now, so the route records that for
        # the speed-only settings and lanes, and keeps its round-defining ones.
        route = await session.get(JobGatewayRoute, job_id)
        await session.refresh(route)
        await session.refresh(model)
        assert route.model_load_settings == {
            "cache_type_kv": "q4_0",
            "speculative_type": "auto",
            "gpu_memory_mode": "auto",
        }
        assert route.model_parallel_slots == model.parallel_slots
    else:
        assert job_id not in second.reservations
        assert second.load_failures[job_id] == (
            f"self-hosted model {alias}: {refusal}",
            False,
        )
        assert "sk-SECRET-VALUE" not in second.load_failures[job_id][0]


async def test_an_unusable_live_report_keeps_the_models_stored_settings(
    session, users
) -> None:
    """A control character in a reported argument must not reach the row, which the
    worker writes inside a tick every user's jobs share."""
    alias = "sh-00000145-model"
    endpoint, model = await _endpoint(
        session,
        users,
        label="studio-load-unusable",
        alias=alias,
        parallel_slots=None,
        loaded=False,
    )
    model.load_settings = {
        "cache_type_kv": "q8_0",
        "llama_extra_args": ("--top-k", "1"),
    }
    session.add(_job(status=RunStatus.PENDING, alias=alias))
    await session.flush()

    server = _StudioServer(f"unsloth/{alias}", alias)
    sessionmaker = await _session_bound_sessionmaker(session)
    load_jobs: dict[UUID, asyncio.Task[None]] = {}
    await _tick(
        session, sessionmaker=sessionmaker, load_jobs=load_jobs, transport=server
    )
    await load_jobs[endpoint.endpoint_id]
    # The server now reports an argument Postgres cannot store.
    server.loaded_with = {
        **server.loaded_with,
        "llama_extra_args": ["--top-k", "1\x00"],
    }
    session.expire_all()
    await _tick(session, sessionmaker=sessionmaker, load_jobs={}, transport=server)

    await session.refresh(model)
    assert model.load_settings == {
        "cache_type_kv": "q8_0",
        "speculative_type": "auto",
        "gpu_memory_mode": "auto",
        "llama_extra_args": ("--top-k", "1"),
    }


async def test_a_recovered_studio_endpoint_still_marked_disconnected_admits(
    session, users
) -> None:
    """PR 479 round 2 (Codex P2): a prior full probe marked the endpoint
    DISCONNECTED, the server is back, and this tick's live refresh proved the
    model; the frozen-route check must not fail the job on the stale status."""
    alias = "sh-00000143-model"
    model_id = f"unsloth/{alias}"
    endpoint, model = await _endpoint(
        session,
        users,
        label="studio-load-t",
        alias=alias,
        parallel_slots=None,
        loaded=False,
    )
    model.quantization = "UD-IQ1_M"
    job = _job(status=RunStatus.PENDING, alias=alias)
    job.gateway_route.model_quantization = "UD-IQ1_M"
    session.add(job)
    await session.flush()
    job_id = job.job_id

    server = _StudioServer(model_id, alias)
    sessionmaker = await _session_bound_sessionmaker(session)
    load_jobs: dict[UUID, asyncio.Task[None]] = {}
    first = await _tick(
        session, sessionmaker=sessionmaker, load_jobs=load_jobs, transport=server
    )
    assert first.blocked_job_ids == [job_id]
    await load_jobs[endpoint.endpoint_id]
    await session.execute(
        sa.update(ModelEndpoint)
        .where(ModelEndpoint.endpoint_id == endpoint.endpoint_id)
        .values(status=EndpointStatus.DISCONNECTED)
    )
    session.expire_all()

    second = await _tick(
        session, sessionmaker=sessionmaker, load_jobs=load_jobs, transport=server
    )

    assert second.load_failures == {}
    assert job_id in second.reservations


async def test_a_studio_side_reload_to_another_variant_is_refused_without_a_worker_load(
    session, users
) -> None:
    """PR 479 round 3 (Codex P1): the operator reloaded the same model with
    another GGUF build in Studio itself; the live status refresh must carry the
    active variant into the row so the frozen-route check sees the drift."""
    alias = "sh-00000144-model"
    model_id = f"unsloth/{alias}"
    endpoint, model = await _endpoint(
        session,
        users,
        label="studio-load-u",
        alias=alias,
        parallel_slots=4,
        loaded=True,
    )
    model.quantization = "UD-IQ1_M"
    job = _job(status=RunStatus.PENDING, alias=alias)
    job.gateway_route.model_quantization = "UD-IQ1_M"
    session.add(job)
    await session.flush()
    job_id = job.job_id

    server = _StudioServer(model_id, alias)
    server.active_model = model_id
    server.quant = "UD-Q4_K_XL"
    sessionmaker = await _session_bound_sessionmaker(session)

    tick = await _tick(
        session, sessionmaker=sessionmaker, load_jobs={}, transport=server
    )

    assert job_id not in tick.reservations
    assert tick.load_failures[job_id] == (
        f"self-hosted model {alias} quantization changed from UD-IQ1_M to "
        "UD-Q4_K_XL; submit a new run",
        False,
    )


async def test_a_studio_side_reload_to_another_variant_voids_the_judge_certification(
    session, users
) -> None:
    """PR 479 round 4 (Codex P1): the live refresh that records a new build must
    clear the judge certification the way the full refresh does."""
    alias = "sh-00000145-model"
    model_id = f"unsloth/{alias}"
    endpoint, model = await _endpoint(
        session,
        users,
        label="studio-load-v",
        alias=alias,
        parallel_slots=4,
        loaded=True,
    )
    model.quantization = "UD-IQ1_M"
    model.judge_certified_at = datetime.now(UTC)
    job = _job(status=RunStatus.PENDING, alias=alias)
    job.gateway_route.model_quantization = "UD-IQ1_M"
    session.add(job)
    await session.flush()
    model_pk = (model.endpoint_id, model.gateway_alias)

    server = _StudioServer(model_id, alias)
    server.active_model = model_id
    server.quant = "UD-Q4_K_XL"
    sessionmaker = await _session_bound_sessionmaker(session)
    await _tick(session, sessionmaker=sessionmaker, load_jobs={}, transport=server)
    session.expire_all()

    row = await session.scalar(
        sa.select(type(model)).where(
            type(model).endpoint_id == model_pk[0],
            type(model).gateway_alias == model_pk[1],
        )
    )
    assert row is not None
    assert row.quantization == "UD-Q4_K_XL"
    assert row.judge_certified_at is None
    assert row.judge_certification_reason == "the served model changed; certify again"


async def test_a_studio_side_reload_to_another_context_voids_the_judge_certification(
    session, users
) -> None:
    """PR 766 (Codex P1): a live refresh that records a new context clears the judge
    certification, as the full refresh does for any changed served fact."""
    alias = "sh-00000146-model"
    model_id = f"unsloth/{alias}"
    endpoint, model = await _endpoint(
        session,
        users,
        label="studio-load-ctx",
        alias=alias,
        parallel_slots=4,
        loaded=True,
    )
    model.quantization = "UD-IQ1_M"
    model.context_length = 65536
    model.judge_certified_at = datetime.now(UTC)
    job = _job(status=RunStatus.PENDING, alias=alias)
    session.add(job)
    await session.flush()
    model_pk = (model.endpoint_id, model.gateway_alias)

    server = _StudioServer(model_id, alias)
    server.active_model = model_id
    server.context_length = 131072
    sessionmaker = await _session_bound_sessionmaker(session)
    await _tick(session, sessionmaker=sessionmaker, load_jobs={}, transport=server)
    session.expire_all()

    row = await session.scalar(
        sa.select(type(model)).where(
            type(model).endpoint_id == model_pk[0],
            type(model).gateway_alias == model_pk[1],
        )
    )
    assert row is not None
    assert row.context_length == 131072
    assert row.judge_certified_at is None
    assert row.judge_certification_reason == "the served model changed; certify again"


async def test_a_matching_route_on_an_auto_loaded_alias_admits_past_probe_freshness(
    session, users
) -> None:
    """440: the frozen-route check must not add a probe-age refusal; a job that
    waited behind a long run still admits on the worker's own live status."""
    alias = "sh-00000141-model"
    model_id = f"unsloth/{alias}"
    endpoint, model = await _endpoint(
        session,
        users,
        label="studio-load-r",
        alias=alias,
        parallel_slots=None,
        loaded=False,
    )
    model.quantization = "UD-IQ1_M"
    job = _job(status=RunStatus.PENDING, alias=alias)
    job.gateway_route.model_quantization = "UD-IQ1_M"
    session.add(job)
    await session.flush()
    job_id = job.job_id
    endpoint_id = endpoint.endpoint_id

    server = _StudioServer(model_id, alias)
    sessionmaker = await _session_bound_sessionmaker(session)
    load_jobs: dict[UUID, asyncio.Task[None]] = {}

    await _tick(
        session, sessionmaker=sessionmaker, load_jobs=load_jobs, transport=server
    )
    await load_jobs[endpoint_id]
    assert (await _stored_load(session, endpoint_id)).state == "loaded"
    session.expire_all()
    stale = await session.get(type(endpoint), endpoint_id)
    assert stale is not None
    stale.last_probe_at = datetime.now(UTC) - timedelta(minutes=31)
    await session.flush()

    second = await _tick(
        session, sessionmaker=sessionmaker, load_jobs=load_jobs, transport=server
    )

    assert second.load_failures == {}
    assert second.reservations.get(job_id) == 1


def test_automatic_reload_uses_saved_settings_instead_of_observed_fallback() -> None:
    """A failed first load must not replace the user's explicit 128k request."""
    from ge_api.db.tables import EndpointModel
    from ge_worker.studio_admission import _auto_load_options

    model = EndpointModel(
        context_length=4096,
        parallel_slots=1,
        requested_load_options={
            "context_length": 128000,
            "lanes": 2,
            "gguf_variant": "Q4_K_M",
            "cache_type_kv": "q8_0",
            "llama_extra_args": ["--flash-attn", "on"],
        },
    )
    options = _auto_load_options(model)
    assert options.context_length == 128000
    assert options.lanes == 2
    assert options.settings["cache_type_kv"] == "q8_0"
    assert options.settings["llama_extra_args"] == ("--flash-attn", "on")
    assert options.to_request("muse", "request")["llama_extra_args"] == [
        "--flash-attn",
        "on",
    ]


@pytest.mark.parametrize("same_alias", [False, True])
async def test_loaded_alias_does_not_hide_expired_load(
    session, users, same_alias
) -> None:
    """Expired loads on either alias cannot block admission of an observed model."""
    alias = "sh-00000230-loaded"
    endpoint, _ = await _endpoint(
        session, users, label="studio-expired", alias=alias, parallel_slots=2
    )
    job = _job(status=RunStatus.PENDING, alias=alias)
    session.add(job)
    await session.flush()
    row = await _seed_load(
        session, endpoint, alias if same_alias else "sh-00000230-other", minutes=16
    )
    original_request_id = row.load_request_id
    hung = _hung()
    load_jobs = {endpoint.endpoint_id: hung}
    server = _StudioServer(f"unsloth/{alias}", alias)
    server.active_model = f"unsloth/{alias}"

    admission = await _tick(
        session,
        sessionmaker=await _session_bound_sessionmaker(session),
        load_jobs=load_jobs,
        transport=server,
    )

    try:
        assert load_jobs[endpoint.endpoint_id] is hung
        assert not hung.done()
        assert (await _stored_load(session, endpoint.endpoint_id)).state == "loading"
        assert (
            await _stored_load(session, endpoint.endpoint_id)
        ).load_request_id == original_request_id
        assert all(call != ("POST", "/v1/load") for call in server.calls)
        assert admission.reservations == {job.job_id: 1}
        assert admission.blocked_job_ids == []
        assert admission.load_failures == {}
    finally:
        await _settle(hung)
    assert hung.cancelled()


@pytest.mark.parametrize("frozen_context", [None, 4096, 128000])
async def test_worker_refuses_judge_context_drift(
    session, users, frozen_context
) -> None:
    """A hosted agent still freezes the window of its self-hosted judge."""
    alias = "sh-00000231-judge"
    _, model = await _endpoint(
        session, users, label="studio-judge", alias=alias, parallel_slots=2
    )
    model.context_length = 4096
    model.quantization = "UD-IQ1_M"
    model.judge_certified_at = datetime.now(UTC)
    job = _job(
        status=RunStatus.PENDING, alias="openrouter/openai/gpt-5.5", judge_alias=alias
    )
    job.gateway_route.judge_model_context_length = frozen_context
    session.add(job)
    await session.flush()
    server = _StudioServer(f"unsloth/{alias}", alias)
    server.active_model = f"unsloth/{alias}"
    server.context_length = 4096
    admission = await _tick(
        session,
        sessionmaker=await _session_bound_sessionmaker(session),
        load_jobs={},
        transport=server,
    )
    if frozen_context == 128000:
        assert job.job_id not in admission.reservations
        assert "judge" in admission.load_failures[job.job_id][0]
        assert "128000 to 4096" in admission.load_failures[job.job_id][0]
    else:
        assert job.job_id in admission.reservations
        assert admission.load_failures == {}


async def test_failed_settings_load_cannot_admit_resident_model_or_next_job(
    session, users
) -> None:
    """A resident model is not verified merely because a failed load left lanes."""
    alias = "sh-00000240-failed"
    endpoint, model = await _endpoint(
        session, users, label="studio-failed", alias=alias, parallel_slots=1
    )
    model.context_length = 128000
    model.requested_load_options = {"context_length": 128000, "lanes": 4}
    first = _job(status=RunStatus.PENDING, alias=alias)
    second = _job(status=RunStatus.PENDING, alias=alias)
    first.submitted_at = datetime.now(UTC)
    second.submitted_at = first.submitted_at + timedelta(seconds=1)
    session.add_all([first, second])
    await session.flush()
    page_error = "the page row kept this unrelated first-attempt error"
    refusal = "Studio lanes: requested 4, actual 1. Settings were not applied."
    await _seed_load(
        session,
        endpoint,
        alias,
        state="failed",
        request_id="failed-verification",
        error=page_error,
    )
    load_jobs: dict[UUID, asyncio.Task[None]] = {}
    server = _StudioServer(model.model_id, alias, parallel_slots=1)
    server.active_model = model.model_id
    server.context_length = 128000
    admission = await _tick(
        session,
        sessionmaker=await _session_bound_sessionmaker(session),
        load_jobs=load_jobs,
        transport=server,
    )
    assert admission.reservations == {}
    for queued in (first, second):
        # The wording is the live saved-settings refusal, not the page row's own error.
        assert refusal in admission.load_failures[queued.job_id][0]
        assert page_error not in admission.load_failures[queued.job_id][0]
    assert all(call != ("POST", "/v1/load") for call in server.calls)


@pytest.mark.parametrize("judge", [False, True])
@pytest.mark.parametrize("drift", ["context", "lanes", "variant", "matching", "legacy"])
async def test_saved_settings_are_verified_without_a_local_load_job(
    session, users, judge, drift
) -> None:
    """Restarted workers verify explicit intent for entry and judge Studio routes."""
    alias = "sh-00000241-requested"
    _, model = await _endpoint(
        session, users, label="studio-requested", alias=alias, parallel_slots=1
    )
    model.context_length = 128000
    model.quantization = "UD-IQ1_M"
    model.judge_certified_at = datetime.now(UTC)
    if drift != "legacy":
        model.requested_load_options = {
            "context_length": 256000 if drift == "context" else 128000,
            "lanes": 4 if drift == "lanes" else 1,
            "gguf_variant": "Q4_K_M" if drift == "variant" else "UD-IQ1_M",
        }
    job = _job(
        status=RunStatus.PENDING,
        alias="openrouter/openai/gpt-5.5" if judge else alias,
        judge_alias=alias if judge else None,
    )
    # A launch can freeze today's observed window despite older unapplied intent.
    if judge:
        job.gateway_route.judge_model_context_length = 128000
    else:
        job.gateway_route.model_context_length = 128000
    session.add(job)
    await session.flush()
    server = _StudioServer(model.model_id, alias, parallel_slots=1)
    server.active_model = model.model_id
    server.context_length = 128000
    admission = await _tick(
        session,
        sessionmaker=await _session_bound_sessionmaker(session),
        load_jobs={},
        transport=server,
    )
    if drift in {"matching", "legacy"}:
        assert admission.reservations == {job.job_id: 1}
        assert admission.load_failures == {}
    else:
        assert admission.reservations == {}
        label = {
            "context": "context length",
            "lanes": "lanes",
            "variant": "GGUF variant",
        }[drift]
        assert f"Studio {label}: requested" in admission.load_failures[job.job_id][0]
        assert "Settings were not applied." in admission.load_failures[job.job_id][0]
    assert all(call != ("POST", "/v1/load") for call in server.calls)


def test_saved_clear_overrides_observed_optional_settings() -> None:
    """A saved empty request clears optional values instead of reviving observations."""
    from ge_api.db.tables import EndpointModel
    from ge_worker.studio_admission import _auto_load_options

    model = EndpointModel(
        context_length=4096,
        parallel_slots=1,
        requested_load_options={"context_length": 128000, "lanes": 2},
    )
    model.load_settings = {"cache_type_kv": "q8_0", "llama_extra_args": ("--mlock",)}
    options = _auto_load_options(model)
    assert options.context_length == 128000
    assert options.settings == {}
    assert options.to_request("muse", "request")["llama_extra_args"] == []


def test_auto_load_preserves_observed_settings_without_saved_request() -> None:
    """Legacy models reload the observed settings until an owner saves a request."""
    from ge_api.db.tables import EndpointModel
    from ge_worker.studio_admission import _auto_load_options

    model = EndpointModel(context_length=8192, parallel_slots=2)
    model.load_settings = {"cache_type_kv": "q8_0", "llama_extra_args": ("--mlock",)}
    options = _auto_load_options(model)
    assert options.context_length == 8192
    assert options.lanes == 2
    assert options.settings == model.load_settings


@pytest.mark.parametrize("terminal_state", ["loaded", "failed"])
async def test_admission_refreshes_a_cached_load_after_an_independent_terminal_commit(
    session, users, terminal_state
) -> None:
    """A cached loading row cannot hide another session's terminal outcome."""
    alias = "sh-00000250-cached"
    endpoint, model = await _endpoint(
        session, users, label="studio-cached", alias=alias, parallel_slots=2
    )
    pending = _job(status=RunStatus.PENDING, alias=alias)
    session.add(pending)
    cached = await _seed_load(session, endpoint, alias)
    cached.started_by_worker = True
    await session.commit()
    assert await session.get(StudioLoadJobRow, endpoint.endpoint_id) is cached
    assert cached.state == "loading"
    failure = "GPU memory exhausted"
    factory = await _session_bound_sessionmaker(session)
    async with factory() as writer:
        await writer.execute(
            sa.update(StudioLoadJobRow)
            .where(StudioLoadJobRow.endpoint_id == endpoint.endpoint_id)
            .values(
                state=terminal_state,
                error=failure if terminal_state == "failed" else None,
            )
        )
        await writer.execute(
            sa.update(ModelEndpoint)
            .where(ModelEndpoint.endpoint_id == endpoint.endpoint_id)
            .values(studio_load_expires_at=None)
        )
        await writer.commit()
    assert cached.state == "loading"
    server = _StudioServer(model.model_id, alias)
    server.active_model = model.model_id

    admission = await _tick(
        session, sessionmaker=factory, load_jobs={}, transport=server
    )

    assert cached.state == terminal_state
    assert admission.blocked_job_ids == []
    if terminal_state == "loaded":
        assert admission.reservations == {pending.job_id: 1}
        assert admission.load_failures == {}
    else:
        assert admission.reservations == {}
        assert admission.load_failures == {
            pending.job_id: (
                f"loading {alias} on studio-cached failed: {failure}",
                True,
            )
        }
    assert all(call != ("POST", "/v1/load") for call in server.calls)


async def _failed_worker_load(session, users):
    """Create a real worker-origin failure before its admission consumer runs."""
    alias = "sh-00000260-consume"
    endpoint, _ = await _endpoint(
        session,
        users,
        label="studio-consume",
        alias=alias,
        parallel_slots=None,
        loaded=False,
    )
    pending = _job(status=RunStatus.PENDING, alias=alias)
    session.add(pending)
    await session.flush()
    factory = await _session_bound_sessionmaker(session)
    server = _StudioServer(f"unsloth/{alias}", alias)
    server.fail_load = True
    jobs: dict[UUID, asyncio.Task[None]] = {}
    first = await _tick(session, sessionmaker=factory, load_jobs=jobs, transport=server)
    assert first.blocked_job_ids == [pending.job_id]
    await jobs[endpoint.endpoint_id]
    row = await _stored_load(session, endpoint.endpoint_id)
    assert row.state == "failed"
    request_id = row.load_request_id
    await session.commit()
    return endpoint, alias, pending, factory, server, jobs, request_id


async def _consume_worker_failure(
    session, factory, server, jobs, *, candidate_ids=None
):
    """Use the worker's shared lock and fail decisions before the caller commits."""
    from types import SimpleNamespace

    from ge_worker.service import JobService

    session.info.setdefault("studio_load_task_maps", []).append(jobs)
    await session.execute(
        sa.text(
            "SELECT pg_advisory_xact_lock(hashtext(current_database()), :lock_key)"
        ),
        {"lock_key": 0x474521},
    )
    admission = await studio_admission_for_tick(
        session,
        store=_UnusedStore(),
        settings=Settings(),
        resolver=_FakeResolver(),
        transport=server,
        sessionmaker=factory,
        load_jobs=jobs,
        candidate_job_ids=candidate_ids,
    )
    await JobService._fail_studio_load_losses(
        SimpleNamespace(_studio_wait_logged={}),
        session,
        admission.load_failures,
        failure_claims=admission.failure_claims,
    )
    return admission


async def _assert_page_retains_failure(factory, endpoint_id, alias, request_id):
    """Read page progress independently and verify consumption preserves its outcome."""
    from ge_api.services.studio_control import progress
    from ge_worker.studio_admission import _load_endpoint_for_load

    async with factory() as reader:
        endpoint = await _load_endpoint_for_load(reader, endpoint_id)
        assert endpoint is not None
        view = await progress(
            reader,
            _UnusedStore(),
            Settings(),
            _FakeResolver(),
            _StudioServer(f"unsloth/{alias}", alias),
            endpoint,
            alias,
        )
        assert view.state == "failed"
        assert view.job is not None
        assert view.job.load_request_id == request_id
        assert "out of memory" in (view.job.error or "")


async def test_a_failed_worker_load_dooms_one_job_and_allows_its_retry(
    session, users
) -> None:
    """Consuming a worker failure leaves page evidence and lets a new run load again."""
    (
        endpoint,
        alias,
        failed,
        factory,
        server,
        jobs,
        request_id,
    ) = await _failed_worker_load(session, users)
    admission = await _consume_worker_failure(session, factory, server, jobs)
    assert set(admission.load_failures) == {failed.job_id}
    await session.commit()
    assert failed.status is RunStatus.FAILED
    assert failed.failure_retryable is True
    async with factory() as reader:
        consumed = await _stored_load(reader, endpoint.endpoint_id)
        assert consumed.failure_consumed_by_job_id == failed.job_id
    await _assert_page_retains_failure(factory, endpoint.endpoint_id, alias, request_id)
    retry = _job(status=RunStatus.PENDING, alias=alias)
    retry.retry_of_job_id = failed.job_id
    session.add(retry)
    await session.flush()
    server.fail_load = False

    next_pass = await _consume_worker_failure(session, factory, server, jobs)

    assert next_pass.load_failures == {}
    assert next_pass.blocked_job_ids == [retry.job_id]
    assert next_pass.wait_reasons[retry.job_id] == f"loading {alias} on studio-consume"
    await session.commit()
    replacement = jobs[endpoint.endpoint_id]
    await replacement
    row = await _stored_load(session, endpoint.endpoint_id)
    assert row.load_request_id != request_id
    assert row.state == "loaded"
    assert row.failure_consumed_by_job_id is None
    assert len(server.load_bodies) == 2
    final = await _tick(session, sessionmaker=factory, load_jobs=jobs, transport=server)
    assert final.reservations == {retry.job_id: 1}
    assert final.load_failures == {}


async def test_a_worker_failure_consumer_rolls_back_with_its_job_failure(
    session, users
) -> None:
    """A rolled-back consumer leaves both the queued job and failure available."""
    from ge_api.db.tables import JobSubmission

    (
        endpoint,
        alias,
        pending,
        factory,
        server,
        jobs,
        request_id,
    ) = await _failed_worker_load(session, users)
    endpoint_id, pending_id = endpoint.endpoint_id, pending.job_id
    admission = await _consume_worker_failure(session, factory, server, jobs)
    assert set(admission.load_failures) == {pending_id}
    assert (
        await _stored_load(session, endpoint_id)
    ).failure_consumed_by_job_id == pending_id
    await session.rollback()
    async with factory() as reader:
        original = await reader.get(JobSubmission, pending_id)
        assert original is not None and original.status is RunStatus.PENDING
        row = await _stored_load(reader, endpoint_id)
        assert row.load_request_id == request_id
        assert row.state == "failed"
        assert row.failure_consumed_by_job_id is None
    retried = await _consume_worker_failure(session, factory, server, jobs)
    assert set(retried.load_failures) == {pending_id}
    await session.commit()
    await _assert_page_retains_failure(factory, endpoint_id, alias, request_id)
    next_job = _job(status=RunStatus.PENDING, alias=alias)
    session.add(next_job)
    await session.flush()
    server.fail_load = False

    after_commit = await _consume_worker_failure(session, factory, server, jobs)

    assert after_commit.load_failures == {}
    assert after_commit.blocked_job_ids == [next_job.job_id]
    await session.commit()
    await jobs[endpoint_id]
    async with factory() as reader:
        original = await reader.get(JobSubmission, pending_id)
        assert original is not None and original.status is RunStatus.FAILED
        row = await _stored_load(reader, endpoint_id)
        assert row.load_request_id != request_id
        assert row.state == "loaded"


async def test_concurrent_workers_consume_a_failed_load_only_once(
    session, users
) -> None:
    """The production admission lock serializes one failure consumer and a new load."""
    from ge_api.db.tables import JobSubmission

    (
        endpoint,
        alias,
        first,
        factory,
        server,
        jobs,
        request_id,
    ) = await _failed_worker_load(session, users)
    endpoint_id, first_id = endpoint.endpoint_id, first.job_id
    second = _job(status=RunStatus.PENDING, alias=alias)
    session.add(second)
    await session.commit()
    second_id = second.job_id
    first_pass = await _consume_worker_failure(
        session, factory, server, jobs, candidate_ids={first_id}
    )
    assert set(first_pass.load_failures) == {first_id}
    assert (
        await _stored_load(session, endpoint_id)
    ).failure_consumed_by_job_id == first_id
    requested = asyncio.Event()
    other_jobs: dict[UUID, asyncio.Task[None]] = {}
    server.fail_load = False

    async def other_worker():
        """Wait on the same transaction lock before reading the stored failure."""
        async with factory() as worker:
            requested.set()
            result = await _consume_worker_failure(
                worker, factory, server, other_jobs, candidate_ids={second_id}
            )
            await worker.commit()
            return result

    competing = asyncio.create_task(other_worker())
    try:
        await asyncio.wait_for(requested.wait(), timeout=5)
        assert not competing.done()
        async with factory() as observer:
            original = await observer.get(JobSubmission, first_id)
            assert original is not None and original.status is RunStatus.PENDING
            row = await _stored_load(observer, endpoint_id)
            assert row.load_request_id == request_id
            assert row.state == "failed"
            assert row.failure_consumed_by_job_id is None
        await session.commit()
        second_pass = await asyncio.wait_for(competing, timeout=10)
        assert second_pass.load_failures == {}
        assert second_pass.blocked_job_ids == [second_id]
        await other_jobs[endpoint_id]
        async with factory() as observer:
            original = await observer.get(JobSubmission, first_id)
            waiting = await observer.get(JobSubmission, second_id)
            assert original is not None and original.status is RunStatus.FAILED
            assert waiting is not None and waiting.status is RunStatus.PENDING
            row = await _stored_load(observer, endpoint_id)
            assert row.load_request_id != request_id and row.state == "loaded"
        assert len(server.load_bodies) == 2
    finally:
        competing.cancel()
        await asyncio.gather(competing, *other_jobs.values(), return_exceptions=True)


async def test_a_failed_page_load_dooms_no_queued_worker_job(session, users) -> None:
    """A Servers-page failure remains visible while a queued job starts its own load."""
    from ge_api.services.studio_control import begin_load
    from ge_core.adapters.studio_control import StudioLoadOptions
    from ge_worker.studio_admission import _load_endpoint_for_load

    alias = "sh-00000261-page"
    endpoint, _ = await _endpoint(
        session,
        users,
        label="studio-page",
        alias=alias,
        parallel_slots=None,
        loaded=False,
    )
    factory = await _session_bound_sessionmaker(session)
    page_endpoint = await _load_endpoint_for_load(session, endpoint.endpoint_id)
    assert page_endpoint is not None
    page_jobs: dict[UUID, asyncio.Task[None]] = {}
    server = _StudioServer(f"unsloth/{alias}", alias)
    server.fail_load = True
    page_request = await begin_load(
        session,
        _UnusedStore(),
        Settings(),
        _FakeResolver(),
        server,
        None,
        page_endpoint,
        alias,
        StudioLoadOptions(context_length=8192, lanes=1),
        remember=False,
        jobs=page_jobs,
        sessionmaker=factory,
    )
    await session.commit()
    await page_jobs[endpoint.endpoint_id]
    await _assert_page_retains_failure(
        factory, endpoint.endpoint_id, alias, page_request.load_request_id
    )
    pending = _job(status=RunStatus.PENDING, alias=alias)
    session.add(pending)
    await session.flush()
    server.fail_load = False
    jobs: dict[UUID, asyncio.Task[None]] = {}

    admission = await _consume_worker_failure(session, factory, server, jobs)

    assert admission.load_failures == {}
    assert admission.blocked_job_ids == [pending.job_id]
    await session.commit()
    await jobs[endpoint.endpoint_id]
    row = await _stored_load(session, endpoint.endpoint_id)
    assert row.load_request_id != page_request.load_request_id
    assert row.state == "loaded" and row.started_by_worker is True
    assert row.failure_consumed_by_job_id is None
    assert len(server.load_bodies) == 2


async def test_deleting_a_failure_consumer_does_not_make_the_outcome_consumable_again(
    session, users
) -> None:
    """Consumer job deletion preserves its marker and the page's historical failure."""
    (
        endpoint,
        alias,
        failed,
        factory,
        server,
        jobs,
        request_id,
    ) = await _failed_worker_load(session, users)
    endpoint_id, failed_id = endpoint.endpoint_id, failed.job_id
    admission = await _consume_worker_failure(session, factory, server, jobs)
    assert set(admission.load_failures) == {failed_id}
    await session.commit()
    from ge_api.db.tables import JobSubmission

    await session.execute(
        sa.delete(JobGatewayRoute).where(JobGatewayRoute.job_id == failed_id)
    )
    await session.execute(
        sa.delete(JobSubmission).where(JobSubmission.job_id == failed_id)
    )
    await session.commit()
    await _assert_page_retains_failure(factory, endpoint_id, alias, request_id)
    async with factory() as reader:
        row = await _stored_load(reader, endpoint_id)
        assert row.failure_consumed_by_job_id == failed_id
    pending = _job(status=RunStatus.PENDING, alias=alias)
    session.add(pending)
    await session.flush()
    server.fail_load = False

    next_pass = await _consume_worker_failure(session, factory, server, jobs)

    assert next_pass.load_failures == {}
    assert next_pass.blocked_job_ids == [pending.job_id]
    await session.commit()
    await jobs[endpoint_id]
    row = await _stored_load(session, endpoint_id)
    assert row.load_request_id != request_id and row.state == "loaded"


async def test_one_admission_pass_assigns_a_failed_load_to_only_one_candidate(
    session, users
) -> None:
    """A sibling cannot replace the failed row before its sole consumer commits."""
    from ge_api.db.tables import JobSubmission

    (
        endpoint,
        alias,
        first,
        factory,
        server,
        jobs,
        request_id,
    ) = await _failed_worker_load(session, users)
    endpoint_id, first_id = endpoint.endpoint_id, first.job_id
    second = _job(status=RunStatus.PENDING, alias=alias)
    session.add(second)
    await session.flush()
    second_id = second.job_id
    server.fail_load = False

    admission = await _consume_worker_failure(session, factory, server, jobs)

    assert set(admission.load_failures) == {first_id}
    assert admission.blocked_job_ids == [second_id]
    assert admission.reservations == {}
    assert jobs == {}
    assert len(server.load_bodies) == 1
    await session.commit()
    async with factory() as reader:
        failed = await reader.get(JobSubmission, first_id)
        waiting = await reader.get(JobSubmission, second_id)
        assert failed is not None and failed.status is RunStatus.FAILED
        assert waiting is not None and waiting.status is RunStatus.PENDING
        row = await _stored_load(reader, endpoint_id)
        assert row.load_request_id == request_id
        assert row.failure_consumed_by_job_id == first_id
    await _assert_page_retains_failure(factory, endpoint_id, alias, request_id)

    next_pass = await _consume_worker_failure(session, factory, server, jobs)

    assert next_pass.load_failures == {}
    assert next_pass.blocked_job_ids == [second_id]
    await session.commit()
    await jobs[endpoint_id]
    row = await _stored_load(session, endpoint_id)
    assert row.load_request_id != request_id and row.state == "loaded"
    assert len(server.load_bodies) == 2


async def test_an_active_loading_row_with_no_local_task_joins_and_sends_no_second_load(
    session, users
) -> None:
    """Another process's committed load is joined, not started again."""
    alias = "sh-00000150-model"
    endpoint, _model = await _endpoint(
        session,
        users,
        label="studio-load-join",
        alias=alias,
        parallel_slots=None,
        loaded=False,
    )
    job = _job(status=RunStatus.PENDING, alias=alias)
    session.add(job)
    await session.flush()
    await _seed_load(session, endpoint, alias)
    server = _StudioServer(f"unsloth/{alias}", alias)
    load_jobs: dict[UUID, asyncio.Task[None]] = {}

    admission = await _tick(
        session,
        sessionmaker=await _session_bound_sessionmaker(session),
        load_jobs=load_jobs,
        transport=server,
    )

    assert load_jobs == {}
    assert server.load_bodies == []
    assert admission.blocked_job_ids == [job.job_id]
    assert admission.wait_reasons[job.job_id] == f"loading {alias} on studio-load-join"

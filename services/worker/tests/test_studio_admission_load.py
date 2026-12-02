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
from sqlalchemy.ext.asyncio import async_sessionmaker
from studio_lane_admission_support import _endpoint, _job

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




















_KEY = "hunter2-hunter2-xyz"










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






def test_a_studio_error_is_scrubbed_of_the_endpoint_key_it_was_sent() -> None:
    from ge_api.services.studio_control import _truncate_error

    key = "studio-endpoint-key-" + "a1B2c3D4" * 3
    assert key not in _truncate_error(f"401 for {key}", (key,))










_SECRET_ARGUMENTS = ("--api-key", "sk-SECRET-VALUE")
_SECRET_FINGERPRINT = published_load_settings({"llama_extra_args": _SECRET_ARGUMENTS})[
    "llama_extra_args"
]
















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















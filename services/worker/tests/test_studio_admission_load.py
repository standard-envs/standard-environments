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
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_studio_lane_admission import _endpoint, _job

from ge_api.db.tables.endpoints import ModelEndpoint
from ge_api.services.studio_control import StudioLoadJob
from ge_core.adapters.self_hosted_probe import HttpResponse
from ge_core.config import Settings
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
        #: returns -- the admission-level 15-minute backstop is what ends it,
        #: not the HTTP client's own timeout.
        self.hang_load: asyncio.Event | None = None
        self.calls: list[tuple[str, str]] = []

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
    load_jobs: dict[UUID, StudioLoadJob],
    transport: _StudioServer,
    settings: Settings | None = None,
    claim_kinds: list[str] | None = None,
    claim_environments: list[str] | None = None,
):
    return await studio_admission_for_tick(
        session,
        store=_UnusedStore(),
        settings=settings or Settings(),
        resolver=_FakeResolver(),
        transport=transport,
        refresh_cache={},
        proxy=None,
        sessionmaker=sessionmaker,
        load_jobs=load_jobs,
        claim_kinds=claim_kinds,
        claim_environments=claim_environments,
    )


async def _session_bound_sessionmaker(session) -> async_sessionmaker:
    """A load's background task opens its own "fresh" session; bind it to
    the same connection as the test transaction so its writes are visible
    here and roll back with everything else (mirrors
    test_studio_control_api.py's `relay_services` fixture)."""
    return async_sessionmaker(
        bind=await session.connection(),
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )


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
    load_jobs: dict[UUID, StudioLoadJob] = {}

    first = await _tick(
        session, sessionmaker=sessionmaker, load_jobs=load_jobs, transport=server
    )

    assert first.blocked_job_ids == [job.job_id]
    assert first.wait_reasons[job.job_id] == f"loading {alias} on studio-load-a"
    assert first.load_failures == {}
    tracked = load_jobs[endpoint.endpoint_id]
    assert tracked.task is not None
    await tracked.task
    assert tracked.state == "loaded"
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
    load_jobs: dict[UUID, StudioLoadJob] = {}

    first = await _tick(
        session, sessionmaker=sessionmaker, load_jobs=load_jobs, transport=server
    )
    assert first.blocked_job_ids == [first_job.job_id]
    await load_jobs[endpoint.endpoint_id].task
    assert load_jobs[endpoint.endpoint_id].state == "loaded"

    second = await _tick(
        session, sessionmaker=sessionmaker, load_jobs=load_jobs, transport=server
    )
    assert second.reservations.get(first_job.job_id) == 1

    # Studio unloads it on its own -- idle TTL, a restart, whatever the
    # cause; the worker never called `/v1/unload`.
    server.active_model = None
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
    assert tracked.task is not None
    await tracked.task
    assert tracked.state == "loaded"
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
    load_jobs: dict[UUID, StudioLoadJob] = {}

    admission = await _tick(
        session, sessionmaker=sessionmaker, load_jobs=load_jobs, transport=server
    )

    assert admission.blocked_job_ids == [job.job_id]
    assert admission.wait_reasons[job.job_id].startswith("loading")
    assert endpoint.endpoint_id in load_jobs
    # Awaited so the background task never outlives the test's own
    # connection-bound transaction (a dangling task racing teardown corrupts
    # the shared asyncpg connection).
    await load_jobs[endpoint.endpoint_id].task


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
    load_jobs: dict[UUID, StudioLoadJob] = {}

    admission = await _tick(
        session, sessionmaker=sessionmaker, load_jobs=load_jobs, transport=server
    )

    assert set(admission.blocked_job_ids) == {job_a.job_id, job_b.job_id}
    assert admission.wait_reasons[job_a.job_id] == f"loading {alias} on studio-load-b"
    assert admission.wait_reasons[job_b.job_id] == f"loading {alias} on studio-load-b"
    await load_jobs[endpoint.endpoint_id].task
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
    load_jobs: dict[UUID, StudioLoadJob] = {}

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
    load_jobs: dict[UUID, StudioLoadJob] = {}

    first = await _tick(
        session, sessionmaker=sessionmaker, load_jobs=load_jobs, transport=server
    )
    assert first.blocked_job_ids == [job.job_id]
    await load_jobs[endpoint.endpoint_id].task
    assert load_jobs[endpoint.endpoint_id].state == "failed"

    second = await _tick(
        session, sessionmaker=sessionmaker, load_jobs=load_jobs, transport=server
    )

    assert second.blocked_job_ids == []
    assert job.job_id in second.load_failures
    reason, retryable = second.load_failures[job.job_id]
    assert "out of memory" in reason
    assert retryable is True
    # The failed job entry is forgotten, so a retried submission can load again.
    assert endpoint.endpoint_id not in load_jobs


async def test_a_hung_load_times_out_and_fails_the_job(session, users) -> None:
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
    load_jobs: dict[UUID, StudioLoadJob] = {}

    first = await _tick(
        session, sessionmaker=sessionmaker, load_jobs=load_jobs, transport=server
    )
    assert first.blocked_job_ids == [job.job_id]
    tracked = load_jobs[endpoint.endpoint_id]
    # Let the (still-hanging) task actually start before backdating it, then
    # backdate the load past the 15-minute backstop without waiting on it.
    await asyncio.sleep(0)
    tracked.started_at = datetime.now(UTC) - timedelta(minutes=16)

    second = await _tick(
        session, sessionmaker=sessionmaker, load_jobs=load_jobs, transport=server
    )

    assert second.blocked_job_ids == []
    assert job.job_id in second.load_failures
    reason, retryable = second.load_failures[job.job_id]
    assert "15 minutes" in reason
    assert retryable is True
    assert endpoint.endpoint_id not in load_jobs
    # The timeout path cancels the hung task; let it finish unwinding
    # before the test's connection-bound transaction tears down.
    assert tracked.task is not None
    with contextlib.suppress(asyncio.CancelledError):
        await tracked.task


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
    load_jobs = {
        endpoint.endpoint_id: StudioLoadJob(
            load_request_id="req-committed",
            gateway_alias=alias,
            started_at=datetime.now(UTC),
            state="loaded",
        )
    }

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
    assert load_jobs[endpoint.endpoint_id].load_request_id == "req-committed"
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


def _hung(alias: str, *, minutes: int = 0) -> StudioLoadJob:
    job = StudioLoadJob(
        load_request_id=f"req-{alias}",
        gateway_alias=alias,
        started_at=datetime.now(UTC) - timedelta(minutes=minutes),
    )
    job.task = asyncio.ensure_future(asyncio.Event().wait())
    return job


async def _settle(job: StudioLoadJob) -> None:
    assert job.task is not None
    job.task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await job.task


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
    load_jobs = {endpoint.endpoint_id: _hung("sh-00000108-b")}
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
    load_jobs: dict[UUID, StudioLoadJob] = {}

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
    load_jobs: dict[UUID, StudioLoadJob] = {}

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
    load_jobs: dict[UUID, StudioLoadJob] = {}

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


async def test_a_hung_load_is_swept_though_an_unclaimable_job_names_it(
    session, users
) -> None:
    """Codex (PR 430): a job this worker never claims must not keep a
    cancelled load alive past the 15-minute bound."""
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
    hung = _hung(alias, minutes=16)
    load_jobs = {endpoint.endpoint_id: hung}

    await _tick(
        session,
        sessionmaker=await _session_bound_sessionmaker(session),
        load_jobs=load_jobs,
        transport=_StudioServer(f"unsloth/{alias}", alias),
        claim_kinds=["validity_gate"],
    )

    await asyncio.sleep(0)
    assert load_jobs == {}
    assert hung.task is not None and hung.task.cancelled()


async def test_a_hung_load_of_another_alias_is_evicted_for_the_waiting_job(
    session, users
) -> None:
    """Codex P2: red before -- the 15-minute backstop only ran for the same
    alias, so a job for another model waited on a hung load forever."""
    alias = "sh-00000111-wanted"
    endpoint, _model = await _endpoint(
        session,
        users,
        label="studio-load-k",
        alias=alias,
        parallel_slots=None,
        loaded=False,
    )
    job = _job(status=RunStatus.PENDING, alias=alias)
    session.add(job)
    await session.flush()
    hung = _hung("sh-00000111-abandoned", minutes=16)
    load_jobs = {endpoint.endpoint_id: hung}
    server = _StudioServer(f"unsloth/{alias}", alias)

    admission = await _tick(
        session,
        sessionmaker=await _session_bound_sessionmaker(session),
        load_jobs=load_jobs,
        transport=server,
    )

    await asyncio.sleep(0)
    assert hung.task is not None and hung.task.cancelled()
    assert admission.wait_reasons[job.job_id] == f"loading {alias} on studio-load-k"
    assert load_jobs[endpoint.endpoint_id].gateway_alias == alias
    await load_jobs[endpoint.endpoint_id].task


async def test_an_abandoned_hung_load_is_swept_without_any_candidate(
    session, users
) -> None:
    """Codex security: red before -- cancelling the owning job removed the only
    path to the backstop, so the load ran on unbounded."""
    endpoint, _model = await _endpoint(
        session,
        users,
        label="studio-load-l",
        alias="sh-00000112-model",
        parallel_slots=None,
        loaded=False,
    )
    hung = _hung("sh-00000112-model", minutes=16)
    load_jobs = {endpoint.endpoint_id: hung}

    await _tick(
        session,
        sessionmaker=await _session_bound_sessionmaker(session),
        load_jobs=load_jobs,
        transport=_StudioServer("unsloth/sh-00000112-model", "sh-00000112-model"),
    )

    await asyncio.sleep(0)
    assert load_jobs == {}
    assert hung.task is not None and hung.task.cancelled()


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
    load = _hung("sh-00000113-model")
    worker._studio_load_jobs[uuid4()] = load  # noqa: SLF001

    await worker.close()

    assert load.task is not None and load.task.cancelled()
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
    load_jobs: dict[UUID, StudioLoadJob] = {}

    await _tick(
        session, sessionmaker=sessionmaker, load_jobs=load_jobs, transport=server
    )
    await load_jobs[endpoint.endpoint_id].task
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
    load_jobs: dict[UUID, StudioLoadJob] = {}

    await _tick(
        session, sessionmaker=sessionmaker, load_jobs=load_jobs, transport=server
    )
    await load_jobs[endpoint.endpoint_id].task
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
    load_jobs: dict[UUID, StudioLoadJob] = {}

    first = await _tick(
        session, sessionmaker=sessionmaker, load_jobs=load_jobs, transport=server
    )
    assert first.blocked_job_ids == [job_id]
    await load_jobs[endpoint.endpoint_id].task
    assert load_jobs[endpoint.endpoint_id].state == "failed"
    assert (
        "requested UD-IQ1_M, actual UD-Q4_K_XL" in load_jobs[endpoint.endpoint_id].error
    )
    load_error = load_jobs[endpoint.endpoint_id].error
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
    load_jobs: dict[UUID, StudioLoadJob] = {}
    first = await _tick(
        session, sessionmaker=sessionmaker, load_jobs=load_jobs, transport=server
    )
    assert first.blocked_job_ids == [job_id]
    await load_jobs[endpoint.endpoint_id].task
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
    server.quant = "UD-Q4_K_XL"
    sessionmaker = await _session_bound_sessionmaker(session)
    load_jobs: dict[UUID, StudioLoadJob] = {}
    first = await _tick(
        session, sessionmaker=sessionmaker, load_jobs=load_jobs, transport=server
    )
    assert first.blocked_job_ids == [job_id]
    await load_jobs[endpoint.endpoint_id].task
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
    load_jobs: dict[UUID, StudioLoadJob] = {}
    first = await _tick(
        session, sessionmaker=sessionmaker, load_jobs=load_jobs, transport=server
    )
    assert first.blocked_job_ids == [job_id]
    await load_jobs[endpoint.endpoint_id].task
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
    load_jobs: dict[UUID, StudioLoadJob] = {}

    await _tick(
        session, sessionmaker=sessionmaker, load_jobs=load_jobs, transport=server
    )
    await load_jobs[endpoint_id].task
    assert load_jobs[endpoint_id].state == "loaded"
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
    assert options.cache_type_kv == "q8_0"
    assert options.llama_extra_args == ("--flash-attn", "on")
    assert options.to_request("muse", "request")["llama_extra_args"] == [
        "--flash-attn",
        "on",
    ]


@pytest.mark.parametrize("same_alias", [False, True])
async def test_loaded_alias_does_not_hide_expired_load(
    session, users, same_alias
) -> None:
    """The load backstop also applies while the probe still reports a loaded model."""
    alias = "sh-00000230-loaded"
    endpoint, _ = await _endpoint(
        session, users, label="studio-expired", alias=alias, parallel_slots=2
    )
    endpoint.studio_load_expires_at = datetime.now(UTC) + timedelta(minutes=11)
    job = _job(status=RunStatus.PENDING, alias=alias)
    session.add(job)
    await session.flush()
    hung = _hung(alias if same_alias else "sh-00000230-other", minutes=16)
    load_jobs = {endpoint.endpoint_id: hung}
    server = _StudioServer(f"unsloth/{alias}", alias)
    server.active_model = f"unsloth/{alias}"

    admission = await _tick(
        session,
        sessionmaker=await _session_bound_sessionmaker(session),
        load_jobs=load_jobs,
        transport=server,
    )

    await asyncio.sleep(0)
    try:
        assert endpoint.endpoint_id not in load_jobs
        assert hung.task is not None and hung.task.cancelled()
        if same_alias:
            assert "15 minutes" in admission.load_failures[job.job_id][0]
            assert job.job_id not in admission.reservations
        else:
            # Cancellation cleanup still owns the lease until its final DB write.
            assert job.job_id in admission.blocked_job_ids
            assert job.job_id not in admission.reservations
            endpoint.studio_load_expires_at = None
            await session.flush()
            after_cleanup = await _tick(
                session,
                sessionmaker=await _session_bound_sessionmaker(session),
                load_jobs=load_jobs,
                transport=server,
            )
            assert job.job_id in after_cleanup.reservations
    finally:
        await _settle(hung)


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
    failure = "Studio lanes: requested 4, actual 1. Settings were not applied."
    load_jobs = {
        endpoint.endpoint_id: StudioLoadJob(
            load_request_id="failed-verification",
            gateway_alias=alias,
            started_at=datetime.now(UTC),
            state="failed",
            error=failure,
        )
    }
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
    assert failure in admission.load_failures[first.job_id][0]
    assert failure in admission.load_failures[second.job_id][0]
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

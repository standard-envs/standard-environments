"""Studio lane admission caps concurrent trials at a loaded endpoint's
probed `parallel_slots` and queues the rest (ticket 415 layer 3)."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker

from ge_api.db.tables import (
    EndpointModel,
    JobGatewayRoute,
    JobSubmission,
    ModelEndpoint,
    User,
)
from ge_api.db.tables import StudioLoadJob as StudioLoadJobRow
from ge_core.adapters.self_hosted_probe import HttpResponse
from ge_core.config import RunnerSettings, Settings
from ge_core.lanes import VM_LANES
from ge_core.models.self_hosted import EndpointAccess, EndpointStatus, ServerKind
from ge_core.ports.gateway_route import GatewayRoute, GatewayRuntime
from ge_core.ports.identity import Role
from ge_core.ports.runner import RunStatus
from ge_worker.studio_admission import studio_admission_for_tick
from ge_worker.testing import drive, synthetic_preparation_identity

_GATEWAY_ID = "https://gateway.example"


class _Lifecycle:
    """A platform gateway route that always activates (worker integration
    tests): matches the gateway_id/secret_ref shape `_job()` builds below."""

    gateway_id = _GATEWAY_ID

    def secret_ref(self, job_id) -> str:
        return f"secret://gateway/{job_id}"

    async def prepare(self, request) -> GatewayRoute:
        return GatewayRoute(
            job_id=request.job_id,
            gateway_id=self.gateway_id,
            key_alias=f"ge-job-{request.job_id}",
            token_id="tok",
            secret_ref=self.secret_ref(request.job_id),
        )

    async def runtime(self, route: GatewayRoute) -> GatewayRuntime:
        return GatewayRuntime(key="sk-runtime-only", base_url=self.gateway_id)

    async def release(self, route: GatewayRoute) -> None:
        return None


_FIXTURES = (
    Path(__file__).parent.parent.parent.parent
    / "packages"
    / "ge-core"
    / "tests"
    / "fixtures"
    / "studio_control"
)
#: Real Unsloth Studio 2026.9.4 tunnel recording, 2026-09-15 (`v1_status_loaded.json`).
_RECORDED_PARALLEL_SLOTS = json.loads(
    (_FIXTURES / "v1_status_loaded.json").read_text()
)["parallel_slots"]


async def _endpoint(
    session,
    users,
    *,
    label: str,
    alias: str,
    parallel_slots: int | None,
    loaded: bool | None = True,
    kind: ServerKind = ServerKind.UNSLOTH_STUDIO,
) -> tuple[ModelEndpoint, EndpointModel]:
    endpoint = ModelEndpoint(
        user_id=users["contributor"],
        label=label,
        access=EndpointAccess.PUBLIC_URL,
        public_url="https://studio.example.com",
        status=EndpointStatus.CONNECTED,
        server_kind=kind,
    )
    session.add(endpoint)
    await session.flush()
    model = EndpointModel(
        endpoint_id=endpoint.endpoint_id,
        model_id=f"unsloth/{alias}",
        display_name=alias,
        gateway_alias=alias,
        parallel_slots=parallel_slots,
        loaded=loaded,
        seen_at=datetime.now(UTC),
    )
    session.add(model)
    await session.flush()
    return endpoint, model


#: Whether `_job` builds a route under the model's own name (alias as its entry) or,
#: as before 2026-10-06, with the alias as its model; every test runs both ways.
_NAMED_ROUTE = {"on": False}


@pytest.fixture(autouse=True, params=(False, True), ids=("alias-model", "named-model"))
def _route_shape(request: pytest.FixtureRequest) -> Iterator[None]:
    """Run each test here against both shapes a self-hosted route can take; other
    modules that borrow `_job` keep the alias shape."""
    _NAMED_ROUTE["on"] = request.param
    yield
    _NAMED_ROUTE["on"] = False


def _job(
    *,
    status: RunStatus,
    environment: str = "gcpbatch",
    agents_count: int = 1,
    n_attempts: int = 1,
    alias: str,
    judge_alias: str | None = None,
    n_concurrent_trials: int | None = None,
    sandbox: bool = False,
) -> JobSubmission:
    job_id = uuid4()
    config: dict = {
        "n_attempts": n_attempts,
        "agents": [{"name": "goose", "model_name": alias}] * agents_count,
    }
    if n_concurrent_trials is not None:
        config["n_concurrent_trials"] = n_concurrent_trials
    sandbox_kwargs = (
        {"sandbox_vcpus": 4, "sandbox_memory_mib": 8192, "sandbox_disk_gib": 100}
        if sandbox
        else {}
    )
    return JobSubmission(
        job_id=job_id,
        kind="harbor_run",
        status=status,
        environment=environment,
        submitted_by="dev-contributor",
        harbor_job_config=config,
        max_attempts=3,
        # The shape a job's workflow leaves: owned, and PENDING waits on capacity.
        workflow_run_id=f"test-run-{job_id}",
        runner_image_workflow_id=synthetic_preparation_identity()
        if environment in VM_LANES
        else None,
        runner_image_digest="registry.test/ge/runner@sha256:" + "a" * 64
        if environment in VM_LANES
        else None,
        wait_reason="capacity" if status is RunStatus.PENDING else None,
        gateway_route=JobGatewayRoute(
            gateway_id=_GATEWAY_ID,
            key_alias=f"ge-job-{job_id}",
            model=f"self-hosted/unsloth/{alias}" if _NAMED_ROUTE["on"] else alias,
            deployment_alias=alias if _NAMED_ROUTE["on"] else None,
            judge_model=judge_alias,
            secret_ref=f"secret://gateway/{job_id}",
        ),
        **sandbox_kwargs,
    )


async def test_two_pending_jobs_on_one_lane_admits_only_one(session, users) -> None:
    alias = "sh-00000001-model"
    await _endpoint(session, users, label="studio-a", alias=alias, parallel_slots=1)
    job_a = _job(status=RunStatus.PENDING, alias=alias)
    job_b = _job(status=RunStatus.PENDING, alias=alias)
    session.add_all([job_a, job_b])
    await session.flush()

    admission = await studio_admission_for_tick(session)

    admitted = set(admission.reservations)
    blocked = set(admission.blocked_job_ids)
    assert len(admitted) == 1 and len(blocked) == 1
    assert admitted | blocked == {job_a.job_id, job_b.job_id}
    assert admission.reservations[next(iter(admitted))] == 1


async def test_a_running_reservation_blocks_a_second_pending_job(
    session, users
) -> None:
    alias = "sh-00000002-model"
    await _endpoint(session, users, label="studio-b", alias=alias, parallel_slots=1)
    running = _job(status=RunStatus.RUNNING, alias=alias, n_concurrent_trials=1)
    pending = _job(status=RunStatus.PENDING, alias=alias)
    session.add_all([running, pending])
    await session.flush()

    admission = await studio_admission_for_tick(session)

    assert admission.blocked_job_ids == [pending.job_id]
    assert admission.reservations == {}
    assert admission.wait_reasons[pending.job_id] == "waiting for a lane on studio-b"


async def test_reservation_never_exceeds_the_remaining_lanes(session, users) -> None:
    """Ceiling from the real recorded probe (`_RECORDED_PARALLEL_SLOTS` == 4),
    not an arbitrary number: 10 requested trials still cap at 4."""
    alias = "sh-00000003-model"
    await _endpoint(
        session,
        users,
        label="studio-c",
        alias=alias,
        parallel_slots=_RECORDED_PARALLEL_SLOTS,
    )
    job = _job(status=RunStatus.PENDING, alias=alias, agents_count=10)
    session.add(job)
    await session.flush()

    admission = await studio_admission_for_tick(session)

    assert admission.reservations[job.job_id] == _RECORDED_PARALLEL_SLOTS == 4


async def test_a_reload_is_live_on_the_next_call_not_cached(session, users) -> None:
    alias = "sh-00000004-model"
    _endpoint_row, model = await _endpoint(
        session, users, label="studio-d", alias=alias, parallel_slots=1
    )
    running = _job(status=RunStatus.RUNNING, alias=alias, n_concurrent_trials=1)
    pending = _job(status=RunStatus.PENDING, alias=alias)
    session.add_all([running, pending])
    await session.flush()

    first = await studio_admission_for_tick(session)
    assert pending.job_id in first.blocked_job_ids

    model.parallel_slots = 2
    await session.flush()

    second = await studio_admission_for_tick(session)
    assert second.reservations.get(pending.job_id) == 1


async def test_the_smaller_endpoint_ceiling_wins_when_model_and_judge_differ(
    session, users
) -> None:
    model_alias = "sh-00000005-model"
    judge_alias = "sh-00000005-judge"
    await _endpoint(
        session, users, label="model-host", alias=model_alias, parallel_slots=3
    )
    await _endpoint(
        session, users, label="judge-host", alias=judge_alias, parallel_slots=1
    )
    job = _job(
        status=RunStatus.PENDING,
        alias=model_alias,
        judge_alias=judge_alias,
        agents_count=5,
    )
    session.add(job)
    await session.flush()

    admission = await studio_admission_for_tick(session)

    assert admission.reservations[job.job_id] == 1


async def test_a_non_lane_bearing_server_kind_is_never_blocked(session, users) -> None:
    alias = "sh-00000006-model"
    await _endpoint(
        session,
        users,
        label="lmstudio-e",
        alias=alias,
        parallel_slots=None,
        loaded=None,
        kind=ServerKind.LMSTUDIO,
    )
    job_a = _job(status=RunStatus.PENDING, alias=alias)
    job_b = _job(status=RunStatus.PENDING, alias=alias)
    session.add_all([job_a, job_b])
    await session.flush()

    admission = await studio_admission_for_tick(session)

    assert admission.blocked_job_ids == []
    assert admission.reservations == {}


async def test_gcpbatch_tick_admits_only_one_lane_worth(session, users) -> None:
    """gcpbatch takes the plain store.claim "remote" path (no ranked CTE):
    `drive(service)`'s local/remote loop, service.py ~3688-3712."""
    from test_durability import FakeRunner, make_service

    from ge_worker.settings import WorkerSettings

    alias = "sh-00000010-model"
    await _endpoint(session, users, label="studio-gcp", alias=alias, parallel_slots=1)
    job_a = _job(status=RunStatus.PENDING, environment="gcpbatch", alias=alias)
    job_b = _job(status=RunStatus.PENDING, environment="gcpbatch", alias=alias)
    session.add_all([job_a, job_b])
    await session.flush()
    job_a_id, job_b_id = job_a.job_id, job_b.job_id

    runner = FakeRunner()
    remote_runner = FakeRunner()
    settings = WorkerSettings(poll_interval_seconds=0.01)
    service = make_service(session, runner, settings)
    service._services = replace(
        service._services,
        runners={"gcpbatch": remote_runner},
        gateway_route_lifecycle=_Lifecycle(),
    )

    await drive(service)

    assert len(remote_runner.submissions) == 1
    claimed_id = remote_runner.submissions[0].job_id
    other_id = job_b_id if claimed_id == job_a_id else job_a_id
    claimed = await session.get(JobSubmission, claimed_id)
    other = await session.get(JobSubmission, other_id)
    assert claimed.status == RunStatus.RUNNING
    assert claimed.harbor_job_config["n_concurrent_trials"] == 1
    assert other.status == RunStatus.PENDING


class _FakeStudioTransport:
    """Serves `/v1/status`; counts calls so a test can prove the throttle held."""

    def __init__(self, active_model: str | None, parallel_slots: int | None) -> None:
        self.active_model = active_model
        self.parallel_slots = parallel_slots
        self.calls = 0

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
        self.calls += 1
        body = {
            "model_identifier": self.active_model,
            "parallel_slots": self.parallel_slots,
        }
        return HttpResponse(200, json.dumps(body).encode())


class _FakeResolver:
    """Always resolves to a public IP; avoids real DNS in the live-refresh test."""

    async def resolve(self, host: str) -> tuple[str, ...]:
        return ("93.184.216.34",)


class _UnusedStore:
    """`upstream_key_secret_ref` is None on the test endpoint, so `.get` must
    never be called; asserts that invariant rather than faking a secret."""

    async def get(self, ref: str) -> str:
        raise AssertionError("store.get must not be called for a keyless endpoint")


async def _locked_live_admission(session, transport):
    """Refresh under the same transaction-scoped lock as the worker's claim pass."""
    await session.execute(
        sa.text(
            "SELECT pg_advisory_xact_lock(hashtext(current_database()), :lock_key)"
        ),
        {"lock_key": 0x474521},
    )
    return await studio_admission_for_tick(
        session,
        store=_UnusedStore(),
        settings=Settings(),
        resolver=_FakeResolver(),
        transport=transport,
    )


@pytest.fixture
async def lane_refresh_sessions(isolated_engine):
    """Independent worker transactions with a committed endpoint owner."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    async with factory() as seed:
        seed.add(
            User(user_id="dev-contributor", role=Role.CONTRIBUTOR, display_name="Owner")
        )
        await seed.commit()
    return factory


@pytest.mark.parametrize("kind", [ServerKind.UNSLOTH_STUDIO, ServerKind.LLAMACPP])
async def test_lane_refresh_survives_worker_restart(
    lane_refresh_sessions, kind
) -> None:
    """A fresh worker session honors the previous worker's committed refresh time."""
    factory = lane_refresh_sessions
    alias = "sh-00000450-restart"
    async with factory() as seed:
        _, model = await _endpoint(
            seed,
            {"contributor": "dev-contributor"},
            label="studio-restart",
            alias=alias,
            parallel_slots=1,
            kind=kind,
        )
        model_id = model.model_id
        pending = _job(status=RunStatus.PENDING, alias=alias)
        seed.add(pending)
        await seed.commit()
    transport = _FakeStudioTransport(active_model=model_id, parallel_slots=2)

    async with factory() as first_worker:
        first = await _locked_live_admission(first_worker, transport)
        await first_worker.commit()
    async with factory() as restarted_worker:
        second = await _locked_live_admission(restarted_worker, transport)
        await restarted_worker.commit()

    assert pending.job_id in first.reservations
    assert pending.job_id in second.reservations
    assert transport.calls == 1


async def test_lane_refresh_orders_oldest_and_skips_unreached(
    lane_refresh_sessions, monkeypatch
) -> None:
    """Committed age orders fresh workers; cuts stamp only reached endpoints."""
    from ge_worker import studio_admission

    factory = lane_refresh_sessions
    old = datetime.now(UTC) - timedelta(hours=1)
    newer = old + timedelta(minutes=1)
    endpoints = []
    async with factory() as seed:
        for index, stamp in enumerate((newer, old, None)):
            alias = f"sh-0000046{index}-order"
            endpoint, _ = await _endpoint(
                seed,
                {"contributor": "dev-contributor"},
                label=f"studio-order-{index}",
                alias=alias,
                parallel_slots=1,
            )
            endpoint.studio_lane_refreshed_at = stamp
            endpoint.public_url = f"https://studio-{index}.example.com"
            endpoints.append(endpoint.endpoint_id)
            seed.add(_job(status=RunStatus.PENDING, alias=alias))
        await seed.commit()
    monkeypatch.setattr(studio_admission, "STUDIO_LANE_REFRESH_SECONDS", 0.5)

    class _Reached(_DrippingStatus):
        """Record which endpoint holds each pass before its one-shot deadline."""

        def __init__(self):
            """Keep only test observations of the live requests."""
            super().__init__(active_model=None, parallel_slots=None)
            self.urls = []

        async def request(self, method, url, **kwargs):
            """Record the target and hold the request until the pass cuts it."""
            self.urls.append(url)
            return await super().request(method, url, **kwargs)

    transport = _Reached()
    for expected in (2, 1):
        async with factory() as worker:
            before = datetime.now(UTC)
            await asyncio.wait_for(_locked_live_admission(worker, transport), timeout=5)
            await worker.commit()
        async with factory() as reader:
            reached = await reader.get(ModelEndpoint, endpoints[expected])
            assert reached.studio_lane_refreshed_at >= before
            untouched = await reader.get(ModelEndpoint, endpoints[0])
            assert untouched.studio_lane_refreshed_at == newer
            if expected == 2:
                oldest = await reader.get(ModelEndpoint, endpoints[1])
                assert oldest.studio_lane_refreshed_at == old
    assert transport.urls == [
        "https://studio-2.example.com/v1/status",
        "https://studio-1.example.com/v1/status",
    ]


async def test_lane_refresh_records_failed_attempt(lane_refresh_sessions) -> None:
    """An unreachable status keeps model facts and its committed retry window."""
    factory = lane_refresh_sessions
    async with factory() as seed:
        endpoint, model = await _endpoint(
            seed,
            {"contributor": "dev-contributor"},
            label="studio-failed",
            alias="sh-00000470-failed",
            parallel_slots=3,
        )
        endpoint_id, model_id = endpoint.endpoint_id, model.model_id
        seed.add(_job(status=RunStatus.PENDING, alias=model.gateway_alias))
        await seed.commit()

    class _Failed(_FakeStudioTransport):
        """A reached endpoint whose status cannot be read."""

        async def request(self, method, url, **kwargs):
            """Fail after reaching the endpoint."""
            self.calls += 1
            raise OSError("Studio disconnected")

    transport = _Failed(active_model=None, parallel_slots=None)
    before = datetime.now(UTC)
    for _ in range(2):
        async with factory() as worker:
            await _locked_live_admission(worker, transport)
            await worker.commit()
    async with factory() as reader:
        stored = await reader.get(ModelEndpoint, endpoint_id)
        model = await reader.get(EndpointModel, (endpoint_id, model_id))
        assert stored.studio_lane_refreshed_at >= before
        assert model.loaded is True and model.parallel_slots == 3
    assert transport.calls == 1


async def test_lane_refresh_rollback_does_not_publish_stale_facts(
    lane_refresh_sessions,
) -> None:
    """A rolled-back refresh persists neither its new facts nor its retry stamp."""
    factory = lane_refresh_sessions
    async with factory() as seed:
        endpoint, model = await _endpoint(
            seed,
            {"contributor": "dev-contributor"},
            label="studio-rollback",
            alias="sh-00000471-rollback",
            parallel_slots=1,
        )
        endpoint_id, model_id = endpoint.endpoint_id, model.model_id
        seed.add(_job(status=RunStatus.PENDING, alias=model.gateway_alias))
        await seed.commit()
    transport = _FakeStudioTransport(active_model=model.model_id, parallel_slots=3)
    async with factory() as failed_worker:
        await _locked_live_admission(failed_worker, transport)
        await failed_worker.rollback()
    async with factory() as restarted_worker:
        stored = await restarted_worker.get(ModelEndpoint, endpoint_id)
        model = await restarted_worker.get(EndpointModel, (endpoint_id, model_id))
        assert stored.studio_lane_refreshed_at is None
        assert model.parallel_slots == 1
        await _locked_live_admission(restarted_worker, transport)
        await restarted_worker.commit()
    async with factory() as reader:
        stored = await reader.get(ModelEndpoint, endpoint_id)
        model = await reader.get(EndpointModel, (endpoint_id, model_id))
        assert stored.studio_lane_refreshed_at is not None
        assert model.parallel_slots == 3
    assert transport.calls == 2


async def test_a_live_unload_blocks_admission_and_throttles_the_reprobe(
    session, users
) -> None:
    """415 finding 1: stored facts say loaded/4 slots, but the principal
    unloaded the model from Studio's own UI; a live refresh must catch that
    before admitting, and a second call inside the throttle window must not
    reprobe the endpoint."""
    alias = "sh-00000020-model"
    await _endpoint(
        session, users, label="studio-f", alias=alias, parallel_slots=4, loaded=True
    )
    job = _job(status=RunStatus.PENDING, alias=alias)
    session.add(job)
    await session.flush()

    transport = _FakeStudioTransport(active_model=None, parallel_slots=None)
    settings = Settings()

    first = await studio_admission_for_tick(
        session,
        store=_UnusedStore(),
        settings=settings,
        resolver=_FakeResolver(),
        transport=transport,
    )

    assert first.blocked_job_ids == [job.job_id]
    assert first.reservations == {}
    assert transport.calls == 1

    second = await studio_admission_for_tick(
        session,
        store=_UnusedStore(),
        settings=settings,
        resolver=_FakeResolver(),
        transport=transport,
    )

    assert transport.calls == 1
    assert second.blocked_job_ids == [job.job_id]


async def test_an_unstamped_running_job_blocks_on_the_conservative_estimate(
    session, users
) -> None:
    """415 finding 2: a legacy RUNNING row with no `n_concurrent_trials` stamp
    is charged `min(trial_count, ceiling)`, not zero."""
    alias = "sh-00000021-model"
    await _endpoint(session, users, label="studio-g", alias=alias, parallel_slots=1)
    running = _job(status=RunStatus.RUNNING, alias=alias)
    pending = _job(status=RunStatus.PENDING, alias=alias)
    session.add_all([running, pending])
    await session.flush()

    admission = await studio_admission_for_tick(session)

    assert admission.blocked_job_ids == [pending.job_id]
    assert admission.reservations == {}


async def test_a_running_row_with_terminal_status_set_does_not_block(
    session, users
) -> None:
    """415 finding 4: a RUNNING row with `terminal_status` set (an ingestion
    retry) holds no execution slot and must not be charged against the lane."""
    alias = "sh-00000022-model"
    await _endpoint(session, users, label="studio-h", alias=alias, parallel_slots=1)
    running = _job(status=RunStatus.RUNNING, alias=alias, n_concurrent_trials=1)
    running.terminal_status = RunStatus.FAILED
    pending = _job(status=RunStatus.PENDING, alias=alias)
    session.add_all([running, pending])
    await session.flush()

    admission = await studio_admission_for_tick(session)

    assert admission.reservations.get(pending.job_id) == 1
    assert pending.job_id not in admission.blocked_job_ids


async def test_a_job_awaiting_its_image_build_does_not_consume_the_reservation(
    session, users
) -> None:
    """415 finding 5: a PENDING job `store.claim` cannot yet claim (here, a
    retry backoff not yet elapsed) must not be charged, so it cannot block a
    ready sibling on the same one-lane endpoint."""
    alias = "sh-00000023-model"
    await _endpoint(session, users, label="studio-i", alias=alias, parallel_slots=1)
    waiting = _job(status=RunStatus.PENDING, environment="gcpbatch", alias=alias)
    ready = _job(status=RunStatus.PENDING, environment="gcpbatch", alias=alias)
    now = datetime.now(UTC)
    # `waiting` sorts first, so the pre-fix (unfactored) predicate would have
    # consumed the lane on it before ever reaching `ready`.
    waiting.submitted_at = now
    waiting.available_at = now + timedelta(hours=1)
    ready.submitted_at = now + timedelta(microseconds=1)
    ready.available_at = now
    session.add_all([waiting, ready])
    await session.flush()

    admission = await studio_admission_for_tick(session)

    assert admission.reservations == {ready.job_id: 1}
    assert admission.blocked_job_ids == []
    assert waiting.job_id not in admission.reservations
    assert waiting.job_id not in admission.blocked_job_ids


async def test_the_runner_wide_cap_limits_the_reservation_below_endpoint_lanes(
    session, users
) -> None:
    """415 finding 6: `RunnerSettings.n_concurrent_trials` -- the worker's own
    concurrency cap -- must join the min, not just the endpoint's lane count."""
    alias = "sh-00000024-model"
    await _endpoint(session, users, label="studio-j", alias=alias, parallel_slots=4)
    job = _job(status=RunStatus.PENDING, alias=alias, agents_count=10)
    session.add(job)
    await session.flush()

    admission = await studio_admission_for_tick(
        session, settings=Settings(runner=RunnerSettings(n_concurrent_trials=1))
    )

    assert admission.reservations[job.job_id] == 1


async def test_a_malformed_running_config_fails_closed_to_the_full_ceiling(
    session, users
) -> None:
    """Round-1 addendum (CodeRabbit, duplicates finding 2): a RUNNING row
    whose config cannot be reconstructed into a trial count is fail-closed
    to the full ceiling, not left to crash or under-charge as free lanes."""
    alias = "sh-00000025-model"
    await _endpoint(session, users, label="studio-k", alias=alias, parallel_slots=1)
    running = _job(status=RunStatus.RUNNING, alias=alias)
    running.harbor_job_config = {"n_attempts": "bogus", "agents": []}
    pending = _job(status=RunStatus.PENDING, alias=alias)
    session.add_all([running, pending])
    await session.flush()

    admission = await studio_admission_for_tick(session)

    assert admission.blocked_job_ids == [pending.job_id]
    assert admission.reservations == {}


async def test_admission_matches_a_route_frozen_on_the_legacy_alias(
    session, users
) -> None:
    """A row renamed to the quant scheme keeps its pre-quant name registered;
    a job whose route froze that name still reaches the row's lanes."""
    alias = "sh-00000120-model-ud-iq1-m"
    legacy = "sh-00000120-model-bf0e9c66"
    _endpoint_row, model = await _endpoint(
        session, users, label="studio-legacy", alias=alias, parallel_slots=2
    )
    model.legacy_gateway_alias = legacy
    job = _job(status=RunStatus.PENDING, alias=legacy)
    session.add(job)
    await session.flush()

    admission = await studio_admission_for_tick(session)

    assert admission.reservations.get(job.job_id) == 1


@pytest.mark.parametrize("local_state", [None, "loaded", "failed"])
async def test_manual_settings_hold_blocks_new_admissions_until_released(
    session, users, local_state
) -> None:
    """An API load reservation is visible even to a different worker process."""
    endpoint, _ = await _endpoint(
        session, users, label="studio", alias="sh-00000099-settings", parallel_slots=4
    )
    endpoint.studio_load_expires_at = datetime.now(UTC) + timedelta(minutes=20)
    pending = _job(status=RunStatus.PENDING, alias="sh-00000099-settings")
    session.add(pending)
    await session.flush()
    load_jobs = {}
    if local_state is not None:
        session.add(
            StudioLoadJobRow(
                endpoint_id=endpoint.endpoint_id,
                model_id="unsloth/sh-00000099-settings",
                load_request_id="previous-load",
                gateway_alias="sh-00000099-settings",
                started_at=datetime.now(UTC) - timedelta(minutes=1),
                state=local_state,
            )
        )
        await session.flush()
    admission = await studio_admission_for_tick(session, load_jobs=load_jobs)
    assert admission.blocked_job_ids == [pending.job_id]
    assert admission.reservations == {}
    endpoint.studio_load_expires_at = None
    await session.flush()
    admission = await studio_admission_for_tick(session)
    assert pending.job_id in admission.reservations


@pytest.mark.parametrize("judge", [False, True])
async def test_settings_wait_counts_running_model_and_judge_routes(
    session, users, judge
) -> None:
    """Only nonterminal running uses of either route keep the endpoint busy."""
    from ge_api.services.studio_control import _endpoint_in_use

    alias = "sh-00000098-settings"
    endpoint, _ = await _endpoint(
        session, users, label="studio", alias=alias, parallel_slots=4
    )
    job = _job(
        status=RunStatus.RUNNING,
        alias="sh-00000097-other" if judge else alias,
        judge_alias=alias if judge else None,
    )
    session.add(job)
    await session.flush()
    assert await _endpoint_in_use(session, endpoint.endpoint_id)
    job.status = RunStatus.SUCCEEDED
    await session.flush()
    assert not await _endpoint_in_use(session, endpoint.endpoint_id)


async def test_status_omitting_context_preserves_known_context_facts(
    session, users
) -> None:
    """Older status responses must not erase context discovered by the full probe."""
    alias = "sh-00000200-context"
    _, model = await _endpoint(
        session, users, label="studio-context", alias=alias, parallel_slots=4
    )
    model.context_length = 128000
    model.training_context_length = 131072
    pending = _job(status=RunStatus.PENDING, alias=alias)
    session.add(pending)
    await session.flush()

    admission = await studio_admission_for_tick(
        session,
        store=_UnusedStore(),
        settings=Settings(),
        resolver=_FakeResolver(),
        transport=_FakeStudioTransport(active_model=model.model_id, parallel_slots=2),
    )

    assert pending.job_id in admission.reservations
    assert model.parallel_slots == 2
    assert model.context_length == 128000
    assert model.training_context_length == 131072


class _DrippingStatus(_FakeStudioTransport):
    """A Studio whose `/v1/status` starts answering and never finishes, as one
    sending a byte inside each per-read timeout does."""

    async def request(self, method, url, **kwargs):
        """Count the call, then hold it open for good."""
        self.calls += 1
        await asyncio.Event().wait()
        raise AssertionError


async def test_a_dripping_studio_status_does_not_hold_the_admission_tick(
    session, users, monkeypatch
) -> None:
    """Security parity with PR 2499: `/v1/status` runs inline under the admission
    lock, so a server dripping bytes must not hold the tick past its refresh window."""
    from ge_worker import studio_admission

    alias = "sh-00000300-drip"
    await _endpoint(session, users, label="studio-drip", alias=alias, parallel_slots=4)
    pending = _job(status=RunStatus.PENDING, alias=alias)
    session.add(pending)
    await session.flush()
    monkeypatch.setattr(studio_admission, "STUDIO_LANE_REFRESH_SECONDS", 0.5)
    transport = _DrippingStatus(active_model=None, parallel_slots=None)

    admission = await asyncio.wait_for(
        studio_admission_for_tick(
            session,
            store=_UnusedStore(),
            settings=Settings(),
            resolver=_FakeResolver(),
            transport=transport,
        ),
        timeout=5,
    )

    assert transport.calls == 1
    assert pending.job_id in admission.reservations


async def test_dripping_studio_statuses_share_one_refresh_deadline(
    session, users, monkeypatch
) -> None:
    """Two dripping endpoints hold the tick for one refresh window, not one each, as
    the refresh runs under the admission lock that every tenant's lanes wait on."""
    from ge_worker import studio_admission

    window = 1.0
    jobs = []
    for index in range(2):
        alias = f"sh-0000031{index}-drip"
        await _endpoint(
            session, users, label=f"studio-drip-{index}", alias=alias, parallel_slots=4
        )
        jobs.append(_job(status=RunStatus.PENDING, alias=alias))
    session.add_all(jobs)
    await session.flush()
    monkeypatch.setattr(studio_admission, "STUDIO_LANE_REFRESH_SECONDS", window)
    transport = _DrippingStatus(active_model=None, parallel_slots=None)
    loop = asyncio.get_running_loop()

    started = loop.time()
    admission = await asyncio.wait_for(
        studio_admission_for_tick(
            session,
            store=_UnusedStore(),
            settings=Settings(),
            resolver=_FakeResolver(),
            transport=transport,
        ),
        timeout=10,
    )

    # A quarter window of slack for the DB work: one window each would take two.
    assert loop.time() - started < window * 1.25
    assert all(job.job_id in admission.reservations for job in jobs)


async def test_a_hanging_dns_lookup_does_not_hold_the_admission_tick(
    session, users, monkeypatch
) -> None:
    """The refresh's DNS lookup and key read share its deadline with `/v1/status`."""
    from ge_worker import studio_admission

    class _HangingResolver:
        """DNS that never answers."""

        async def resolve(self, host: str) -> tuple[str, ...]:
            """Wait for good."""
            await asyncio.Event().wait()
            raise AssertionError

    alias = "sh-00000320-drip"
    await _endpoint(session, users, label="studio-dns", alias=alias, parallel_slots=4)
    pending = _job(status=RunStatus.PENDING, alias=alias)
    session.add(pending)
    await session.flush()
    monkeypatch.setattr(studio_admission, "STUDIO_LANE_REFRESH_SECONDS", 0.5)

    admission = await asyncio.wait_for(
        studio_admission_for_tick(
            session,
            store=_UnusedStore(),
            settings=Settings(),
            resolver=_HangingResolver(),
            transport=_DrippingStatus(active_model=None, parallel_slots=None),
        ),
        timeout=5,
    )

    assert pending.job_id in admission.reservations


async def test_an_endpoint_that_holds_the_pass_does_not_keep_the_others_behind_it(
    session, users, monkeypatch
) -> None:
    """The pass reaches the least recently refreshed endpoint first, so one that holds
    the whole window each time it is due cannot keep a never-refreshed one waiting."""
    from ge_worker import studio_admission

    first, _ = await _endpoint(
        session, users, label="studio-old", alias="sh-00000320-old", parallel_slots=4
    )
    second, _ = await _endpoint(
        session, users, label="studio-new", alias="sh-00000321-new", parallel_slots=4
    )
    session.add_all(
        [
            _job(status=RunStatus.PENDING, alias="sh-00000320-old"),
            _job(status=RunStatus.PENDING, alias="sh-00000321-new"),
        ]
    )
    await session.flush()
    monkeypatch.setattr(studio_admission, "STUDIO_LANE_REFRESH_SECONDS", 0.5)
    old = datetime.now(UTC) - timedelta(hours=1)
    first.studio_lane_refreshed_at = old
    await session.flush()

    await asyncio.wait_for(
        studio_admission_for_tick(
            session,
            store=_UnusedStore(),
            settings=Settings(),
            resolver=_FakeResolver(),
            transport=_DrippingStatus(active_model=None, parallel_slots=None),
        ),
        timeout=5,
    )

    # Only the endpoint reached first is stamped before the window runs out.
    assert second.studio_lane_refreshed_at is not None
    assert first.studio_lane_refreshed_at == old


async def test_a_check_cut_by_the_window_is_not_retried_in_the_same_tick(
    session, users, monkeypatch
) -> None:
    """Admission runs more than one pass under its lock; a check the first pass's
    window cut is stamped when it ended, so the next pass does not spend another."""
    from ge_worker import studio_admission

    alias = "sh-00000330-drip"
    await _endpoint(
        session, users, label="studio-drip-twice", alias=alias, parallel_slots=4
    )
    session.add(_job(status=RunStatus.PENDING, alias=alias))
    await session.flush()
    monkeypatch.setattr(studio_admission, "STUDIO_LANE_REFRESH_SECONDS", 0.5)
    transport = _DrippingStatus(active_model=None, parallel_slots=None)

    for _ in range(2):
        await asyncio.wait_for(
            studio_admission_for_tick(
                session,
                store=_UnusedStore(),
                settings=Settings(),
                resolver=_FakeResolver(),
                transport=transport,
            ),
            timeout=5,
        )

    assert transport.calls == 1


async def test_every_pass_in_a_tick_shares_one_refresh_window(
    session, users, monkeypatch
) -> None:
    """With two dripping endpoints, a second pass in the same tick does not open a
    new window for the endpoint the first pass's window never reached."""
    from ge_worker import studio_admission

    for n in (1, 2):
        alias = f"sh-0000034{n}-drip"
        await _endpoint(
            session, users, label=f"studio-drip-{n}", alias=alias, parallel_slots=4
        )
        session.add(_job(status=RunStatus.PENDING, alias=alias))
    await session.flush()
    monkeypatch.setattr(studio_admission, "STUDIO_LANE_REFRESH_SECONDS", 0.5)
    transport = _DrippingStatus(active_model=None, parallel_slots=None)
    started = asyncio.get_running_loop().time()

    for _ in range(2):
        await asyncio.wait_for(
            studio_admission_for_tick(
                session,
                store=_UnusedStore(),
                settings=Settings(),
                resolver=_FakeResolver(),
                transport=transport,
                refresh_deadline=started + 0.5,
            ),
            timeout=5,
        )

    assert transport.calls == 1


@pytest.mark.parametrize("changed_facts", [False, True], ids=["unchanged", "changed"])
@pytest.mark.parametrize(
    "lock_models", [False, True], ids=["endpoint-only", "api-both-rows"]
)
async def test_a_busy_endpoint_row_does_not_stall_an_unrelated_job_claim(
    lane_refresh_sessions,
    changed_facts,
    lock_models,
) -> None:
    """A lane refresh skips an API-held row before writing facts or its timestamp."""
    from ge_worker import store
    from ge_worker.studio_admission import _refresh_lane_facts

    factory = lane_refresh_sessions
    async with factory() as seed:
        endpoint, model = await _endpoint(
            seed,
            {"contributor": "dev-contributor"},
            label="studio-busy",
            alias="sh-00000480-busy",
            parallel_slots=2,
        )
        await _endpoint(
            seed,
            {"contributor": "dev-contributor"},
            label="studio-unrelated",
            alias="sh-00000481-unrelated",
            parallel_slots=1,
        )
        unrelated = _job(status=RunStatus.PENDING, alias="sh-00000481-unrelated")
        seed.add(unrelated)
        await seed.commit()
        endpoint_id, model_id = endpoint.endpoint_id, model.model_id
        unrelated_id = unrelated.job_id
    slots = 3 if changed_facts else 2
    transport = _FakeStudioTransport(active_model=model_id, parallel_slots=slots)
    worker_pid = asyncio.get_running_loop().create_future()

    async def refresh_and_claim():
        """Keep the production admission lock until the unrelated claim commits."""
        async with factory() as worker:
            worker_pid.set_result(
                await worker.scalar(sa.text("SELECT pg_backend_pid()"))
            )
            await worker.execute(
                sa.text(
                    "SELECT pg_advisory_xact_lock(hashtext(current_database()), :key)"
                ),
                {"key": 0x474521},
            )
            await _refresh_lane_facts(
                worker,
                {endpoint_id},
                store=_UnusedStore(),
                settings=Settings(),
                resolver=_FakeResolver(),
                transport=transport,
                refresh_deadline=asyncio.get_running_loop().time() + 0.05,
            )
            claimed = await store.claim(worker, job_ids=[unrelated_id])
            assert claimed is not None
            await worker.commit()
            return claimed.job_id

    async with factory() as api_refresh:
        holder_pid = await api_refresh.scalar(sa.text("SELECT pg_backend_pid()"))
        # Refresh Models flushes probed_at before awaiting serial gateway registration.
        await api_refresh.execute(
            sa.update(ModelEndpoint)
            .where(ModelEndpoint.endpoint_id == endpoint_id)
            .values(probed_at=datetime.now(UTC))
        )
        if lock_models:
            await api_refresh.execute(
                sa.update(EndpointModel)
                .where(EndpointModel.endpoint_id == endpoint_id)
                .values(seen_at=datetime.now(UTC))
            )
        task = asyncio.create_task(refresh_and_claim())
        try:
            try:
                claimed_id = await asyncio.wait_for(asyncio.shield(task), timeout=0.5)
            except TimeoutError:
                blocked_by_refresh = await api_refresh.scalar(
                    sa.text("SELECT :holder = ANY(pg_blocking_pids(:worker))"),
                    {"holder": holder_pid, "worker": await worker_pid},
                )
                assert blocked_by_refresh is True
                pytest.fail(
                    "lane refresh waited for the API-held endpoint row beyond its "
                    "deadline while retaining the shared admission lock"
                )
            assert claimed_id == unrelated_id
            assert transport.calls == 0
        finally:
            await api_refresh.rollback()
            await asyncio.wait_for(task, timeout=5)
    async with factory() as reader:
        endpoint = await reader.get(ModelEndpoint, endpoint_id)
        model = await reader.get(EndpointModel, (endpoint_id, model_id))
        unrelated = await reader.get(JobSubmission, unrelated_id)
        assert endpoint is not None and endpoint.studio_lane_refreshed_at is None
        assert model is not None and model.loaded is True and model.parallel_slots == 2
        assert unrelated is not None and unrelated.status is RunStatus.RUNNING

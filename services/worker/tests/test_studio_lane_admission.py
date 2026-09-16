"""Studio lane admission caps concurrent trials at a loaded endpoint's
probed `parallel_slots` and queues the rest (ticket 415 layer 3)."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

from ge_api.db.tables import (
    EndpointModel,
    JobGatewayRoute,
    JobSubmission,
    ModelEndpoint,
)
from ge_core.models.self_hosted import EndpointAccess, EndpointStatus, ServerKind
from ge_core.ports.gateway_route import GatewayRoute, GatewayRuntime
from ge_core.ports.runner import RunStatus
from ge_worker.studio_admission import studio_admission_for_tick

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
            deployment_alias=request.deployment_alias,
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
        gateway_route=JobGatewayRoute(
            gateway_id=_GATEWAY_ID,
            key_alias=f"ge-job-{job_id}",
            model=alias,
            judge_model=judge_alias,
            max_budget_usd=Decimal("1.0"),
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
    `service.tick()`'s local/remote loop, service.py ~3688-3712."""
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
    settings = WorkerSettings(lease_seconds=60, poll_interval_seconds=0.01)
    service = make_service(session, runner, settings)
    service._services = replace(
        service._services,
        runners={"gcpbatch": remote_runner},
        gateway_route_lifecycle=_Lifecycle(),
    )

    await service.tick()

    assert len(remote_runner.submissions) == 1
    claimed_id = remote_runner.submissions[0].job_id
    other_id = job_b_id if claimed_id == job_a_id else job_a_id
    claimed = await session.get(JobSubmission, claimed_id)
    other = await session.get(JobSubmission, other_id)
    assert claimed.status == RunStatus.RUNNING
    assert claimed.harbor_job_config["n_concurrent_trials"] == 1
    assert other.status == RunStatus.PENDING


async def test_awsbatch_tick_also_respects_the_studio_ceiling(session, users) -> None:
    """The AWS ranked-CTE path (`_aws_claimable_ids`) gets the same filter."""
    from test_durability import FakeRunner, make_service

    from ge_core.aws_batch.models import AwsBatchSettings
    from ge_worker.settings import WorkerSettings

    alias = "sh-00000011-model"
    await _endpoint(session, users, label="studio-aws", alias=alias, parallel_slots=1)
    job_a = _job(
        status=RunStatus.PENDING, environment="awsbatch", alias=alias, sandbox=True
    )
    job_b = _job(
        status=RunStatus.PENDING, environment="awsbatch", alias=alias, sandbox=True
    )
    session.add_all([job_a, job_b])
    await session.flush()

    remote = FakeRunner()
    settings = WorkerSettings(
        lease_seconds=60,
        poll_interval_seconds=0.01,
        max_running_jobs=1,
        max_running_remote_jobs=1,
        max_aws_launches_per_tick=500,
    )
    service = make_service(session, FakeRunner(), settings)
    wide = service._services.settings.model_copy(
        update={"awsbatch": AwsBatchSettings(max_running_jobs=5)}
    )
    service._services = replace(
        service._services,
        runners={"awsbatch": remote},
        settings=wide,
        gateway_route_lifecycle=_Lifecycle(),
    )

    await service.tick()

    assert len(remote.submissions) == 1

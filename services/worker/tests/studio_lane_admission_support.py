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






























class _DrippingStatus(_FakeStudioTransport):
    """A Studio whose `/v1/status` starts answering and never finishes, as one
    sending a byte inside each per-read timeout does."""

    async def request(self, method, url, **kwargs):
        """Count the call, then hold it open for good."""
        self.calls += 1
        await asyncio.Event().wait()
        raise AssertionError















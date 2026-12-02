"""Studio lane admission caps concurrent trials at a loaded endpoint's
probed `parallel_slots` and queues the rest (ticket 415 layer 3)."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest

from ge_api.db.tables import (
    EndpointModel,
    JobGatewayRoute,
    JobSubmission,
    ModelEndpoint,
)
from ge_core.lanes import VM_LANES
from ge_core.models.self_hosted import EndpointAccess, EndpointStatus, ServerKind
from ge_core.ports.runner import RunStatus
from ge_worker.testing import synthetic_preparation_identity

_GATEWAY_ID = "https://gateway.example"


_FIXTURES = (
    Path(__file__).parent.parent.parent.parent
    / "packages"
    / "ge-core"
    / "tests"
    / "fixtures"
    / "studio_control"
)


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


class _FakeResolver:
    """Always resolves to a public IP; avoids real DNS in the live-refresh test."""

    async def resolve(self, host: str) -> tuple[str, ...]:
        return ("93.184.216.34",)


class _UnusedStore:
    """`upstream_key_secret_ref` is None on the test endpoint, so `.get` must
    never be called; asserts that invariant rather than faking a secret."""

    async def get(self, ref: str) -> str:
        raise AssertionError("store.get must not be called for a keyless endpoint")

"""SQL-selected rollout policy wins over worker-local contracts and image pointers."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from test_durability import FakeRunner, make_service

from ge_api.db.tables import JobSubmission, RunnerPreparationPolicy
from ge_core.ports.runner import RunStatus
from ge_core.runner_images import (
    RunnerImageRequest,
    RunnerPreparationFailed,
    RunnerPreparationPending,
)
from ge_worker import store
from ge_worker.runner_policy import preparation_identity
from ge_worker.service import HOLD_RETRY
from ge_worker.settings import WorkerSettings
from ge_worker.testing import batch_handle_json
from ge_worker.workflows.payloads import Phase


class PolicyRunner(FakeRunner):
    """Expose a worker's fixed contract and configured reference with fresh evidence."""

    def __init__(self, request, reference):
        """Retain independent worker facts without mutating the shared selection."""
        super().__init__()
        self.request = request
        self.runner_image_reference = reference
        self.inspections = []

    def runner_image_request(self, provider):
        """Use the real build identity without adding the configured-reference hash."""
        assert provider == self.request.provider
        return self.request

    async def inspect_runner_image(self, reference=None):
        """Record exact candidate probes independently of the configured tag."""
        self.inspections.append(reference)
        return [], reference or (
            self.runner_image_reference
            if "@sha256:" in self.runner_image_reference
            else self.request.repository + "@sha256:" + "a" * 64
        )


def worker(session, request, reference):
    """Build a production service whose VM adapter has independent local facts."""
    runner = PolicyRunner(request, reference)
    service = make_service(session, runner, WorkerSettings())
    service._services = replace(service._services, runners={"gcpbatch": runner})
    return service, runner


async def selected(session, service, request, reference):
    """Model the durable row published by the selected controller before activities."""
    policy = RunnerPreparationPolicy(
        deployment=service.deployment,
        environment="gcpbatch",
        preparation_identity=preparation_identity(request.workflow_id, reference),
        request_workflow_id=request.workflow_id,
        configured_reference=reference,
    )
    await session.merge(policy)
    await session.flush()
    return policy


async def prepared_job(session, service, request, reference):
    """Keep the controller-selected completion and its exact run and digest."""
    row = await store.enqueue(session, harbor_job_config={}, environment="gcpbatch")
    row.deployment = service.deployment
    row.workflow_run_id = "owner"
    row.wait_reason = "capacity"
    row.runner_image_workflow_id = preparation_identity(request.workflow_id, reference)
    row.runner_image_run_id = "exact-run"
    row.runner_image_digest = request.repository + "@sha256:" + "a" * 64
    await session.commit()
    return row


















@pytest.mark.parametrize("control", [False, True])
async def test_startup_publishes_only_on_leased_controller_before_temporal(
    monkeypatch, tmp_path, control
):
    """Only leased controllers publish before activities start."""
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from ge_api.settings import ApiSettings
    from ge_core.config import TemporalSettings
    from ge_worker import main

    events = []
    lease = SimpleNamespace(release=AsyncMock())
    temporal = TemporalSettings().for_deployment("test")
    monkeypatch.setattr(
        main,
        "get_settings",
        lambda: SimpleNamespace(
            runner_work_dir=tmp_path,
            job_temporal=temporal,
            deployment="test",
        ),
    )
    monkeypatch.setattr(
        main,
        "get_worker_settings",
        lambda: WorkerSettings(serves=["control"] if control else ["shared"]),
    )
    monkeypatch.setattr(
        main,
        "get_api_settings",
        lambda: ApiSettings(
            database_url="postgresql+asyncpg://ge:ge@localhost/ge_test_runner636_identity"
        ),
    )
    monkeypatch.setattr(
        main, "acquire_instance_locks", lambda *_: SimpleNamespace(release=lambda: None)
    )
    monkeypatch.setattr(main, "get_sessionmaker", lambda *_: object())
    monkeypatch.setattr(main, "assert_database_schema_current", AsyncMock())
    monkeypatch.setattr(main, "assert_verifier_parity", AsyncMock())
    monkeypatch.setattr(main, "acquire_control_lease", AsyncMock(return_value=lease))
    monkeypatch.setattr(main, "build_services", lambda **_: SimpleNamespace(runners={}))
    monkeypatch.setattr(main, "warm_runner_code", AsyncMock())

    class Service:
        """Keep the startup ordering visible independently of Temporal side effects."""

        def __init__(self, *args, control_lease=None):
            """Publishing authority comes from the actual control lease."""
            self.lease = control_lease

        async def publish_runner_policy(self):
            """A shared-only service has no lease with which to publish policy."""
            if self.lease is not None:
                assert self.lease is lease
                events.append("publish")

    async def stop_before_temporal(*args):
        """Observe startup ordering without connecting to Temporal."""
        events.append("temporal")
        raise asyncio.CancelledError

    monkeypatch.setattr(main, "JobService", Service)
    monkeypatch.setattr(main, "connect_temporal", stop_before_temporal)
    with pytest.raises(asyncio.CancelledError):
        await main.run()
    assert events == (["publish", "temporal"] if control else ["temporal"])
    assert main.acquire_control_lease.await_count == int(control)
    assert lease.release.await_count == int(control)

















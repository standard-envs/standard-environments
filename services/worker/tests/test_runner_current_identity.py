"""Preparation, SQL admission and initial launch share one current image identity."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.sql import visitors
from test_durability import FakeRunner, make_service

from ge_api.db.tables import PreparationBuild
from ge_core.gcp_batch.testing import FakeImages, Harness, batch_settings
from ge_core.ports.runner import RunStatus
from ge_core.runner_contract import worker_runner_contract_digest
from ge_core.runner_images import RunnerImageRequest, RunnerPreparationFailed
from ge_worker import store
from ge_worker.runner_policy import preparation_identity
from ge_worker.settings import WorkerSettings
from ge_worker.testing import select_runner_policy
from ge_worker.workflows.payloads import Phase

pytest_plugins = ["test_worker_runner_preparation"]






async def test_structural_vm_capability_completes_without_a_gcp_type(
    preparation, monkeypatch
):
    """A registered future VM capability persists the same completion facts as GCP."""
    from ge_core import runner_images

    service, job, _, _, session, request = preparation
    monkeypatch.setitem(runner_images.RUNNER_MODULES, "futurevm", "future.runner")
    monkeypatch.setattr(
        "ge_worker.service.RUNNER_IMAGE_LANES", {"gcpbatch", "futurevm"}
    )
    request = replace(request, provider="futurevm")
    digest = request.repository + "@sha256:" + "c" * 64

    class FutureRunner:
        """Supply the production preparation capability independently of GCP."""

        runner_image_reference = request.repository + ":main"

        def runner_image_request(self, provider):
            """Freeze this fixture's configured provider and authority."""
            assert provider == "futurevm"
            return request

        async def inspect_runner_image(self, reference=None):
            """Fresh metadata names the exact compatible immutable image."""
            return [], reference or digest

        def for_runner_image(self, reference):
            """Return a job-local adapter with the selected immutable image."""
            return self

        def select_runner_image(self, reference):
            """Capture phase selection without updating shared configuration."""
            self.selected = reference

    runner = FutureRunner()
    service._selected_runner_policy.return_value = SimpleNamespace(
        preparation_identity=preparation_identity(
            request.workflow_id, runner.runner_image_reference
        ),
        request_workflow_id=request.workflow_id,
        configured_reference=runner.runner_image_reference,
    )
    job.environment = "futurevm"
    # A phase boundary prepares in place; queued rows read the shared verdict.
    job.status = RunStatus.RUNNING
    job.runner_image_workflow_id = None
    job.runner_image_run_id = None
    monkeypatch.setattr(service, "_runner_for", lambda _, **kwargs: runner)
    assert await service._prepare_runner_image(session, job) is None
    assert job.runner_image_workflow_id == preparation_identity(
        request.workflow_id, runner.runner_image_reference
    )
    assert job.runner_image_digest == digest and job.wait_reason is None


async def test_unsupported_vm_fails_clearly_but_local_runner_skips(
    preparation, monkeypatch
):
    """Missing VM preparation support refuses instead of clearing an incomplete hold."""
    service, job, _, _, session, _ = preparation
    monkeypatch.setattr(service, "_runner_for", lambda _, **kwargs: object())
    with pytest.raises(RunnerPreparationFailed, match="preparation capability"):
        await service._prepare_runner_image(session, job)
    job.environment = "docker"
    assert await service._prepare_runner_image(session, job) is None
    assert job.wait_reason is None






@pytest.mark.parametrize(
    "reason",
    [
        "runner_image_behind_contract: incompatible",
        "runner_image_wrong_provider: foreign",
        "runner_publication_configuration: missing key",
    ],
)
async def test_launch_refusals_do_not_become_transient_preparation_holds(
    preparation, reason
):
    """A stored digest is pinned without asking the fresh probe that would refuse it."""
    service, job, runner, _, _, request = preparation
    digest = request.repository + "@sha256:" + "c" * 64
    job.runner_image_digest = digest
    job.runner_image_started_at = None
    runner._probe_mock.side_effect = None
    runner._probe_mock.return_value = reason
    pinned = await service._prepared_launch_runner(job, preparation[4])
    assert pinned._job_runner_image == digest
    assert runner._probe_mock.await_count == 0
    assert job.runner_image_digest == digest


@pytest.mark.parametrize("environment", ["docker", "gcpbatch"])
async def test_host_vm_skips_image_preparation_but_image_vm_requires_capability(
    preparation, monkeypatch, environment
):
    """Host-driven Harbor needs no runner image."""
    service, job, _, _, session, _ = preparation
    runner = object()
    job.environment = environment
    monkeypatch.setattr(service, "_runner_for", lambda _, **kwargs: runner)
    if environment == "gcpbatch":
        with pytest.raises(RunnerPreparationFailed, match="preparation capability"):
            await service._prepare_runner_image(session, job)
        with pytest.raises(RunnerPreparationFailed, match="preparation capability"):
            await service._prepared_launch_runner(job, preparation[4])
    else:
        assert await service._prepare_runner_image(session, job) is None
        assert job.wait_reason is None
        assert await service._prepared_launch_runner(job, preparation[4]) is runner


def _evaluate_admission_predicate(expression, environment, **overrides):
    """Execute the real admission SQL against literal row values without storage."""
    now = datetime.now(UTC)
    values = {
        "environment": environment,
        "harbor_job_config": {},
        "status": RunStatus.PENDING,
        "available_at": now - timedelta(seconds=1),
        "cancel_requested_at": None,
        "terminal_status": None,
        "workflow_run_id": "owner",
        "wait_reason": "capacity",
        "deployment": "test",
        "runner_image_workflow_id": None,
        "runner_image_digest": None,
        "runner_image_started_at": None,
        "runner_image_error": None,
        **overrides,
    }

    def literal_row(node):
        """Replace mapped columns, retaining their actual SQL types and operators."""
        if getattr(getattr(node, "table", None), "name", None) == "job_submissions":
            return sa.literal(values[node.key], type_=node.type)
        return None

    query = sa.select(visitors.replacement_traverse(expression, {}, literal_row))
    engine = sa.create_engine("sqlite://")
    try:
        with engine.connect() as connection:
            return bool(connection.scalar(query))
    finally:
        engine.dispose()


@pytest.mark.parametrize("requests", [None, {"gcpbatch": "current"}])
def test_admission_sql_keeps_host_vm_out_of_image_proof_gate(requests, monkeypatch):
    """Host-lane admission needs no image marker; GCP still needs current proof."""
    # The campaign and pause gates read run group tables this row-only SQL lacks.
    monkeypatch.setattr(store, "_pledged_to_a_filling_campaign", sa.false)
    monkeypatch.setattr(store, "_held_by_a_paused_group", sa.false)
    expression = sa.and_(
        *store.claim_readiness_conditions(datetime.now(UTC), runner_requests=requests)
    )
    assert _evaluate_admission_predicate(expression, "docker")
    assert not _evaluate_admission_predicate(expression, "gcpbatch")
    assert _evaluate_admission_predicate(
        expression,
        "gcpbatch",
        runner_image_workflow_id="current",
        runner_image_digest="registry.test/ge/runner@sha256:" + "c" * 64,
    )


async def test_image_identity_invalidation_preserves_host_vm_capacity_wait(
    preparation, monkeypatch
):
    """Selected-policy invalidation excludes host VM lanes with no runner image."""
    # The campaign and pause gates read run group tables this row-only SQL lacks.
    # Review finding shown invalid: the hold clause is guarded on Postgres, where
    # `test_held_rows_keep_stale_runner_proof_until_released` executes this UPDATE.
    monkeypatch.setattr(store, "_pledged_to_a_filling_campaign", sa.false)
    monkeypatch.setattr(store, "_held_by_a_paused_group", sa.false)
    service, _, _, _, session, _ = preparation
    service._services = SimpleNamespace(settings=SimpleNamespace(deployment="test"))
    session.execute = AsyncMock()
    await service._invalidate_runner_preparations(session, {"gcpbatch": "current"})
    statement = session.execute.await_args.args[0]
    assert not _evaluate_admission_predicate(statement.whereclause, "docker")
    assert _evaluate_admission_predicate(statement.whereclause, "gcpbatch")




async def test_incomplete_launch_keeps_a_stored_permanent_preparation_failure(
    preparation,
):
    """An incomplete row cannot turn a stored permanent refusal into a retry hold."""
    service, job, _, _, _, _ = preparation
    job.runner_image_error = "non-retryable signing refusal"
    with pytest.raises(RunnerPreparationFailed):
        await service._prepared_launch_runner(job, preparation[4])

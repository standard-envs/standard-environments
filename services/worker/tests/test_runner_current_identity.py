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
from ge_worker.service import HOLD_RETRY
from ge_worker.settings import WorkerSettings
from ge_worker.testing import select_runner_policy
from ge_worker.workflows.payloads import Phase

pytest_plugins = ["test_worker_runner_preparation"]


@pytest.mark.parametrize("change", ["contract", "repository", "authority", "provider"])
@pytest.mark.parametrize("wait", ["capacity", "studio_lane", "group_concurrency"])
@pytest.mark.parametrize("active_hold", [False, True])
async def test_stale_completed_identity_is_not_admitted(
    session, preparation, change, wait, active_hold
):
    """A deployment change preserves owned rows, attempts and hold deadlines."""
    _, _, runner, _, _, request = preparation
    service = make_service(session, FakeRunner(), WorkerSettings())
    service._services = replace(service._services, runners={"gcpbatch": runner})
    service._sessionmaker = async_sessionmaker(session.bind, expire_on_commit=False)
    old = (
        replace(
            request,
            **{
                change: {
                    "contract": "d" * 16,
                    "repository": "registry.test/old/runner",
                    "authority": "e" * 64,
                    "provider": "docker",
                }[change]
            },
        )
        if change != "provider"
        else None
    )
    row = await store.enqueue(session, harbor_job_config={}, environment="gcpbatch")
    row.workflow_run_id = "owner"
    row.wait_reason = wait
    row.runner_image_workflow_id = (
        old.workflow_id
        if old
        else request.workflow_id.replace("/gcpbatch/", "/oldprovider/")
    )
    row.runner_image_digest = request.repository + "@sha256:" + "c" * 64
    row.runner_image_run_id = "old-run"
    started = datetime.now(UTC) - timedelta(minutes=4)
    row.runner_image_started_at = started if active_hold else None
    row.attempts = 2
    await select_runner_policy(
        session, service.deployment, request, runner.runner_image_reference
    )
    await session.commit()
    assert await service.admit() == []
    await session.refresh(row)
    assert row.status is RunStatus.PENDING and row.attempts == 2
    assert row.wait_reason == "runner_image"
    assert row.runner_image_digest is None and row.runner_image_run_id is None
    assert row.runner_image_started_at == (started if active_hold else None)
    state = await service.job_state(row.job_id, "owner")
    assert state.phase is Phase.PREPARE
    await session.refresh(row)
    assert row.runner_image_started_at == (started if active_hold else None)
    assert row.attempts == 2


async def test_job_state_invalidates_completed_identity_without_dispatcher(
    session, preparation
):
    """A recovered workflow independently returns to PREPARE on authority rotation."""
    service, _, _, _, _, request = preparation
    service._sessionmaker = async_sessionmaker(session.bind, expire_on_commit=False)
    row = await store.enqueue(session, harbor_job_config={}, environment="gcpbatch")
    row.workflow_run_id = "owner"
    row.wait_reason = "capacity"
    row.runner_image_workflow_id = replace(request, authority="f" * 64).workflow_id
    row.runner_image_digest = request.repository + "@sha256:" + "c" * 64
    await session.commit()
    assert (await service.job_state(row.job_id, "owner")).phase is Phase.PREPARE
    await session.refresh(row)
    assert row.runner_image_digest is None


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


@pytest.mark.parametrize("resume", ["recover", "expire"])
@pytest.mark.parametrize("attempt", ["first", "last"])
@pytest.mark.parametrize("unavailable", [False, True])
async def test_restarted_initial_worker_launch_keeps_the_rows_digest(
    session, tmp_path, monkeypatch, unavailable, attempt, resume
):
    """Worker submission and GCP creation retain A after the tag becomes B."""
    repository = "us-east1-docker.pkg.dev/proj/ge/runner"
    reference = repository + ":main"
    first, second = (repository + "@sha256:" + char * 64 for char in ("a", "b"))
    h = Harness(tmp_path, batch_settings(runner_image=repository + ":main"))

    class Registry(FakeImages):
        """The mutable tag has moved while the old immutable image still exists."""

        async def fresh_digest_for(self, reference):
            """Probe existence independently of any cached tag answer."""
            if unavailable and reference == first:
                from ge_core.gcp_batch.registry import ImageResolveError

                raise ImageResolveError("registry unavailable")
            return await self.digest_for(reference)

    h.images = Registry("sha256:" + "b" * 64)
    request = RunnerImageRequest(
        "gcpbatch", repository, worker_runner_contract_digest(), "a" * 40, "c" * 64
    )
    monkeypatch.setattr(
        h.runner, "runner_image_request", lambda _: request, raising=False
    )
    spec = h.spec()
    row = await store.enqueue(
        session,
        harbor_job_config={**spec.harbor_job_config, "agents": [{"name": "nop"}]},
        environment="gcpbatch",
    )
    row.sandbox_project_id = spec.environment_kwargs["project_id"]
    row.sandbox_region = spec.environment_kwargs["region"]
    row.status = RunStatus.RUNNING
    charged_attempt = 1 if attempt == "first" else row.max_attempts
    row.attempts = charged_attempt
    row.workflow_run_id = "owner"
    row.runner_image_workflow_id = preparation_identity(
        request.workflow_id, h.runner.runner_image_reference
    )
    row.runner_image_digest = first
    await session.commit()
    service = make_service(session, FakeRunner(), WorkerSettings())
    service._services = replace(service._services, runners={"gcpbatch": h.runner})
    monkeypatch.setattr(service, "_capture_log_redaction_context", AsyncMock())
    monkeypatch.setattr(service, "_placement_observer", lambda *_: None)
    # The harness names an inert task reference without a stored bundle.
    monkeypatch.setattr(service, "_require_job_compose", AsyncMock())
    monkeypatch.setattr(service, "_task_secret_names", AsyncMock(return_value=set()))
    await select_runner_policy(session, service.deployment, request, reference)
    await service.claim_and_launch(session, claimed_job=row, run_id="owner")
    if unavailable:
        await session.commit()
        await session.refresh(row)
        assert row.external_ref is None
        assert not h.batch.requests
        assert row.last_error and "prepared launch image unavailable" in row.last_error
        assert row.status is RunStatus.PENDING
        assert row.wait_reason == "runner_image"
        assert row.workflow_run_id == "owner"
        assert row.attempts == charged_attempt - 1
        assert row.runner_image_digest == first
        assert row.runner_image_workflow_id == preparation_identity(
            request.workflow_id, reference
        )
        held_at = row.runner_image_started_at
        assert held_at is not None
        assert await service._prepare_runner_image(session, row) == HOLD_RETRY
        assert row.attempts == charged_attempt - 1
        assert row.runner_image_started_at == held_at
        if resume == "expire":
            row.runner_image_started_at = held_at - timedelta(minutes=46)
            assert await service._check_runner_image(session, row) is None
            assert row.status is RunStatus.FAILED
            assert row.failure_reason == "runner_image_preparation_failed"
            assert row.failure_retryable is False
            assert row.last_error == (
                "runner image inspection exceeded 45 minutes: "
                "gcpbatch_probe_failed: ImageResolveError: registry unavailable"
            )
            assert row.attempts == charged_attempt - 1
            assert row.runner_image_digest == first
            assert not h.batch.requests
            return
        assert await service._prepare_runner_image(session, row) == HOLD_RETRY
        # Each look probes the exact image afresh: no verdict outlives the look.
        unavailable = False
        assert await service._prepare_runner_image(session, row) is None
        assert row.runner_image_started_at is None
        assert row.runner_image_digest == first
        assert row.attempts == charged_attempt - 1
        assert row.wait_reason is None
        assert h.runner.runner_image_reference == reference
        return
    assert row.external_ref and row.status is RunStatus.RUNNING
    await service.poll(session, row)
    assert [item.image for item in h.batch.requests] == [first]
    assert h.runner.runner_image_reference == reference
    reasons, inspected = await h.runner.inspect_runner_image()
    assert reasons == [] and inspected == second


async def test_held_launch_does_not_reset_outage_clock_from_older_verdict(
    session, tmp_path, monkeypatch
):
    """A stored verdict cannot restart a failed launch's inspection deadline."""
    repository = "us-east1-docker.pkg.dev/proj/ge/runner"
    digest = repository + "@sha256:" + "a" * 64
    h = Harness(tmp_path, batch_settings(runner_image=repository + ":main"))

    class UnavailableRegistry(FakeImages):
        """Fail the immutable lookup made by the actual launch and its retries."""

        async def fresh_digest_for(self, reference):
            """Report an unavailable registry for the stored digest."""
            from ge_core.gcp_batch.registry import ImageResolveError

            if reference == digest:
                raise ImageResolveError("registry unavailable")
            return await self.digest_for(reference)

    h.images = UnavailableRegistry("sha256:" + "a" * 64)
    request = RunnerImageRequest(
        "gcpbatch", repository, worker_runner_contract_digest(), "a" * 40, "c" * 64
    )
    monkeypatch.setattr(
        h.runner, "runner_image_request", lambda _: request, raising=False
    )
    spec = h.spec()
    row = await store.enqueue(
        session,
        harbor_job_config={**spec.harbor_job_config, "agents": [{"name": "nop"}]},
        environment="gcpbatch",
    )
    row.sandbox_project_id = spec.environment_kwargs["project_id"]
    row.sandbox_region = spec.environment_kwargs["region"]
    row.status = RunStatus.RUNNING
    row.attempts = 1
    row.workflow_run_id = "owner"
    row.runner_image_workflow_id = preparation_identity(
        request.workflow_id, h.runner.runner_image_reference
    )
    row.runner_image_digest = digest
    row.runner_image_run_id = "retained-run"
    service = make_service(session, FakeRunner(), WorkerSettings())
    service._services = replace(service._services, runners={"gcpbatch": h.runner})
    service._sessionmaker = async_sessionmaker(session.bind, expire_on_commit=False)
    monkeypatch.setattr(service, "_capture_log_redaction_context", AsyncMock())
    monkeypatch.setattr(service, "_placement_observer", lambda *_: None)
    monkeypatch.setattr(service, "_require_job_compose", AsyncMock())
    monkeypatch.setattr(service, "_task_secret_names", AsyncMock(return_value=set()))
    session.add(
        PreparationBuild(
            deployment=service.deployment,
            workflow_id=request.workflow_id,
            kind="runner_image",
            environment="gcpbatch",
            state="ready",
            digest=digest,
            run_id="retained-run",
        )
    )
    await select_runner_policy(
        session, service.deployment, request, h.runner.runner_image_reference
    )
    await session.commit()
    await service.claim_and_launch(session, claimed_job=row, run_id="owner")
    await session.commit()
    await session.refresh(row)
    assert row.status is RunStatus.PENDING and row.runner_image_started_at is not None
    assert row.runner_image_digest == digest and not h.batch.requests
    started = row.runner_image_started_at
    job_id = row.job_id
    await session.commit()
    assert await service.prepare_wait(job_id, "owner") is True
    assert await service.prepare_wait(job_id, "owner") is True
    await session.refresh(row)
    assert row.runner_image_started_at == started
    assert row.runner_image_digest == digest and row.wait_reason == "runner_image"
    row.runner_image_started_at = started - timedelta(minutes=46)
    row.runner_image_retry_at = datetime.now(UTC) - timedelta(seconds=1)
    row.due_at = row.runner_image_retry_at
    await session.commit()
    assert await service.prepare_wait(job_id, "owner") is False
    await session.refresh(row)
    assert row.status is RunStatus.FAILED
    assert row.failure_reason == "runner_image_preparation_failed"
    assert "inspection exceeded 45 minutes" in row.last_error
    assert not h.batch.requests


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
    """Permanent launch refusals retain failure classification at the fresh gate."""
    service, job, runner, _, _, request = preparation
    job.runner_image_digest = request.repository + "@sha256:" + "c" * 64
    job.runner_image_started_at = None
    runner._probe_mock.side_effect = None
    runner._probe_mock.return_value = reason
    with pytest.raises(
        RunnerPreparationFailed, match="prepared launch image unavailable"
    ):
        await service._prepared_launch_runner(job, preparation[4])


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


@pytest.mark.parametrize(
    "change", ["contract", "repository", "authority", "provider", "missing_digest"]
)
@pytest.mark.parametrize("active_hold", [False, True])
@pytest.mark.parametrize("attempt", ["first", "last"])
async def test_late_launch_identity_change_returns_to_owned_preparation(
    session, monkeypatch, change, active_hold, attempt
):
    """A deployment race restores the claimed attempt and its original hold clock."""
    request = RunnerImageRequest(
        "gcpbatch", "registry.test/ge/runner", "a" * 16, "b" * 40, "c" * 64
    )
    old = (
        replace(
            request,
            **{
                change: {
                    "contract": "d" * 16,
                    "repository": "registry.test/old/runner",
                    "authority": "e" * 64,
                }[change]
            },
        )
        if change not in ("missing_digest", "provider")
        else request
    )
    digest = request.repository + "@sha256:" + "a" * 64

    class CurrentRunner(FakeRunner):
        """Expose the currently served identity through the real capability boundary."""

        def runner_image_request(self, provider):
            """Return this deployment's frozen request without starting a build."""
            assert provider == "gcpbatch"
            return request

        async def inspect_runner_image(self, reference=None):
            """Refuse to use a completion captured under the previous identity."""
            assert reference is None or reference == digest
            return [], reference or digest

    runner = CurrentRunner()
    reference = runner.runner_image_reference
    service = make_service(session, runner, WorkerSettings())
    service._services = replace(service._services, runners={"gcpbatch": runner})
    monkeypatch.setattr(service, "_capture_log_redaction_context", AsyncMock())
    monkeypatch.setattr(service, "_placement_observer", lambda *_: None)
    row = await store.enqueue(
        session, harbor_job_config={"agents": [{"name": "nop"}]}, environment="gcpbatch"
    )
    row.status = RunStatus.RUNNING
    row.workflow_run_id = "owner"
    charged_attempt = 1 if attempt == "first" else row.max_attempts
    row.attempts = charged_attempt
    row.runner_image_workflow_id = (
        request.workflow_id.replace("/gcpbatch/", "/oldprovider/")
        if change == "provider"
        else old.workflow_id
    )
    row.runner_image_run_id = "old-run"
    row.runner_image_error = "obsolete failure" if change != "missing_digest" else None
    row.runner_image_digest = (
        None if change == "missing_digest" else old.repository + "@sha256:" + "f" * 64
    )
    held_at = datetime.now(UTC) - timedelta(minutes=4) if active_hold else None
    row.runner_image_started_at = held_at
    await select_runner_policy(session, service.deployment, request, reference)
    await session.commit()

    await service.claim_and_launch(session, claimed_job=row, run_id="owner")
    await session.commit()
    await session.refresh(row)
    assert row.status is RunStatus.PENDING
    assert row.wait_reason == "runner_image"
    assert row.workflow_run_id == "owner"
    assert row.attempts == charged_attempt - 1
    assert row.runner_image_workflow_id == preparation_identity(
        request.workflow_id, reference
    )
    assert row.runner_image_digest is None
    assert row.runner_image_error is None
    if change != "missing_digest":
        assert row.runner_image_run_id is None
    assert (
        row.runner_image_started_at == held_at
        if active_hold
        else row.runner_image_started_at is not None
    )
    assert row.external_ref is None and not runner.submissions

    assert await service._prepare_runner_image(session, row) is None
    assert row.runner_image_workflow_id == preparation_identity(
        request.workflow_id, reference
    )
    assert row.runner_image_digest == digest
    assert row.runner_image_run_id is None
    assert row.runner_image_started_at is None
    assert row.wait_reason is None
    assert row.attempts == charged_attempt - 1
    assert not runner.submissions


async def test_incomplete_launch_keeps_a_stored_permanent_preparation_failure(
    preparation,
):
    """An incomplete row cannot turn a stored permanent refusal into a retry hold."""
    service, job, _, _, _, _ = preparation
    job.runner_image_error = "non-retryable signing refusal"
    with pytest.raises(RunnerPreparationFailed):
        await service._prepared_launch_runner(job, preparation[4])

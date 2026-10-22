"""Preparation faults retain holds, exact workflow identity and bounded failure."""

from contextlib import asynccontextmanager
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from temporalio.client import WorkflowFailureError
from temporalio.exceptions import (
    ActivityError,
    ApplicationError,
    TimeoutType,
)
from temporalio.exceptions import (
    TimeoutError as TemporalTimeoutError,
)

from ge_api.services.temporal_control import StartedImages
from ge_core.adapters.gcp_batch_runner import GcpBatchRunner
from ge_core.ports.runner import RunStatus
from ge_core.runner_build_admission import (
    issue_build_admission as real_issue_build_admission,
)
from ge_core.runner_images import RunnerImageRequest, RunnerPreparationFailed
from ge_worker.runner_policy import preparation_identity
from ge_worker.service import JobService


@pytest.fixture
def preparation(monkeypatch):
    """Use the real worker preparation routine with controlled external probes."""
    request = RunnerImageRequest(
        "gcpbatch", "registry.test/ge/runner", "a" * 16, "b" * 40
    )
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from ge_core.runner_build_admission import authorize_request

    key = Ed25519PrivateKey.generate()
    expiry = int(datetime.now(UTC).timestamp()) + 3600
    request = authorize_request(request, key, expires_at=expiry)
    monkeypatch.setattr(
        "ge_core.runner_build_admission.issue_build_admission",
        lambda r: authorize_request(r, key, expires_at=expiry),
    )
    digest = request.repository + "@sha256:" + "c" * 64
    job = SimpleNamespace(
        job_id=uuid4(),
        cancel_requested_at=None,
        terminal_status=None,
        environment="gcpbatch",
        wait_reason="runner_image",
        last_error=None,
        runner_image_workflow_id=preparation_identity(
            request.workflow_id, request.repository + ":main"
        ),
        runner_image_run_id="exact",
        runner_image_started_at=datetime.now(UTC),
        runner_image_digest=None,
        runner_image_error=None,
        status=RunStatus.PENDING,
        workflow_run_id="owning-job-workflow",
    )
    runner: Any = GcpBatchRunner.__new__(GcpBatchRunner)
    runner._settings = SimpleNamespace(runner_image=request.repository + ":main")
    runner._probe_mock = AsyncMock(
        side_effect=["runner_image_behind_contract: old", None]
    )
    runner._prepared_runner_image = None
    runner._publication_verifier = None
    runner._contract_reason_cache = None
    runner._contract_reason_generation = 0
    runner._launch_runner_image = ContextVar("test_verified_image", default=None)

    async def captured_probe(self, *, refresh):
        """Capture metadata on the actual adapter receiving this fresh probe."""
        reason = await self._probe_mock(refresh=refresh)
        if reason is None:
            self._launch_runner_image.set(self._prepared_runner_image or digest)
        return reason

    monkeypatch.setattr(GcpBatchRunner, "contract_reason", captured_probe)
    client = SimpleNamespace(
        start_runner_image=AsyncMock(
            return_value=StartedImages(request.workflow_id, "new-run")
        ),
        runner_image_result=AsyncMock(return_value=digest),
    )
    service: Any = JobService.__new__(JobService)
    service._preview_outputs = {}
    service._control_lease = None
    service._services = SimpleNamespace(
        settings=SimpleNamespace(deployment="test"), runners={"gcpbatch": runner}
    )
    policy = SimpleNamespace(
        preparation_identity=preparation_identity(
            request.workflow_id, runner.runner_image_reference
        ),
        request_workflow_id=request.workflow_id,
        configured_reference=runner.runner_image_reference,
    )
    monkeypatch.setattr(
        service, "_selected_runner_policy", AsyncMock(return_value=policy)
    )
    monkeypatch.setattr(service, "_runner_for", lambda _, **kwargs: runner)
    monkeypatch.setattr(service, "_runner_images_client", lambda: client)
    monkeypatch.setattr(
        GcpBatchRunner, "runner_image_request", lambda *_: request, raising=False
    )
    monkeypatch.setattr(
        "ge_worker.service.build_request", lambda *_: request, raising=False
    )
    monkeypatch.setattr(service, "_relock_owned", AsyncMock(return_value=job))
    session = SimpleNamespace(flush=AsyncMock(), commit=AsyncMock())
    return service, job, runner, client, session, request


@pytest.mark.parametrize(
    "fault", ["failed", "deadline", "foreign", "malformed", "incompatible", "stored"]
)
async def test_permanent_preparation_faults_fail_pending_without_admission(
    preparation, monkeypatch, fault
):
    """Definitive preparation failure keeps its cause and cannot consume an attempt."""
    service, job, runner, client, session, request = preparation
    if fault == "failed":
        client.runner_image_result.side_effect = WorkflowFailureError(
            cause=ApplicationError("build refused")
        )
    elif fault == "deadline":
        job.runner_image_started_at -= timedelta(minutes=46)
    elif fault == "foreign":
        client.runner_image_result.return_value = (
            "registry.test/ge/other@sha256:" + "c" * 64
        )
    elif fault == "malformed":
        client.runner_image_result.return_value = request.repository + ":latest"
    elif fault == "incompatible":
        runner._probe_mock.side_effect = ["runner_image_behind_contract: old"] * 2
    else:
        job.runner_image_error = "previous exact run failed"

    async def fail_pending(_, row, **failure):
        """Capture the failure passed to the existing durable pending transition."""
        row.status = RunStatus.FAILED
        row.last_error = failure["error"]
        assert failure["failure_reason"] == "runner_image_preparation_failed"
        assert failure["failure_retryable"] is False

    monkeypatch.setattr("ge_worker.service.store.fail_pending", fail_pending)
    assert await service._check_runner_image(session, job) is None
    assert job.status is RunStatus.FAILED
    assert job.last_error
    if fault == "failed":
        assert job.runner_image_error and "build refused" in job.runner_image_error


@pytest.mark.parametrize("fault", ["temporal", "probe", "post_adopt_probe"])
async def test_transient_preparation_faults_hold_the_same_run(preparation, fault):
    """Transport faults retain the exact run and never imply registry absence."""
    service, job, runner, client, session, _ = preparation
    if fault == "temporal":
        client.runner_image_result.side_effect = ConnectionError("unavailable")
    elif fault == "probe":
        runner._probe_mock.side_effect = None
        runner._probe_mock.return_value = "gcpbatch_probe_failed: registry unavailable"
    else:
        runner._probe_mock.side_effect = [
            "runner_image_behind_contract: old",
            "gcpbatch_probe_failed: registry unavailable",
        ]
    assert await service._prepare_runner_image(session, job) == 10
    assert job.wait_reason == "runner_image"
    assert job.status is RunStatus.PENDING
    assert job.runner_image_run_id == "exact"
    client.start_runner_image.assert_not_awaited()
    if fault == "probe":
        client.runner_image_result.assert_not_awaited()


async def test_a_different_toolchain_starts_a_new_exact_run(preparation):
    """A changed workflow identity discards only the superseded preparation state."""
    service, job, runner, client, session, request = preparation
    job.runner_image_workflow_id = "other-contract"
    job.runner_image_error = "old failure"
    assert await service._prepare_runner_image(session, job) == 10
    client.runner_image_result.assert_not_awaited()
    assert await service._prepare_runner_image(session, job) is None
    assert job.runner_image_workflow_id == preparation_identity(
        request.workflow_id, runner.runner_image_reference
    )
    assert job.runner_image_run_id == "new-run"
    assert job.runner_image_error is None
    client.start_runner_image.assert_awaited_once_with(request)


async def test_configuration_refusal_cannot_request_a_build(preparation):
    """Unrelated configuration failures preserve the ordinary refusal."""
    service, job, runner, client, session, _ = preparation
    runner._probe_mock.side_effect = None
    runner._probe_mock.return_value = "missing service account"
    with pytest.raises(ValueError, match="missing service account"):
        await service._prepare_runner_image(session, job)
    client.start_runner_image.assert_not_awaited()


async def test_probe_wait_has_a_finite_deadline(preparation):
    """A registry outage cannot hold a job forever before starting a workflow."""
    service, job, runner, _, session, _ = preparation
    job.runner_image_started_at -= timedelta(minutes=46)
    runner._probe_mock.side_effect = None
    runner._probe_mock.return_value = "gcpbatch_probe_failed: unavailable"
    with pytest.raises(RunnerPreparationFailed) as failed:
        await service._prepare_runner_image(session, job)
    assert str(failed.value) == (
        "runner image inspection exceeded 45 minutes: "
        "gcpbatch_probe_failed: unavailable"
    )


async def test_probe_deadline_scrubs_the_reason_it_reports(preparation):
    """A credential in a probe failure never reaches the job's visible error."""
    service, job, runner, _, session, _ = preparation
    job.runner_image_started_at -= timedelta(minutes=46)
    secret = "sk-proj-" + "A1b2C3d4E5f6G7h8" * 4
    runner._probe_mock.side_effect = None
    runner._probe_mock.return_value = f"gcpbatch_probe_failed: token {secret}"
    with pytest.raises(RunnerPreparationFailed) as failed:
        await service._prepare_runner_image(session, job)
    assert "inspection exceeded 45 minutes" in str(failed.value)
    assert secret not in str(failed.value)


@pytest.mark.parametrize(
    "wait_reason", ["capacity", "studio_lane", "group_concurrency"]
)
async def test_admissible_vm_waits_are_prepared_before_readmission(
    preparation, monkeypatch, wait_reason
):
    """Rows queued before deployment must enter preparation before admission."""
    service, job, _, _, session, _ = preparation
    job.wait_reason = wait_reason
    session.commit = AsyncMock()

    @asynccontextmanager
    async def owned_session(*_):
        """Provide the existing owned row without unrelated database work."""
        yield session

    monkeypatch.setattr(service, "_owned_session", owned_session)
    monkeypatch.setattr(service, "_relock_owned", AsyncMock(return_value=job))
    check = AsyncMock(return_value=10)
    monkeypatch.setattr(service, "_check_runner_image", check)
    await service.mark_waiting(uuid4(), "exact")
    check.assert_awaited_once_with(session, job)
    assert job.wait_reason == "runner_image"


@pytest.mark.parametrize("cancel_fault", [False, True])
async def test_permanent_phase_configuration_failure_cancels_and_terminalizes(
    preparation, monkeypatch, cancel_fault
):
    """A deterministic preparation refusal cannot leave a running row polling."""
    from ge_core.ports.runner import RunHandle
    from ge_core.runner_images import prepare_before_launch
    from ge_worker.service import PollOutcome

    service, job, _, _, session, _ = preparation
    job.job_id = uuid4()
    job.status = RunStatus.RUNNING
    job.cancel_requested_at = None
    job.terminal_status = None
    job.external_ref = "live-agent"
    job.output_dir = None
    monkeypatch.setattr(
        service,
        "_prepare_runner_image",
        AsyncMock(side_effect=ValueError("invalid repository")),
    )

    async def at_phase_boundary(*_, session=None):
        """Exercise the real callback installed around runner observation."""
        await prepare_before_launch()

    monkeypatch.setattr(service, "_runner_status", at_phase_boundary)
    cancel = AsyncMock(
        return_value=RunHandle(job_id=job.job_id, status=RunStatus.CANCELLED)
    )
    finish = AsyncMock(
        return_value=PollOutcome(job_id=job.job_id, status=RunStatus.FAILED)
    )
    monkeypatch.setattr(service, "_runner_cancel", cancel)
    monkeypatch.setattr(service, "_claim_and_finish_observed_terminal", finish)
    if cancel_fault:
        cancel.side_effect = RuntimeError("provider transport unavailable")
        waiting = await service.poll(session, job)
        assert waiting.status is RunStatus.RUNNING
        assert waiting.error == "invalid repository"
        assert job.last_error == "invalid repository"
        finish.assert_not_awaited()
        cancel.side_effect = None
        cancel.reset_mock()
    outcome = await service.poll(session, job)
    assert outcome.status is RunStatus.FAILED
    cancel.assert_awaited_once()
    assert finish.await_args is not None
    terminal = finish.await_args.args[3]
    assert terminal.failure_reason == "runner_image_preparation_failed"
    assert terminal.failure_retryable is False
    assert terminal.error == "invalid repository"


@pytest.mark.parametrize("completed", ["already_compatible", "built"])
async def test_completed_preparation_starts_a_fresh_boundary_deadline(
    preparation, completed
):
    """A later phase cannot inherit an expired hold or a stored failure."""
    service, job, runner, _, session, _ = preparation
    if completed == "already_compatible":
        job.runner_image_started_at -= timedelta(minutes=46)
        job.runner_image_workflow_id = "previous-toolchain"
        job.runner_image_error = "obsolete failure"
        runner._probe_mock.side_effect = None
        runner._probe_mock.return_value = None
    assert await service._prepare_runner_image(session, job) is None
    assert job.runner_image_started_at is None
    assert job.runner_image_error is None
    runner._probe_mock.side_effect = None
    runner._probe_mock.return_value = "gcpbatch_probe_failed: registry unavailable"
    service._runner_probe_verdicts.clear()
    assert await service._prepare_runner_image(session, job) == 10
    assert job.runner_image_started_at is not None
    assert job.runner_image_started_at > datetime.now(UTC) - timedelta(seconds=5)


async def test_preparation_failure_survives_asynchronous_provider_cancellation(
    preparation, monkeypatch
):
    """The poll confirming shutdown retains the cause recorded before cancellation."""
    from ge_core.ports.runner import RunHandle
    from ge_core.runner_images import prepare_before_launch
    from ge_worker.service import PollOutcome

    service, job, _, _, session, _ = preparation
    job.job_id = uuid4()
    job.status = RunStatus.RUNNING
    job.cancel_requested_at = None
    job.terminal_status = None
    job.external_ref = "live-agent"
    job.output_dir = None
    monkeypatch.setattr(
        service,
        "_prepare_runner_image",
        AsyncMock(side_effect=RunnerPreparationFailed("build failed")),
    )

    async def boundary(*_, session=None):
        """The first poll reaches the failed launch boundary."""
        await prepare_before_launch()

    monkeypatch.setattr(service, "_runner_status", boundary)
    monkeypatch.setattr(
        service,
        "_runner_cancel",
        AsyncMock(return_value=RunHandle(job_id=job.job_id, status=RunStatus.RUNNING)),
    )
    finish = AsyncMock(
        return_value=PollOutcome(job_id=job.job_id, status=RunStatus.FAILED)
    )
    monkeypatch.setattr(service, "_claim_and_finish_observed_terminal", finish)
    assert (await service.poll(session, job)).status is RunStatus.RUNNING
    monkeypatch.setattr(
        service,
        "_runner_status",
        AsyncMock(
            return_value=RunHandle(job_id=job.job_id, status=RunStatus.CANCELLED)
        ),
    )
    await service.poll(session, job)
    assert finish.await_args is not None
    stopped = finish.await_args.args[-1]
    assert stopped.status is RunStatus.FAILED
    assert stopped.failure_reason == "runner_image_preparation_failed"
    assert stopped.failure_retryable is False
    assert stopped.error == "build failed"


@pytest.mark.parametrize("path", ["public_key", "probe_configuration"])
async def test_publication_key_faults_wait_but_probe_refusals_fail(
    preparation, monkeypatch, path
):
    """Typed local key faults wait; permanent probe refusals still fail."""
    from ge_core.runner_publications import RunnerPublicationConfigurationError

    service, job, runner, client, session, _ = preparation
    if path == "public_key":

        def missing_key(*_):
            """The worker cannot freeze an unauthenticated build authority."""
            raise RunnerPublicationConfigurationError(
                "runner publication configuration: PUBLIC_KEY_FILE is unset"
            )

        monkeypatch.setattr(GcpBatchRunner, "runner_image_request", missing_key)
    else:
        runner._probe_mock.side_effect = None
        runner._probe_mock.return_value = (
            "runner_publication_configuration: PUBLIC_KEY_FILE is unset"
        )

    async def fail_pending(_, row, **failure):
        """The existing transition preserves a permanent configuration cause."""
        row.status = RunStatus.FAILED
        row.last_error = failure["error"]
        assert failure["failure_reason"] == "runner_image_preparation_failed"
        assert failure["failure_retryable"] is False

    failure = AsyncMock(side_effect=fail_pending)
    monkeypatch.setattr("ge_worker.service.store.fail_pending", failure)
    if path == "public_key":
        started = job.runner_image_started_at
        assert await service._check_runner_image(session, job) == 10
        assert job.status is RunStatus.PENDING
        assert job.runner_image_run_id == "exact"
        assert job.runner_image_started_at == started
        assert (
            job.last_error
            == "Preparing runner image: waiting for selected worker policy"
        )
        failure.assert_not_awaited()
    else:
        assert await service._check_runner_image(session, job) is None
        assert job.status is RunStatus.FAILED
        assert "PUBLIC_KEY_FILE" in job.last_error
        failure.assert_awaited_once()
    client.start_runner_image.assert_not_awaited()
    client.runner_image_result.assert_not_awaited()


@pytest.fixture
def preparation_clock(monkeypatch):
    """Control preparation time without depending on wall-clock sleeps."""
    now = [datetime(2026, 10, 1, 12, tzinfo=UTC)]

    class PreparationClock(datetime):
        """Expose the current test timestamp to the preparation routine."""

        @classmethod
        def now(cls, tz=None):
            """Return the controlled timestamp in the requested timezone."""
            return (
                now[0].astimezone(tz) if tz is not None else now[0].replace(tzinfo=None)
            )

    monkeypatch.setattr("ge_worker.service.datetime", PreparationClock)
    return now


async def test_registry_hold_preserves_verified_digest_exact_run_and_deadline(
    preparation, preparation_clock
):
    """A later transport hold retains verified identity without extending its wait."""
    service, job, runner, client, session, request = preparation
    assert await service._prepare_runner_image(session, job) is None
    digest = job.runner_image_digest
    client.runner_image_result.reset_mock()
    runner._probe_mock.side_effect = None
    runner._probe_mock.return_value = "gcpbatch_probe_failed: registry unavailable"
    held_at = preparation_clock[0]
    service._runner_probe_verdicts.clear()
    assert await service._prepare_runner_image(session, job) == 10
    assert job.runner_image_started_at == held_at
    assert job.runner_image_workflow_id == preparation_identity(
        request.workflow_id, runner.runner_image_reference
    )
    assert job.runner_image_run_id == "exact"
    assert job.runner_image_digest == digest
    preparation_clock[0] += timedelta(minutes=5)
    assert await service._prepare_runner_image(session, job) == 10
    assert job.runner_image_started_at == held_at
    client.start_runner_image.assert_not_awaited()
    client.runner_image_result.assert_not_awaited()
    runner._probe_mock.return_value = None
    service._runner_probe_verdicts.clear()
    assert await service._prepare_runner_image(session, job) is None
    assert job.runner_image_digest == digest
    assert job.runner_image_started_at is None
    assert job.runner_image_run_id == "exact"
    client.start_runner_image.assert_not_awaited()
    client.runner_image_result.assert_not_awaited()


@pytest.mark.parametrize("identity", ["completed", "unassigned", "different_contract"])
async def test_expired_registry_hold_cannot_reset_when_a_build_becomes_possible(
    preparation, preparation_clock, identity
):
    """Changing or assigning a workflow cannot revive an expired preparation hold."""
    service, job, runner, client, session, request = preparation
    held_at = preparation_clock[0] - timedelta(minutes=46)
    job.runner_image_started_at = held_at
    job.runner_image_workflow_id = {
        "completed": preparation_identity(
            request.workflow_id, runner.runner_image_reference
        ),
        "unassigned": None,
        "different_contract": "old-contract",
    }[identity]
    job.runner_image_run_id = "exact" if identity == "completed" else None
    runner._probe_mock.side_effect = None
    runner._probe_mock.return_value = "runner_image_missing: deleted"
    with pytest.raises(RunnerPreparationFailed, match="preparation exceeded"):
        await service._prepare_runner_image(session, job)
    assert job.runner_image_started_at == held_at
    client.start_runner_image.assert_not_awaited()
    client.runner_image_result.assert_not_awaited()


async def test_active_exact_run_preserves_identity_and_deadline_across_probes(
    preparation, preparation_clock
):
    """Transient probe and workflow faults retain the active run and bounded hold."""
    service, job, runner, client, session, request = preparation
    held_at = preparation_clock[0] - timedelta(minutes=5)
    job.runner_image_started_at = held_at
    runner._probe_mock.side_effect = None
    runner._probe_mock.return_value = "gcpbatch_probe_failed: registry unavailable"
    for _ in range(2):
        assert await service._prepare_runner_image(session, job) == 10
        assert job.runner_image_started_at == held_at
        assert job.runner_image_workflow_id == preparation_identity(
            request.workflow_id, runner.runner_image_reference
        )
        assert job.runner_image_run_id == "exact"
        preparation_clock[0] += timedelta(minutes=1)
    runner._probe_mock.return_value = "runner_image_missing: deleted"
    service._runner_probe_verdicts.clear()
    client.runner_image_result.side_effect = ConnectionError("Temporal unavailable")
    assert await service._prepare_runner_image(session, job) == 10
    assert job.runner_image_started_at == held_at
    assert job.runner_image_run_id == "exact"
    client.start_runner_image.assert_not_awaited()
    client.runner_image_result.assert_awaited_once_with(request.workflow_id, "exact")


@pytest.fixture
def publication_visibility(preparation, preparation_clock, monkeypatch, request):
    """Use the GCP adapter while a completed publication becomes visible."""
    service, job, runner, client, session, image_request = preparation
    provider = request.param
    image_request = RunnerImageRequest(
        provider,
        image_request.repository,
        image_request.contract,
        image_request.source_commit,
    )
    from ge_core.runner_build_admission import issue_build_admission

    image_request = issue_build_admission(image_request)
    monkeypatch.setattr("ge_worker.service.build_request", lambda *_: image_request)
    job.environment = provider
    job.runner_image_workflow_id = preparation_identity(
        image_request.workflow_id, runner.runner_image_reference
    )
    job.runner_image_started_at = preparation_clock[0]
    digest = client.runner_image_result.return_value

    def set_reasons(after):
        """Start the next scheduled look after clearing the shared probe verdict."""
        getattr(service, "_runner_probe_verdicts", {}).clear()
        before = "runner_image_behind_contract: old"
        runner._probe_mock.side_effect = [before, after[0] if after else None]

    return service, job, client, session, image_request, digest, set_reasons


@pytest.mark.parametrize("publication_visibility", ["gcpbatch"], indirect=True)
async def test_late_joiner_retries_execution_timeout_with_its_original_budget(
    publication_visibility, preparation_clock
):
    """An older shared execution may expire before this job's preparation budget."""
    service, job, client, session, request, digest, set_reasons = publication_visibility
    held_at = preparation_clock[0] - timedelta(minutes=5)
    job.runner_image_started_at = held_at
    job.phase = "grading"
    client.runner_image_result.side_effect = [
        WorkflowFailureError(
            cause=TemporalTimeoutError(
                "Workflow timed out",
                type=TimeoutType.START_TO_CLOSE,
                last_heartbeat_details=[],
            )
        ),
        None,
        digest,
    ]
    set_reasons([])
    assert await service._prepare_runner_image(session, job) == 10
    assert job.runner_image_run_id is None
    assert job.runner_image_started_at == held_at
    assert job.runner_image_workflow_id == preparation_identity(
        request.workflow_id, request.repository + ":main"
    )
    assert job.runner_image_error is None
    assert job.status is RunStatus.PENDING
    assert job.phase == "grading"
    client.start_runner_image.assert_not_awaited()

    preparation_clock[0] += timedelta(minutes=1)
    set_reasons([])
    assert await service._prepare_runner_image(session, job) == 10
    assert job.runner_image_run_id == "new-run"
    assert job.runner_image_started_at == held_at
    client.start_runner_image.assert_awaited_once_with(request)
    client.runner_image_result.assert_awaited_with(request.workflow_id, "exact")

    set_reasons([])
    assert await service._prepare_runner_image(session, job) == 10
    client.runner_image_result.assert_awaited_with(request.workflow_id, "new-run")

    set_reasons([])
    assert await service._prepare_runner_image(session, job) is None
    assert job.runner_image_digest == digest
    assert job.phase == "grading"
    assert job.status is RunStatus.PENDING
    client.start_runner_image.assert_awaited_once_with(request)


@pytest.mark.parametrize("publication_visibility", ["gcpbatch"], indirect=True)
async def test_execution_timeout_cannot_restart_after_the_job_budget_expires(
    publication_visibility, preparation_clock
):
    """A timeout fetched across the deadline cannot return another preparation hold."""
    service, job, client, session, _, _, set_reasons = publication_visibility
    held_at = preparation_clock[0] - timedelta(minutes=44)
    job.runner_image_started_at = held_at

    async def expired_result(*_):
        """Model the workflow timing out while its exact result is fetched."""
        preparation_clock[0] += timedelta(minutes=1)
        raise WorkflowFailureError(
            cause=TemporalTimeoutError(
                "Workflow timed out",
                type=TimeoutType.START_TO_CLOSE,
                last_heartbeat_details=[],
            )
        )

    client.runner_image_result.side_effect = expired_result
    set_reasons([])
    with pytest.raises(RunnerPreparationFailed) as failed:
        await service._prepare_runner_image(session, job)
    assert str(failed.value) == (
        "runner image preparation exceeded 45 minutes: "
        "runner_image_behind_contract: old"
    )
    assert job.runner_image_started_at == held_at
    assert job.runner_image_run_id == "exact"
    client.start_runner_image.assert_not_awaited()


@pytest.mark.parametrize("publication_visibility", ["gcpbatch"], indirect=True)
@pytest.mark.parametrize("failure", ["application", "activity_timeout"])
async def test_non_execution_failures_cannot_restart_a_shared_build(
    publication_visibility, preparation_clock, failure
):
    """Security refusals and exhausted activity retries retain their terminal cause."""
    service, job, client, session, _, _, set_reasons = publication_visibility
    held_at = preparation_clock[0] - timedelta(minutes=5)
    job.runner_image_started_at = held_at
    cause: ApplicationError | ActivityError = ApplicationError(
        "build refused", non_retryable=True
    )
    if failure == "activity_timeout":
        cause = ActivityError(
            "Activity timed out",
            scheduled_event_id=1,
            started_event_id=2,
            identity="builder",
            activity_type="prepare_runner_image",
            activity_id="build",
            retry_state=None,
        )
        cause.__cause__ = TemporalTimeoutError(
            "Activity timed out",
            type=TimeoutType.START_TO_CLOSE,
            last_heartbeat_details=[],
        )
    client.runner_image_result.side_effect = WorkflowFailureError(cause=cause)
    set_reasons([])
    with pytest.raises(RunnerPreparationFailed, match="preparation failed"):
        await service._prepare_runner_image(session, job)
    assert job.runner_image_error is not None
    assert job.runner_image_run_id == "exact"
    assert job.runner_image_started_at == held_at
    client.start_runner_image.assert_not_awaited()
    stored_error = job.runner_image_error
    set_reasons([])
    with pytest.raises(RunnerPreparationFailed, match="preparation failed"):
        await service._prepare_runner_image(session, job)
    assert job.runner_image_error == stored_error
    assert client.runner_image_result.await_count == 1
    client.start_runner_image.assert_not_awaited()


@pytest.mark.parametrize("publication_visibility", ["gcpbatch"], indirect=True)
async def test_completed_publication_visibility_retains_active_hold_until_ready(
    publication_visibility, preparation_clock
):
    """Visibility lag preserves the exact completed run and original deadline."""
    service, job, client, session, request, digest, set_reasons = publication_visibility
    held_at = job.runner_image_started_at
    for _ in range(3):
        set_reasons([f"runner_image_missing: {digest}"])
        assert await service._prepare_runner_image(session, job) == 10
        assert job.status is RunStatus.PENDING
        assert job.wait_reason == "runner_image"
        assert job.runner_image_started_at == held_at
        assert job.runner_image_workflow_id == preparation_identity(
            request.workflow_id, request.repository + ":main"
        )
        assert job.runner_image_run_id == "exact"
        preparation_clock[0] += timedelta(minutes=5)
    set_reasons([])
    assert await service._prepare_runner_image(session, job) is None
    assert job.runner_image_digest == digest
    assert job.runner_image_started_at is None
    assert job.wait_reason is None
    client.start_runner_image.assert_not_awaited()
    assert client.runner_image_result.await_count == 4
    client.runner_image_result.assert_awaited_with(request.workflow_id, "exact")


@pytest.mark.parametrize("publication_visibility", ["gcpbatch"], indirect=True)
async def test_completed_publication_visibility_expires_without_restarting(
    publication_visibility, preparation_clock, monkeypatch
):
    """A missing completed publication cannot extend preparation or consume capacity."""
    service, job, client, session, request, digest, set_reasons = publication_visibility
    held_at = job.runner_image_started_at
    set_reasons([f"runner_image_missing: {digest}"])
    assert await service._prepare_runner_image(session, job) == 10
    preparation_clock[0] += timedelta(minutes=45)
    set_reasons([f"runner_image_missing: {digest}"])

    async def fail_pending(_, row, **failure):
        """Record the existing terminal transition without creating a cloud job."""
        row.status = RunStatus.FAILED
        row.last_error = failure["error"]
        assert failure["failure_reason"] == "runner_image_preparation_failed"
        assert failure["failure_retryable"] is False

    monkeypatch.setattr("ge_worker.service.store.fail_pending", fail_pending)
    assert await service._check_runner_image(session, job) is None
    assert job.status is RunStatus.FAILED
    assert "preparation exceeded 45 minutes" in job.last_error
    assert job.runner_image_started_at == held_at
    assert job.runner_image_run_id == "exact"
    client.start_runner_image.assert_not_awaited()
    client.runner_image_result.assert_awaited_once_with(request.workflow_id, "exact")


@pytest.mark.parametrize("publication_visibility", ["gcpbatch"], indirect=True)
async def test_completed_publication_probe_cannot_run_past_original_deadline(
    publication_visibility, preparation_clock
):
    """A slow post-publication probe cannot return another hold beyond its ceiling."""
    service, job, client, session, _, digest, _ = publication_visibility
    runner = service._runner_for(job)
    calls = 0

    async def probe(*, refresh):
        """Advance time while the registry is checking the completed publication."""
        nonlocal calls
        assert refresh is True
        calls += 1
        if calls == 1:
            reasons = ["runner_image_behind_contract: old"]
        else:
            preparation_clock[0] += timedelta(minutes=45)
            reasons = [f"runner_image_missing: {digest}"]
        return reasons[0]

    runner._probe_mock.side_effect = probe
    held_at = job.runner_image_started_at
    with pytest.raises(RunnerPreparationFailed, match="preparation exceeded"):
        await service._prepare_runner_image(session, job)
    assert job.runner_image_started_at == held_at
    assert job.runner_image_run_id == "exact"
    client.start_runner_image.assert_not_awaited()


async def test_verified_digest_recovers_on_a_fresh_worker_without_temporal(
    preparation, monkeypatch
):
    """The row's verified digest survives a worker change and a signer outage."""
    service, job, runner, client, session, request = preparation
    digest = client.runner_image_result.return_value
    job.runner_image_digest = digest
    job.runner_image_started_at = None
    runner._probe_mock.side_effect = None
    runner._probe_mock.return_value = None
    adopted = []

    def adopt_on_receiver(self, reference):
        """Record accidental shared adoption while inspecting the private adapter."""
        self._prepared_runner_image = reference
        if self is runner:
            adopted.append(reference)

    monkeypatch.setattr(GcpBatchRunner, "adopt_runner_image", adopt_on_receiver)
    client.runner_image_result.side_effect = ConnectionError("signer unavailable")
    assert await service._prepare_runner_image(session, job) is None
    assert job.runner_image_digest == digest
    assert job.runner_image_run_id == "exact"
    assert job.runner_image_workflow_id == preparation_identity(
        request.workflow_id, runner.runner_image_reference
    )
    assert adopted == []
    assert runner._prepared_runner_image is None
    client.runner_image_result.assert_not_awaited()


async def test_terminal_failure_survives_another_jobs_successful_build(preparation):
    """A permanent failure remains terminal when shared readiness later improves."""
    service, job, runner, _, session, _ = preparation
    job.runner_image_error = "non-retryable build failure"
    runner._probe_mock.side_effect = None
    runner._probe_mock.return_value = None
    with pytest.raises(RunnerPreparationFailed, match="non-retryable"):
        await service._prepare_runner_image(session, job)
    assert job.runner_image_error == "non-retryable build failure"


@pytest.mark.parametrize(
    "reason",
    ["gcpbatch_probe_failed: unavailable", "runner_image_behind_contract: bad"],
)
async def test_rejected_candidate_never_changes_the_shared_runner(
    preparation, monkeypatch, reason
):
    """Candidate checks cannot expose a delayed or incompatible digest to launches."""
    service, job, runner, _, session, _ = preparation
    original = runner.runner_image_reference
    runner.selected = original
    runner._probe_mock.side_effect = ["runner_image_behind_contract: old", reason]

    def adopt_on_receiver(self, reference):
        """Mutate exactly the adapter whose candidate is being inspected."""
        self.selected = reference

    monkeypatch.setattr(GcpBatchRunner, "adopt_runner_image", adopt_on_receiver)
    if reason.startswith("gcpbatch_probe_failed:"):
        assert await service._prepare_runner_image(session, job) == 10
    else:
        with pytest.raises(RunnerPreparationFailed, match="incompatible"):
            await service._prepare_runner_image(session, job)
    assert runner.selected == original


async def test_concurrent_queued_jobs_share_one_fresh_registry_probe(preparation):
    """Queued rows share an in-flight readiness probe and keep its verdict past 1 s."""
    import asyncio
    from copy import copy

    service, job, runner, _, session, _ = preparation
    service._runner_probe_tasks = {}
    service._runner_probe_verdicts = {}
    entered = asyncio.Event()
    release = asyncio.Event()

    async def unavailable(*, refresh):
        """Keep the fresh registry transport in flight until both jobs have joined."""
        assert refresh is True
        entered.set()
        await release.wait()
        return "gcpbatch_probe_failed: registry unavailable"

    runner._probe_mock.side_effect = unavailable
    first = asyncio.create_task(service._prepare_runner_image(session, job))
    await entered.wait()
    second = asyncio.create_task(service._prepare_runner_image(session, copy(job)))
    await asyncio.sleep(0)
    release.set()
    assert await asyncio.gather(first, second) == [10, 10]
    assert runner._probe_mock.await_count == 1
    assert await service._prepare_runner_image(session, copy(job)) == 10
    assert runner._probe_mock.await_count == 1
    running = copy(job)
    running.status = RunStatus.RUNNING
    assert await service._prepare_runner_image(session, running) == 10
    assert runner._probe_mock.await_count == 2
    await asyncio.sleep(1.05)
    assert await service._prepare_runner_image(session, copy(job)) == 10
    assert runner._probe_mock.await_count == 2


@pytest.mark.parametrize("reason", ["capacity", "studio_lane", "group_concurrency"])
async def test_legacy_vm_rows_are_not_claimable_and_recover_into_prepare(
    session, preparation, reason
):
    """Real pre-upgrade owned rows cannot be admitted before their workflow recovers."""
    import sqlalchemy as sa
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from ge_api.db.tables import JobSubmission
    from ge_worker import store
    from ge_worker.workflows.payloads import Phase

    row = await store.enqueue(session, harbor_job_config={}, environment="gcpbatch")
    row.workflow_run_id = "legacy-run"
    row.wait_reason = reason
    await session.commit()
    assert (
        await session.scalar(
            sa.select(JobSubmission.job_id).where(
                *store.claim_readiness_conditions(datetime.now(UTC)),
                JobSubmission.job_id == row.job_id,
            )
        )
        is None
    )
    service = preparation[0]
    service._sessionmaker = async_sessionmaker(session.bind, expire_on_commit=False)
    state = await service.job_state(row.job_id, "legacy-run")
    assert state.phase is Phase.PREPARE
    await session.refresh(row)
    assert row.wait_reason == "runner_image"


async def test_compatible_configured_image_persists_completion_before_admission(
    preparation, session
):
    """A ready configured image admits without inventing a publication workflow run."""
    import sqlalchemy as sa

    from ge_api.db.tables import JobSubmission
    from ge_worker import store

    service, _, runner, client, _, request = preparation
    row = await store.enqueue(session, harbor_job_config={}, environment="gcpbatch")
    row.workflow_run_id = "configured-ready-run"
    row.wait_reason = "runner_image"
    runner._probe_mock.side_effect = None
    runner._probe_mock.return_value = None
    digest = client.runner_image_result.return_value
    assert await service._prepare_runner_image(session, row) is None
    assert row.runner_image_workflow_id == preparation_identity(
        request.workflow_id, runner.runner_image_reference
    )
    assert row.runner_image_run_id is None
    assert row.runner_image_digest == digest
    assert row.runner_image_started_at is None
    assert store.runner_preparation_complete(row)
    assert runner._launch_runner_image.get() == digest
    row.wait_reason = "capacity"
    await session.flush()
    assert (
        await session.scalar(
            sa.select(JobSubmission.job_id).where(
                *store.claim_readiness_conditions(datetime.now(UTC)),
                JobSubmission.job_id == row.job_id,
            )
        )
        == row.job_id
    )
    runner._settings.runner_image = request.repository + ":stale"
    assert await service._prepare_runner_image(session, row) == 10
    assert row.runner_image_run_id is None
    assert row.runner_image_digest == digest
    assert row.wait_reason == "runner_image"
    client.start_runner_image.assert_not_awaited()
    client.runner_image_result.assert_not_awaited()


async def test_coalesced_success_returns_the_probe_tasks_digest(preparation):
    """Concurrent readiness calls retain task-local digests across task boundaries."""
    import asyncio
    from copy import copy

    service, job, runner, client, session, _ = preparation
    job.runner_image_run_id = None
    entered, release = asyncio.Event(), asyncio.Event()
    joined = asyncio.Event()
    original_probe = service._runner_image_reasons
    probes = 0

    async def overlapping_probe(adapter, *, queued):
        """Signal the second caller before it joins the still-blocked probe task."""
        nonlocal probes
        probes += 1
        if probes == 2:
            joined.set()
        return await original_probe(adapter, queued=queued)

    service._runner_image_reasons = overlapping_probe

    async def compatible(*, refresh):
        """Block the shared registry read while both callers join the same task."""
        assert refresh
        entered.set()
        await release.wait()
        runner.runner_image_info = SimpleNamespace(digest="incorrect sibling metadata")
        return None

    runner._probe_mock.side_effect = compatible
    first_job, second_job = copy(job), copy(job)
    first = asyncio.create_task(service._prepare_runner_image(session, first_job))
    await entered.wait()
    second = asyncio.create_task(service._prepare_runner_image(session, second_job))
    await asyncio.wait_for(joined.wait(), timeout=5)
    assert await asyncio.gather(first, second) == [10, 10]
    release.set()
    await asyncio.gather(*service._runner_probe_tasks.values())
    assert await service._prepare_runner_image(session, first_job) is None
    assert await service._prepare_runner_image(session, second_job) is None
    digest = client.runner_image_result.return_value
    assert first_job.runner_image_digest == second_job.runner_image_digest == digest
    assert first_job.runner_image_run_id is second_job.runner_image_run_id is None
    assert runner._probe_mock.await_count == 1
    client.start_runner_image.assert_not_awaited()


async def test_worker_build_start_carries_real_admission_of_current_contract(
    preparation, monkeypatch, tmp_path
):
    """The actual worker issuer signs current facts before starting Temporal work."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from ge_core import runner_build_admission

    service, job, runner, client, session, request = preparation
    key = Ed25519PrivateKey.generate()
    path = tmp_path / "worker-admission.pem"
    path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    path.chmod(0o600)
    monkeypatch.setattr(
        runner_build_admission,
        "get_settings",
        lambda: SimpleNamespace(
            runner_publication=SimpleNamespace(admission_signing_key_file=path)
        ),
    )
    monkeypatch.setattr(
        runner_build_admission, "issue_build_admission", real_issue_build_admission
    )
    monkeypatch.setattr(
        runner_build_admission, "admission_public_key", lambda: key.public_key()
    )
    job.runner_image_run_id = None
    client.runner_image_result.return_value = None
    assert await service._prepare_runner_image(session, job) == 10
    sent = client.start_runner_image.await_args.args[0]
    runner_build_admission.verify_build_admission(sent)
    assert sent.workflow_id == request.workflow_id
    assert (
        sent.contract == request.contract
        and sent.source_commit == request.source_commit
    )
    assert sent.repository == request.repository and sent.authority == request.authority
    assert job.runner_image_run_id == "new-run"

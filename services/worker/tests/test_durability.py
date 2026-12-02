"""The job service survives restarts, crashes, and stolen leases (SPEC 8.7).

`harbor run` is a process: if it dies, the job dies. Everything here tests the
durability we wrap around that, and each test corresponds to a specific way a
job is lost without it.

* **Restart.** The API or worker is redeployed mid-job. Harbor's child was
  started in its own session and is still running, so the job must be *adopted*
  and polled -- not re-queued, which would start a second Harbor process
  against the same output directory.
* **Crash.** A worker is killed between claim and finish. Its lease expires and
  the job becomes claimable again, rather than sitting in `running` forever.
* **Stolen lease.** The killed worker comes back and tries to ack work someone
  else has taken over. It must be refused.

The runner is a fake rather than a real `harbor` subprocess. What is under test
is our bookkeeping around the runner, and driving a real container run would
make the suite slow, flaky, and dependent on a Harbor install -- while testing
Harbor rather than us.
"""

from __future__ import annotations

import asyncio
import json
import logging
import signal
import subprocess
import sys
import textwrap
import threading
from contextlib import suppress
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from db_errors import lock_timeout
from harbor_fixtures import job_result, trial_result
from sqlalchemy.ext.asyncio import async_sessionmaker

from ge_api.db.tables import (
    Job,
    JobEnv,
    JobSubmission,
    Trial,
    TrialReward,
)
from ge_api.services.gate import GATE_KIND
from ge_api.services.jobs import (
    grading_replacement_is_active,
    request_job_cancellation,
)
from ge_api.services.worker_wakes import LIVE_CHANNEL, WorkerWakes, worker_wakes
from ge_api.testing import HANG_GUARD_S, SuiteSession, local_trial_dir, ship_local_run
from ge_core.adapters.local_runner import EvidenceCleanupIncomplete, LocalHarborRunner
from ge_core.config import GcpBatchSettings, Settings
from ge_core.harbor.batch_evidence import tree_digest
from ge_core.harbor.evidence import EvidenceCleanupResult
from ge_core.live.watcher import TrialWatcher
from ge_core.live_trajectory import LiveStreamState, read_authoritative, read_meta
from ge_core.models.credential import (
    CredentialKind,
    CredentialProvider,
    CredentialRole,
)
from ge_core.models.market import CredentialSource
from ge_core.ports.meter import CeilingDecision, SpendRefused
from ge_core.ports.runner import JobSpec, RunHandle, RunStatus, RuntimeState
from ge_core.task_tree import ManifestPath, ManifestTree
from ge_worker import store
from ge_worker.image_build import IMAGE_BUILD_KIND
from ge_worker.ingest import ingest_job_result as real_ingest_job_result
from ge_worker.schema_gate import WorkerRestartRequired
from ge_worker.service import JobService, PollOutcome
from ge_worker.settings import WorkerSettings
from ge_worker.testing import (
    claim,
    drive,
    launch_next,
    launch_ref,
    move_to_lane,
)

#: The host queue a test worker resolved at startup.
HOST_QUEUE = "ge-runs-local-test"


class FakeRunner:
    """A `JobRunner` we can step through deliberately.

    Records every `submit` so a test can assert that a restart did *not* launch
    a second Harbor process -- which is the single most expensive thing this
    service can get wrong.
    """

    def __init__(self, *, result: dict[str, Any] | None = None) -> None:
        self.submissions: list[JobSpec] = []
        self.cancellations: list[UUID] = []
        #: Job ids the service asked us to destroy credential material for.
        #: Recorded rather than ignored because `_discard_run_secrets` reaches
        #: the runner through `getattr`, so a `FakeRunner` without this method
        #: silently exercises nothing -- which is how the cleanup wiring went
        #: untested while a hand-rolled test asserted the runner method works.
        self.discarded: list[UUID] = []
        self.status_value = RunStatus.RUNNING
        #: Exceptions raised by successive `status` calls before it recovers.
        self.status_errors: list[Exception] = []
        self.result = result
        self.collect_error: Exception | None = None
        self.submit_error: Exception | None = None

    runner_image_reference = "registry.test/ge/runner:main"

    def runner_image_request(self, provider):
        """Expose the request identity stamped by the synthetic workflow driver."""
        from ge_worker.testing import synthetic_runner_request

        return synthetic_runner_request(provider)

    async def inspect_runner_image(self, reference=None):
        """Return immutable fresh evidence in the production capability shape."""
        return [], reference or "registry.test/ge/runner@sha256:" + "a" * 64

    def for_runner_image(self, reference):
        """The synthetic adapter has no mutable image configuration to replace."""
        return self

    def select_runner_image(self, reference):
        """Record the immutable selection made for this fake phase launch."""
        self.selected_runner_image = reference

    def discard_secrets(self, job_id: UUID) -> None:
        self.discarded.append(job_id)

    async def submit(self, spec: JobSpec) -> RunHandle:
        """Raise the scripted error, else record the spec and return a handle."""
        if self.submit_error is not None:
            raise self.submit_error
        self.submissions.append(spec)
        return RunHandle(
            job_id=spec.job_id,
            status=RunStatus.RUNNING,
            external_ref=launch_ref(spec),
            output_dir=Path(f"/tmp/ge-runs/{spec.job_id}/jobs/{spec.job_id}"),
            started_at=datetime.now(UTC),
        )

    async def status(self, handle: RunHandle) -> RunHandle:
        if self.status_errors:
            raise self.status_errors.pop(0)
        return handle.model_copy(update={"status": self.status_value})

    async def cancel(self, handle: RunHandle) -> RunHandle:
        self.cancellations.append(handle.job_id)
        return handle.model_copy(update={"status": RunStatus.CANCELLED})

    async def phase_tree(self, handle: RunHandle) -> ManifestPath:
        """A remote lane's stored output; these fakes ship no trial files."""
        return ManifestTree((), {}).root / "grader" / "jobs" / str(handle.job_id)

    async def collect(self, handle: RunHandle) -> dict[str, Any]:
        if self.collect_error is not None:
            raise self.collect_error
        return self.result or job_result([trial_result()])


class RecordingTrialWatcher(TrialWatcher):
    def __init__(
        self,
        *,
        fail: bool = False,
        sample: str | None = None,
        reconcile_fail: bool = False,
    ) -> None:
        self.calls: list[tuple[Path, UUID, str]] = []
        self.retired: list[Path] = []
        self.reconciliations: list[
            tuple[Path, UUID, dict[str, UUID], LiveStreamState, str]
        ] = []
        self.fail = fail
        self.sample = sample or "sk-test-live-poll-secret-123456789"
        self.reconcile_fail = reconcile_fail

    def watch_job(self, output_dir, *, job_id, scrub):
        if self.fail:
            raise OSError("private path must not escape")
        self.calls.append(
            (
                Path(output_dir),
                UUID(str(job_id)),
                scrub(self.sample),
            )
        )
        return []

    def retire_job(self, output_dir) -> None:
        self.retired.append(Path(output_dir))

    def reconcile_job(self, output_dir, *, job_id, trial_ids, state, scrub):
        if self.reconcile_fail:
            raise OSError("private terminal path must not escape")
        self.reconciliations.append(
            (
                Path(output_dir),
                UUID(str(job_id)),
                dict(trial_ids),
                state,
                scrub("sk-test-live-poll-secret-123456789"),
            )
        )
        return []


class BlockingTrialWatcher(TrialWatcher):
    def __init__(self) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()
        self.retired: list[Path] = []

    def watch_job(self, output_dir, *, job_id, scrub):
        self.entered.set()
        if not self.release.wait(timeout=3):
            raise TimeoutError("test did not release live watcher")
        return []

    def retire_job(self, output_dir) -> None:
        self.retired.append(Path(output_dir))


async def _drain_live_previews(service: JobService, *, timeout: float = 10.0) -> None:
    """Await every live-preview task, bounded.

    The service drops a finished task from ``_preview_tasks`` in a done-callback
    that deliberately skips when the job's slot was already replaced by a newer
    task.  A task that finished but was never popped therefore made the old
    ``while _preview_tasks: gather(...)`` loop spin forever at full CPU, and it
    hung the full gate three times in one day.  Draining removes finished tasks
    itself and fails with the offending job ids instead of hanging.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while service._preview_tasks:
        pending = {
            job_id: t for job_id, t in service._preview_tasks.items() if not t.done()
        }
        for job_id, task in list(service._preview_tasks.items()):
            if task.done() and service._preview_tasks.get(job_id) is task:
                service._preview_tasks.pop(job_id, None)
        if not pending:
            continue
        remaining = deadline - loop.time()
        if remaining <= 0:
            raise TimeoutError(
                f"live preview tasks did not drain: {sorted(map(str, pending))}"
            )
        await asyncio.wait(tuple(pending.values()), timeout=remaining)


class RefusingMeter:
    """A `CostMeter` that always says no.

    Refusing *before* the run is the only point at which we can still say no;
    Harbor reports spend after the fact (SPEC 5.5, 8.7 item 4).
    """

    async def ceiling_for(self, user_id: str):  # pragma: no cover -- unused
        raise NotImplementedError

    async def check_ceiling(self, *, user_id: str, estimated_usd: float):
        return CeilingDecision(
            allowed=False,
            estimated_usd=estimated_usd,
            remaining_usd=0.0,
            reason=f"estimated ${estimated_usd:.2f} exceeds the remaining balance",
        )

    async def record(self, record) -> None:  # pragma: no cover -- unused
        raise NotImplementedError

    async def total_spend(self, **kwargs) -> float:  # pragma: no cover -- unused
        return 0.0


async def _bind(session, job, credential, role=CredentialRole.AGENT):
    """Bind a credential to a job in the given role.

    A helper rather than a hand-set column: a job's credentials live in
    `job_credentials` because a trial needs two, and a test that writes the
    binding the same way the service does is the only kind that would notice if
    the service stopped writing it.
    """
    from ge_api.db.tables import JobCredential

    session.add(
        JobCredential(
            job_id=job.job_id, role=role, credential_id=credential.credential_id
        )
    )
    await session.flush()
    await session.refresh(job)


@pytest.fixture
def worker_settings() -> WorkerSettings:
    return WorkerSettings(poll_interval_seconds=0.01, max_attempts=2)


@pytest.fixture
def runner() -> FakeRunner:
    return FakeRunner()


def make_service(
    session,
    runner,
    worker_settings,
    *,
    meter=None,
    secrets=None,
    storage=None,
    trial_watcher=None,
    deployment_name=None,
) -> JobService:
    """A `JobService` bound to the test session.

    The sessionmaker is a stub returning the *same* session, so everything the
    service does happens inside the test's rolled-back transaction.
    """
    from ge_core.adapters.factory import build_services

    real = build_services(
        Settings(gcpbatch=GcpBatchSettings(), deployment_name=deployment_name)
    )
    # `replace` rather than a field-by-field `Services(...)`: the container gains
    # ports over time, and a literal constructor here goes red the day someone
    # adds one, for reasons that have nothing to do with durability.
    services = replace(
        real,
        runner=runner,
        meter=meter or real.meter,
        secrets=secrets or real.secrets,
        storage=storage or real.storage,
    )

    class _Sessionmaker:
        def __call__(self):
            return _NonClosingSession(session)

    return JobService(
        _Sessionmaker(),
        services,
        worker_settings,
        trial_watcher=trial_watcher,
    )


async def _cleanup_cancellation_case(session, worker_settings, results):
    class CleanupRunner(FakeRunner):
        def __init__(self) -> None:
            super().__init__()
            self.results = list(results)
            self.cleanup_calls = 0
            self.retained = True

        def discard_secrets(self, job_id: UUID) -> EvidenceCleanupResult:
            self.cleanup_calls += 1
            result = self.results.pop(0) if self.results else results[-1]
            if result.complete:
                self.retained = False
            return result

    runner = CleanupRunner()
    service = make_service(session, runner, worker_settings)
    job = await service.submit(
        session, {"jobs": [{"name": "acme/widget"}]}, submitted_by="dev-contributor"
    )
    job.cancel_requested_at = datetime.now(UTC)
    # What `JobService.cancel` does before its runner work: the row is RUNNING
    # and cancellation-owned from here on.
    job.status = RunStatus.RUNNING
    job.cancellation_started_at = datetime.now(UTC)
    await session.flush()
    # The step re-reads its row under lock; that read loads its relationships.
    await session.scalar(
        sa.select(JobSubmission)
        .where(JobSubmission.job_id == job.job_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return runner, service, job


async def _add_grading_retry_wrapper(session, service, job, tmp_path):
    service._services = replace(
        service._services,
        settings=service._services.settings.model_copy(update={"data_dir": tmp_path}),
    )
    source_trial_id = uuid4()
    session.add(Job(job_id=job.job_id, harbor_payload={}, n_total_trials=1))
    session.add(
        Trial(
            trial_id=source_trial_id,
            job_id=job.job_id,
            trial_name="retained-source",
            task_name="acme/widget",
            agent_name="nop",
            credential_source=CredentialSource.UNKNOWN,
            harbor_payload={"agent_result": {"completed": True}},
        )
    )
    job.retry_of_trial_id = source_trial_id
    await session.flush()

    retained = tmp_path / "retained" / "retained-source"
    retained.mkdir(parents=True)
    (retained / "result.json").write_text("retained")
    wrapper = tmp_path / "regrade-sources" / str(job.job_id)
    wrapper.mkdir(parents=True)
    (wrapper / "retained-source").symlink_to(retained, target_is_directory=True)
    return wrapper, retained












class _NonClosingSession:
    """Hands out the test's session without closing or committing it.

    The service opens and commits sessions of its own; letting it do that for
    real would end the test's outer transaction and leak rows.
    """

    def __init__(self, session) -> None:
        self._session = session

    async def __aenter__(self):
        """Hand out the suite's session, kept open across the service's close()."""
        return SuiteSession(self._session)

    async def __aexit__(self, *exc) -> None:
        return None


# --------------------------------------------------------------------------
# submit
# --------------------------------------------------------------------------






# --------------------------------------------------------------------------
# claim and launch
# --------------------------------------------------------------------------




































class _CapacityClassifyingRunner(FakeRunner):
    """A runner that classifies its own terminal failure, as GCP Batch does."""

    async def status(self, handle: RunHandle) -> RunHandle:
        return handle.model_copy(
            update={
                "status": RunStatus.FAILED,
                "error": "no capacity in any candidate zone",
                "failure_stage": "agent",
                "failure_reason": "capacity_unavailable",
                "failure_retryable": True,
            }
        )




class _TransportClassifyingRunner(FakeRunner):
    """A runner reporting an agent-stage transport failure before collection."""

    async def status(self, handle: RunHandle) -> RunHandle:
        """Return the runner's terminal classification."""
        return handle.model_copy(
            update={
                "status": RunStatus.FAILED,
                "error": "runner transport failed",
                "failure_stage": "agent",
                "failure_reason": "runner_transport",
                "failure_retryable": True,
            }
        )






# --------------------------------------------------------------------------
# interrupted launches
# --------------------------------------------------------------------------








































async def test_a_fail_fast_schema_fault_stops_the_worker_instead_of_retrying() -> None:
    from temporalio.exceptions import ApplicationError

    from ge_worker import activities

    @activities.boundary
    async def stale_schema() -> None:
        raise WorkerRestartRequired("cached schema state is stale")

    activities.fail_fast.clear()
    activities.fail_fast_causes.clear()
    try:
        with pytest.raises(ApplicationError, match="WorkerRestartRequired"):
            await stale_schema()
        assert activities.fail_fast.is_set()
        assert isinstance(activities.fail_fast_causes[0], WorkerRestartRequired)
    finally:
        activities.fail_fast.clear()
        activities.fail_fast_causes.clear()






















async def _admitted_reservation(service: JobService, session) -> tuple[UUID, str]:
    from ge_worker.testing import bind_all

    owners = await bind_all(service)
    for job_id, run_id in owners.items():
        await service.mark_waiting(job_id, run_id)
    job = await store.claim(
        session,
        kinds=service._settings.kinds,
        environments=service._served_environments(),
    )
    assert job is not None
    await session.commit()
    return job.job_id, owners[job.job_id]


async def _another_chain_takes(session, job_id: UUID) -> None:
    await session.execute(
        sa.update(JobSubmission)
        .where(JobSubmission.job_id == job_id)
        .values(workflow_run_id="a-new-chain")
    )


























async def test_running_poll_serves_shape_scrubbed_preview_after_revocation(
    monkeypatch,
) -> None:
    """A revoked, deleted key does not hide the running preview or escape it."""
    from unittest.mock import AsyncMock, Mock

    from ge_api.services.job_log_redaction import JobLogRedactionMissing
    from ge_core.ports.secrets import SecretNotFound
    from ge_worker import service as worker_service

    # Review #3108: STA-115 keeps previews available after deletion; an opaque
    # value without a recognized shape cannot be matched once its vault copy is gone.
    token = "sk-test-live-poll-secret-123456789"
    credential_id, job_id = uuid4(), uuid4()
    session = AsyncMock()
    session.get.return_value = SimpleNamespace(
        user_id="dev-contributor", secret_ref="deleted-ref"
    )
    context = AsyncMock()
    context.__aenter__.return_value = session
    secrets = SimpleNamespace(get=AsyncMock(side_effect=SecretNotFound("deleted-ref")))
    monkeypatch.setattr(worker_service, "live_secrets", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        worker_service,
        "load_job_log_redaction_materials",
        AsyncMock(side_effect=JobLogRedactionMissing("capture deleted")),
    )
    watcher = RecordingTrialWatcher(sample=token)
    service = JobService.__new__(JobService)
    service._sessionmaker = Mock(return_value=context)
    service._services = SimpleNamespace(secrets=secrets)
    service._settings = SimpleNamespace(max_running_jobs=1)
    service._trial_watcher = watcher
    service._preview_tasks, service._preview_outputs, service._preview_waits = (
        {},
        {},
        {},
    )
    service._retire_when_not_live = AsyncMock()
    service._runner_status = AsyncMock(
        return_value=RunHandle(job_id=job_id, status=RunStatus.RUNNING)
    )
    job = SimpleNamespace(
        job_id=job_id,
        output_dir="/work/output",
        submitted_by="dev-contributor",
        credential_for=Mock(return_value=credential_id),
        gateway_route=None,
        environment="local",
        cancel_requested_at=None,
        terminal_status=None,
        external_ref=None,
        last_error=None,
    )

    outcome = await service.poll(session, job)
    await asyncio.gather(
        *service._preview_tasks.values(), *service._preview_waits.values()
    )

    assert outcome.status is RunStatus.RUNNING
    assert watcher.calls == [
        (Path(job.output_dir), job_id, "[redacted:openai-api-key]")
    ]
    secrets.get.assert_awaited_once_with("deleted-ref")






def _spy_first_read(service, monkeypatch) -> asyncio.Event:
    """An event set once a preview wait of *service* has read its row as live, after
    which it is parked and safe to cancel on this fixture's one connection."""
    parked = asyncio.Event()
    read_row = service._job_is_live

    async def spy(job_id):
        """Read the row as the worker does, noting a live read."""
        live = await read_row(job_id)
        if live:
            parked.set()
        return live

    monkeypatch.setattr(service, "_job_is_live", spy)
    return parked


















# --------------------------------------------------------------------------
# completion
# --------------------------------------------------------------------------
























async def _failed_and_owned(session, service: JobService) -> tuple[JobSubmission, str]:
    """A job this service owns and has failed, with the run id its finish runs under."""
    from ge_worker.testing import bind_all

    failed = await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    owners = await bind_all(service)
    failed.status = RunStatus.FAILED
    await session.commit()
    return failed, owners[failed.job_id]


def _answers(monkeypatch, *results) -> list:
    """Make each call of the batch retry decision return, or raise, the next of
    *results*; the returned list holds the answers not yet asked for."""
    queue = list(results)

    async def schedule(*_, **__):
        answer = queue.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer

    monkeypatch.setattr(
        "ge_worker.service.schedule_automatic_run_group_retries", schedule
    )
    return queue






# --------------------------------------------------------------------------
# credential injection (ticket 101, SPEC 5.3c)
# --------------------------------------------------------------------------




































async def _record_grading_replacement_failure(
    session,
    worker_settings,
    *,
    exception_type: str | None = None,
    reward_error: bool = False,
    include_trial: bool = True,
    agent_result: dict[str, bool] | None = None,
    exception_info: dict[str, str] | None = None,
) -> tuple[JobSubmission, RunHandle]:
    """Fail a grading replacement of a source trial as the worker does and return the
    replacement job with the handle `_record_terminal_failure` hands back."""
    service = make_service(session, FakeRunner(), worker_settings)
    source_trial_id = uuid4()
    session.add(
        Trial(
            trial_id=source_trial_id,
            job_id=None,
            trial_name="retained-source",
            task_name="acme/widget",
            agent_name="codex",
            credential_source=CredentialSource.UNKNOWN,
            harbor_payload={"agent_result": {"completed": True}},
        )
    )
    replacement = await service.submit(
        session, {"jobs": [{"name": "acme/widget"}]}, submitted_by="dev-contributor"
    )
    replacement.retry_of_trial_id = source_trial_id
    session.add(
        Job(
            job_id=replacement.job_id,
            harbor_payload={},
            n_total_trials=int(include_trial),
        )
    )
    if include_trial:
        replacement_trial_id = uuid4()
        session.add(
            Trial(
                trial_id=replacement_trial_id,
                job_id=replacement.job_id,
                trial_name="replacement-grader",
                task_name="acme/widget",
                agent_name="codex",
                credential_source=CredentialSource.UNKNOWN,
                exception_type=exception_type,
                harbor_payload={
                    "agent_result": agent_result,
                    "exception_info": exception_info,
                },
            )
        )
        if reward_error:
            session.add(
                TrialReward(
                    trial_id=replacement_trial_id,
                    dimension="reward",
                    status="errored",
                    kind="llm",
                    error="judge connection reset",
                )
            )
    await session.flush()
    handle = await service._record_terminal_failure(
        session,
        replacement,
        RunHandle(job_id=replacement.job_id, status=RunStatus.FAILED),
    )
    return replacement, handle








































async def _failed_launch_cleanup_case(session, worker_settings, cleanup_results):
    class FailedLaunchRunner(FakeRunner):
        def __init__(self) -> None:
            super().__init__()
            self.cleanup_results = list(cleanup_results)
            self.cleanup_calls = 0
            self.submit_calls = 0
            self.retained_entries = 130

        async def submit(self, spec: JobSpec) -> RunHandle:
            self.submit_calls += 1
            raise RuntimeError("fixed launch failure")

        def discard_secrets(self, job_id: UUID) -> EvidenceCleanupResult:
            self.cleanup_calls += 1
            result = (
                self.cleanup_results.pop(0)
                if self.cleanup_results
                else cleanup_results[-1]
            )
            if result.complete:
                self.retained_entries = 0
            elif result.progressed:
                self.retained_entries = max(1, self.retained_entries - 64)
            return result

    runner = FailedLaunchRunner()
    service = make_service(session, runner, worker_settings)
    job = await service.submit(
        session, {"jobs": [{"name": "acme/widget"}]}, submitted_by="dev-contributor"
    )
    for _ in range(job.max_attempts):
        job.available_at = datetime.now(UTC) - timedelta(seconds=1)
        await session.flush()
        await launch_next(service, session)
        await session.refresh(job)
    return runner, service, job


async def _expire_failed_launch_lease(session, service, job) -> None:
    await session.flush()
    await drive(service)
    await session.refresh(job)





















































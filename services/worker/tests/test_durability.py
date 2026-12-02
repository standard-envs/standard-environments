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


async def test_cancellation_progress_is_attempt_free_and_acks_once(
    session, users, worker_settings, tmp_path
) -> None:
    progressive = EvidenceCleanupResult(complete=False, progressed=True)
    complete = EvidenceCleanupResult(complete=True, progressed=True)
    runner, service, job = await _cleanup_cancellation_case(
        session, worker_settings, [progressive, progressive, complete]
    )
    wrapper, retained = await _add_grading_retry_wrapper(
        session, service, job, tmp_path
    )

    first = await service.poll(session, job)
    second = await service.poll(session, job)
    third = await service.poll(session, job)
    await session.refresh(job)

    assert [first.status, second.status, third.status] == [
        RunStatus.RUNNING,
        RunStatus.RUNNING,
        RunStatus.CANCELLED,
    ]
    assert job.status is RunStatus.CANCELLED
    assert job.terminalization_attempts == 0
    assert runner.cleanup_calls == 3
    assert not runner.retained
    assert runner.submissions == []
    assert not wrapper.exists()
    assert (retained / "result.json").read_text() == "retained"


@pytest.mark.parametrize("provider_state", ["live", "unknown"])
async def test_cancellation_provider_block_can_resume_before_exhaustion(
    session, users, worker_settings, provider_state
) -> None:
    blocked = EvidenceCleanupResult(
        complete=False, progressed=False, provider_blocked=True
    )
    complete = EvidenceCleanupResult(complete=True, progressed=True)
    runner, service, job = await _cleanup_cancellation_case(
        session, worker_settings, [blocked, complete]
    )

    first = await service.poll(session, job)
    await session.refresh(job)
    assert first.status is RunStatus.RUNNING
    assert first.error == "runtime cleanup blocked by provider liveness"
    assert job.terminalization_attempts == 1
    assert runner.retained

    second = await service.poll(session, job)
    await session.refresh(job)
    assert second.status is RunStatus.CANCELLED
    assert job.status is RunStatus.CANCELLED
    assert job.terminalization_attempts == 1
    assert runner.cleanup_calls == 2
    assert not runner.retained
    assert runner.submissions == []


async def test_cancellation_cleanup_exhaustion_acks_cancelled_with_retained_state(
    session, users, worker_settings, monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    warnings: list[str] = []
    monkeypatch.setattr(
        "ge_worker.service.logger.warning",
        lambda message, *args: warnings.append(message % args),
    )
    blocked = EvidenceCleanupResult(
        complete=False, progressed=False, provider_blocked=True
    )
    runner, service, job = await _cleanup_cancellation_case(
        session, worker_settings, [blocked]
    )
    wrapper, retained = await _add_grading_retry_wrapper(
        session, service, job, tmp_path
    )

    outcomes = []
    for _ in range(job.max_attempts + 2):
        if job.status is not RunStatus.RUNNING:
            break
        outcomes.append(await service.poll(session, job))
        await session.refresh(job)

    assert outcomes[-1].status is RunStatus.CANCELLED
    assert job.status is RunStatus.CANCELLED
    assert job.terminalization_attempts == job.max_attempts
    assert job.last_error == "runtime cleanup blocked by provider liveness"
    assert runner.cleanup_calls == job.max_attempts
    assert runner.retained
    assert runner.submissions == []
    assert not wrapper.exists()
    assert (retained / "result.json").read_text() == "retained"
    assert any(
        "cancellation cleanup exhausted automatic retries" in warning
        for warning in warnings
    )
    assert any("janitor or manual remediation" in warning for warning in warnings)


async def test_interleaved_cancellation_progress_resets_cleanup_bound(
    session, users, worker_settings
) -> None:
    blocked = EvidenceCleanupResult(
        complete=False, progressed=False, provider_blocked=True
    )
    progress = EvidenceCleanupResult(complete=False, progressed=True)
    complete = EvidenceCleanupResult(complete=True, progressed=True)
    sequence = [blocked, progress, blocked, progress, blocked, progress, complete]
    runner, service, job = await _cleanup_cancellation_case(
        session, worker_settings, sequence
    )

    observed_attempts: list[int] = []
    outcomes = []
    for _ in sequence:
        outcomes.append(await service.poll(session, job))
        await session.refresh(job)
        observed_attempts.append(job.terminalization_attempts)
        if job.status is not RunStatus.RUNNING:
            break

    assert observed_attempts == [1, 0, 1, 0, 1, 0, 0]
    assert outcomes[-1].status is RunStatus.CANCELLED
    assert job.status is RunStatus.CANCELLED
    assert runner.cleanup_calls == len(sequence)
    assert not runner.retained
    assert runner.submissions == []


async def test_interleaved_terminal_progress_resets_cleanup_bound(
    session, users, worker_settings
) -> None:
    blocked = EvidenceCleanupResult(
        complete=False, progressed=False, provider_blocked=True
    )
    progress = EvidenceCleanupResult(complete=False, progressed=True)
    complete = EvidenceCleanupResult(complete=True, progressed=True)
    sequence = [blocked, progress, blocked, progress, blocked, progress, complete]

    class AlternatingTerminalRunner(FakeRunner):
        def __init__(self) -> None:
            super().__init__()
            self.results = list(sequence)
            self.cleanup_calls = 0

        def discard_secrets(self, job_id: UUID) -> EvidenceCleanupResult:
            self.cleanup_calls += 1
            return self.results.pop(0)

    runner = AlternatingTerminalRunner()
    service = make_service(session, runner, worker_settings)
    job = await service.submit(
        session, {"jobs": [{"name": "acme/widget"}]}, submitted_by="dev-contributor"
    )
    await launch_next(service, session)
    runner.status_value = RunStatus.SUCCEEDED

    observed_attempts: list[int] = []
    outcomes = []
    for _ in sequence:
        outcomes.append(await service.poll(session, job))
        await session.refresh(job)
        observed_attempts.append(job.terminalization_attempts)
        if job.status is not RunStatus.RUNNING:
            break

    assert observed_attempts == [1, 0, 1, 0, 1, 0, 0]
    assert outcomes[-1].status is RunStatus.SUCCEEDED
    assert job.status is RunStatus.SUCCEEDED
    assert runner.cleanup_calls == len(sequence)
    assert len(runner.submissions) == 1
    assert job.attempts == 1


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


async def test_submit_persists_before_anything_runs(
    session, users, runner, worker_settings
) -> None:
    """The job is durable the moment submit commits.

    Nothing has been launched yet, and that ordering is deliberate: a job that
    exists only in a runner's memory cannot be resumed.
    """
    service = make_service(session, runner, worker_settings)
    job = await service.submit(
        session, {"jobs": [{"name": "acme/widget"}]}, submitted_by="dev-contributor"
    )

    assert job.status is RunStatus.PENDING
    assert runner.submissions == []
    assert await store.pending_count(session) == 1


async def test_a_job_over_budget_is_refused_before_it_starts(
    session, users, runner, worker_settings
) -> None:
    """Refused, not silently shrunk.

    Degrading a lab's 5,000-trial job into a smaller one is worse than
    refusing it: they would not find out until the results were wrong.
    """
    service = make_service(session, runner, worker_settings, meter=RefusingMeter())

    with pytest.raises(SpendRefused) as caught:
        await service.submit(
            session, {"jobs": []}, submitted_by="dev-contributor", estimated_usd=500.0
        )

    assert "exceeds" in str(caught.value)
    assert await store.pending_count(session) == 0
    assert runner.submissions == []


# --------------------------------------------------------------------------
# claim and launch
# --------------------------------------------------------------------------


async def test_launch_persists_the_handle_immediately(
    session, users, runner, worker_settings
) -> None:
    """`external_ref` and `output_dir` are written the moment Harbor starts.

    A job we launched and cannot find again is worse than one we never
    launched: it burns metered spend nobody can attribute and leaves containers
    nobody will clean up.
    """
    service = make_service(session, runner, worker_settings)
    await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")

    job = await launch_next(service, session)
    assert job is not None
    assert job.status is RunStatus.RUNNING
    assert job.external_ref == "4242"
    assert job.output_dir is not None
    assert job.workflow_run_id is not None
    assert job.attempts == 1


@pytest.mark.parametrize("provider_state", ["live", "unknown"])
async def test_cleanup_blocked_launch_requeues_without_spending_attempt(
    session, users, worker_settings, provider_state
) -> None:
    """Prior evidence cleanup defers the claim without becoming a launch failure."""

    class CleanupDeferredRunner(FakeRunner):
        def __init__(self) -> None:
            super().__init__()
            self.submit_calls = 0
            self.cleanup_blocked = True
            self.provider_state = provider_state

        async def submit(self, spec: JobSpec) -> RunHandle:
            self.submit_calls += 1
            if self.cleanup_blocked:
                raise EvidenceCleanupIncomplete(
                    EvidenceCleanupResult(
                        complete=False,
                        progressed=False,
                        provider_blocked=True,
                    )
                )
            return await super().submit(spec)

    runner = CleanupDeferredRunner()
    service = make_service(session, runner, worker_settings)
    job = await service.submit(
        session, {"jobs": [{"name": "acme/widget"}]}, submitted_by="dev-contributor"
    )

    deferred = await launch_next(service, session)
    await session.refresh(job)

    assert deferred is job
    assert job.status is RunStatus.PENDING
    assert job.attempts == 0
    assert job.terminalization_attempts == 1
    assert job.available_at > datetime.now(UTC)
    assert job.last_error == "prior evidence cleanup blocked by provider liveness"
    assert runner.provider_state == provider_state
    assert runner.submit_calls == 1
    assert runner.submissions == []

    runner.cleanup_blocked = False
    job.available_at = datetime.now(UTC) - timedelta(seconds=1)
    await session.flush()
    launched = await launch_next(service, session)

    assert launched is job
    assert job.status is RunStatus.RUNNING
    assert job.attempts == 1
    assert job.terminalization_attempts == 0
    assert runner.submit_calls == 2
    assert len(runner.submissions) == 1


async def test_prelaunch_cleanup_progress_requeues_attempt_free_until_launch(
    session, users, worker_settings
) -> None:
    class ProgressiveCleanupRunner(FakeRunner):
        def __init__(self) -> None:
            super().__init__()
            self.cleanup_passes = 2
            self.submit_calls = 0

        async def submit(self, spec: JobSpec) -> RunHandle:
            self.submit_calls += 1
            if self.cleanup_passes:
                self.cleanup_passes -= 1
                raise EvidenceCleanupIncomplete(
                    EvidenceCleanupResult(complete=False, progressed=True)
                )
            return await super().submit(spec)

    runner = ProgressiveCleanupRunner()
    service = make_service(session, runner, worker_settings)
    job = await service.submit(
        session, {"jobs": [{"name": "acme/widget"}]}, submitted_by="dev-contributor"
    )

    for expected_calls in (1, 2):
        await launch_next(service, session)
        await session.refresh(job)
        assert job.status is RunStatus.PENDING
        assert job.attempts == 0
        assert job.terminalization_attempts == 0
        assert runner.submit_calls == expected_calls
        assert runner.submissions == []
        job.available_at = datetime.now(UTC) - timedelta(seconds=1)
        await session.flush()

    launched = await launch_next(service, session)
    assert launched is job
    assert job.status is RunStatus.RUNNING
    assert job.attempts == 1
    assert job.terminalization_attempts == 0
    assert runner.submit_calls == 3
    assert len(runner.submissions) == 1


@pytest.mark.parametrize("provider_blocked", [False, True])
async def test_persistent_prelaunch_cleanup_is_bounded_without_spend(
    session,
    users,
    worker_settings,
    monkeypatch: pytest.MonkeyPatch,
    provider_blocked: bool,
) -> None:
    class PermanentlyBlockedRunner(FakeRunner):
        def __init__(self) -> None:
            super().__init__()
            self.submit_calls = 0
            self.retained = True

        async def submit(self, spec: JobSpec) -> RunHandle:
            self.submit_calls += 1
            raise EvidenceCleanupIncomplete(
                EvidenceCleanupResult(
                    complete=False,
                    progressed=False,
                    provider_blocked=provider_blocked,
                )
            )

    warnings: list[str] = []
    monkeypatch.setattr(
        "ge_worker.service.logger.warning",
        lambda message, *args: warnings.append(message % args),
    )
    runner = PermanentlyBlockedRunner()
    service = make_service(session, runner, worker_settings)
    job = await service.submit(
        session, {"jobs": [{"name": "acme/widget"}]}, submitted_by="dev-contributor"
    )

    for _ in range(job.max_attempts + 2):
        if job.status is not RunStatus.PENDING:
            break
        job.available_at = datetime.now(UTC) - timedelta(seconds=1)
        await session.flush()
        await launch_next(service, session)
        await session.refresh(job)

    assert job.status is RunStatus.FAILED
    assert job.attempts == 0
    assert job.terminalization_attempts == job.max_attempts
    assert job.started_at is None
    assert runner.submit_calls == job.max_attempts
    assert runner.submissions == []
    assert runner.retained
    expected_error = (
        "prior evidence cleanup blocked by provider liveness"
        if provider_blocked
        else "prior evidence cleanup made no progress"
    )
    assert job.last_error == expected_error
    assert any(
        "prelaunch cleanup exhausted automatic retries" in warning
        for warning in warnings
    )
    assert any("janitor or manual remediation" in warning for warning in warnings)


async def test_grading_retry_prelaunch_cleanup_exhaustion_stays_grader_failure(
    session, users, worker_settings, tmp_path
) -> None:
    class PermanentlyBlockedRunner(FakeRunner):
        async def submit(self, spec: JobSpec) -> RunHandle:
            raise EvidenceCleanupIncomplete(
                EvidenceCleanupResult(complete=False, progressed=False)
            )

    runner = PermanentlyBlockedRunner()
    service = make_service(session, runner, worker_settings)
    source = await service.submit(
        session, {"jobs": [{"name": "acme/widget"}]}, submitted_by="dev-contributor"
    )
    source.status = RunStatus.SUCCEEDED
    source.finished_at = datetime.now(UTC)
    trial_name = "widget__retained"
    trial_dir = local_trial_dir(tmp_path / "source-job", source, trial_name)
    (trial_dir / "artifacts").mkdir(parents=True)
    (trial_dir / "config.json").write_text("{}")
    (trial_dir / "result.json").write_text("retained")
    (trial_dir / "artifacts" / "manifest.json").write_text("[]")
    # The worker ships the finished folder (457); a regrade reads only that tree.
    await ship_local_run(session, source, service._services.storage)
    source_trial = Trial(
        trial_id=uuid4(),
        job_id=source.job_id,
        trial_name=trial_name,
        task_name="acme/widget",
        agent_name="nop",
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload={"agent_result": {"completed": True}},
    )
    session.add(Job(job_id=source.job_id, harbor_payload={}, n_total_trials=1))
    session.add(source_trial)
    replacement = await service.submit(
        session, {"jobs": [{"name": "acme/widget"}]}, submitted_by="dev-contributor"
    )
    replacement.retry_of_trial_id = source_trial.trial_id
    replacement.source_evidence_digest = tree_digest(trial_dir)
    await session.flush()

    for _ in range(replacement.max_attempts):
        replacement.available_at = datetime.now(UTC) - timedelta(seconds=1)
        await session.flush()
        await launch_next(service, session)
        await session.refresh(replacement)

    assert replacement.status is RunStatus.FAILED
    assert replacement.failure_stage == "grader"
    assert replacement.failure_reason == "prelaunch_cleanup"
    assert replacement.failure_retryable is True
    assert (replacement.failure_stage, replacement.failure_retryable) != (
        "agent",
        True,
    )
    assert (trial_dir / "result.json").read_text() == "retained"


async def test_interleaved_prelaunch_progress_resets_cleanup_bound(
    session, users, worker_settings
) -> None:
    blocked = EvidenceCleanupResult(
        complete=False, progressed=False, provider_blocked=True
    )
    progress = EvidenceCleanupResult(complete=False, progressed=True)
    sequence = [blocked, progress, blocked, progress, blocked, progress]

    class AlternatingCleanupRunner(FakeRunner):
        def __init__(self) -> None:
            super().__init__()
            self.results = list(sequence)
            self.submit_calls = 0

        async def submit(self, spec: JobSpec) -> RunHandle:
            self.submit_calls += 1
            if self.results:
                raise EvidenceCleanupIncomplete(self.results.pop(0))
            return await super().submit(spec)

    runner = AlternatingCleanupRunner()
    service = make_service(session, runner, worker_settings)
    job = await service.submit(
        session, {"jobs": [{"name": "acme/widget"}]}, submitted_by="dev-contributor"
    )

    observed_attempts: list[int] = []
    for _ in sequence:
        await launch_next(service, session)
        await session.refresh(job)
        observed_attempts.append(job.terminalization_attempts)
        assert job.status is RunStatus.PENDING
        assert job.attempts == 0
        job.available_at = datetime.now(UTC) - timedelta(seconds=1)
        await session.flush()

    launched = await launch_next(service, session)
    assert observed_attempts == [1, 0, 1, 0, 1, 0]
    assert launched is job
    assert job.status is RunStatus.RUNNING
    assert job.attempts == 1
    assert job.terminalization_attempts == 0
    assert runner.submit_calls == len(sequence) + 1
    assert len(runner.submissions) == 1


async def test_missing_harbor_does_not_claim_and_recovers_after_install(
    session, users, worker_settings, tmp_path
) -> None:
    """Worker infrastructure outages must not consume durable job attempts."""
    from ge_core.adapters.local_runner import LocalHarborRunner

    harbor = tmp_path / "late-install" / "harbor"
    local_runner = LocalHarborRunner(tmp_path / "runs", harbor_bin=str(harbor))
    service = make_service(session, local_runner, worker_settings)
    job = await service.submit(
        session, {"jobs": [{"name": "acme/widget"}]}, submitted_by="dev-contributor"
    )

    assert await launch_next(service, session) is None
    await session.refresh(job)
    assert job.status is RunStatus.PENDING
    assert job.attempts == 0

    harbor.parent.mkdir()
    harbor.write_text('#!/bin/sh\ncat "$3" >/dev/null\n')
    harbor.chmod(0o755)
    launched = await launch_next(service, session)

    assert launched is job
    assert job.status is RunStatus.RUNNING
    assert job.attempts == 1
    assert job.workflow_run_id is not None


async def test_runner_unavailable_warning_is_rate_limited_without_delaying_recovery(
    session, users, runner, worker_settings, monkeypatch
) -> None:
    """Readiness is probed every poll, while an outage emits one bounded warning."""

    class TemporarilyUnavailableRunner(FakeRunner):
        def __init__(self) -> None:
            super().__init__()
            self.ready = False
            self.readiness_checks = 0

        async def ensure_ready(self) -> None:
            self.readiness_checks += 1
            if not self.ready:
                raise FileNotFoundError("harbor is not installed")

    unavailable = TemporarilyUnavailableRunner()
    service = make_service(session, unavailable, worker_settings)
    job = await service.submit(
        session, {"jobs": [{"name": "acme/widget"}]}, submitted_by="dev-contributor"
    )

    warnings: list[tuple[str, object]] = []
    monkeypatch.setattr(
        "ge_worker.service.logger.warning",
        lambda message, value: warnings.append((message, value)),
    )
    assert await launch_next(service, session) is None
    assert await launch_next(service, session) is None
    assert await launch_next(service, session) is None

    assert unavailable.readiness_checks == 3
    assert len(warnings) == 1
    assert warnings[0][0] == "runner unavailable; leaving queue untouched: %s"
    assert str(warnings[0][1]) == "harbor is not installed"
    await session.refresh(job)
    assert job.status is RunStatus.PENDING
    assert job.attempts == 0

    unavailable.ready = True
    launched = await launch_next(service, session)

    assert launched is job
    assert unavailable.readiness_checks == 4
    assert job.status is RunStatus.RUNNING
    assert job.attempts == 1


async def test_defensively_refused_selector_is_failed_without_blocking_queue(
    session, users, runner, worker_settings, monkeypatch
) -> None:
    """The claim guard remains fail-closed behind the database invariant."""
    service = make_service(session, runner, worker_settings)
    legacy = await service.submit(
        session, {"jobs": [{"name": "acme/legacy"}]}, submitted_by="dev-contributor"
    )
    legacy.available_at -= timedelta(seconds=1)
    legacy.submitted_at -= timedelta(seconds=1)
    session.add(JobEnv(job_id=legacy.job_id, name="REWARDKIT_JUDGE", value="codex"))
    await session.flush()
    current = await service.submit(
        session, {"jobs": [{"name": "acme/current"}]}, submitted_by="dev-contributor"
    )
    original_refusal = store.refused_job_env_selector_names

    def refuse_one_mapping(env):
        if env == {"REWARDKIT_JUDGE": "codex"}:
            return frozenset({"REWARDKIT_JUDGE"})
        return original_refusal(env)

    monkeypatch.setattr(store, "refused_job_env_selector_names", refuse_one_mapping)

    launched = await launch_next(service, session)

    assert launched is current
    await session.refresh(legacy)
    assert legacy.status is RunStatus.FAILED
    assert legacy.attempts == 0
    assert legacy.started_at is None
    assert legacy.finished_at is not None
    assert "REWARDKIT_JUDGE" in legacy.last_error
    assert "codex" not in legacy.last_error
    # The user's own input: classified so the production failed-job alert skips it.
    assert legacy.failure_reason == "environment_configuration"
    assert legacy.failure_retryable is False
    assert [spec.job_id for spec in runner.submissions] == [current.job_id]


async def test_group_lane_fail_fast_log_has_group_child_lane_and_scrubbed_reason(
    session, users, runner, worker_settings, monkeypatch, caplog
) -> None:
    service = make_service(session, runner, worker_settings)
    job = await service.submit(
        session, {"jobs": [{"name": "acme/widget"}]}, submitted_by="dev-contributor"
    )
    assert await launch_next(service, session) is job
    group_id = uuid4()
    secret = "sk-user-secret"
    observed: list[tuple[UUID, str]] = []

    async def fail_fast(_session, *, source_job, root_reason):
        observed.append((source_job.job_id, root_reason))
        return SimpleNamespace(group_id=group_id, cancelled_job_ids=(uuid4(),))

    monkeypatch.setattr(
        "ge_worker.service.fail_fast_queued_run_group_siblings", fail_fast
    )
    monkeypatch.setattr("ge_worker.service.logger.disabled", False)
    reason = (
        "harbor exited 1: Docker daemon is not running. "
        f"Please start Docker and try again. {secret}"
    )

    async def terminal(handle):
        return handle.model_copy(update={"status": RunStatus.FAILED, "error": reason})

    monkeypatch.setattr(runner, "status", terminal)

    with caplog.at_level(logging.ERROR, logger="ge_worker.service"):
        outcome = await service.poll(session, job)

    assert outcome.status is RunStatus.FAILED
    assert observed == [
        (
            job.job_id,
            "harbor exited 1: Docker daemon is not running. "
            "Please start Docker and try again.",
        )
    ]
    message = caplog.messages[-1]
    assert f"group_id={group_id}" in message
    assert f"child_id={job.job_id}" in message
    assert "lane=docker" in message
    assert "root_reason=harbor exited 1: Docker daemon is not running." in message
    assert secret not in message


async def test_group_lane_fail_fast_ignores_independent_model_failure(
    session, users, runner, worker_settings, monkeypatch
) -> None:
    service = make_service(session, runner, worker_settings)
    job = await service.submit(
        session, {"jobs": [{"name": "acme/widget"}]}, submitted_by="dev-contributor"
    )
    assert await launch_next(service, session) is job

    async def unexpected(*_args, **_kwargs):
        raise AssertionError("independent failure must not cancel group siblings")

    monkeypatch.setattr(
        "ge_worker.service.fail_fast_queued_run_group_siblings", unexpected
    )

    async def terminal(handle):
        return handle.model_copy(
            update={
                "status": RunStatus.FAILED,
                "error": "provider rejected model: authentication failed",
            }
        )

    monkeypatch.setattr(runner, "status", terminal)

    outcome = await service.poll(session, job)

    assert outcome.status is RunStatus.FAILED


async def test_repeated_ticks_never_exceed_global_running_capacity(
    session, users, runner, worker_settings
) -> None:
    settings = worker_settings.model_copy(
        update={"max_launches_per_tick": 4, "max_running_jobs": 2}
    )
    service = make_service(session, runner, settings)
    for _ in range(5):
        await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")

    await drive(service)
    await drive(service)
    assert len(runner.submissions) == 2
    assert (
        await session.scalar(
            sa.select(sa.func.count()).where(JobSubmission.status == RunStatus.RUNNING)
        )
        == 2
    )

    runner.status_value = RunStatus.SUCCEEDED
    await drive(service)
    runner.status_value = RunStatus.RUNNING
    await drive(service)
    assert len(runner.submissions) == 4


async def test_ambiguous_runtimes_warn_once_when_they_exhaust_capacity(
    session, users, worker_settings, monkeypatch
) -> None:
    """An unprovable Harbor stays put, but a wedged queue is operator-visible."""

    class AmbiguousRuntimeRunner(FakeRunner):
        async def runtime_state(self, job_id: UUID) -> RuntimeState:
            return RuntimeState.UNKNOWN

    settings = worker_settings.model_copy(
        update={"max_launches_per_tick": 2, "max_running_jobs": 2}
    )
    runner = AmbiguousRuntimeRunner()
    service = make_service(session, runner, settings)
    for _ in range(3):
        await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")

    warnings: list[tuple[str, tuple[object, ...]]] = []
    monkeypatch.setattr(
        "ge_worker.service.logger.warning",
        lambda message, *values: warnings.append((message, values)),
    )

    await drive(service)
    await drive(service)
    await drive(service)

    assert len(runner.submissions) == 2
    assert await store.pending_count(session) == 1
    assert len(warnings) == 1
    assert warnings[0] == (
        "worker capacity exhausted: running=%d cap=%d pending=%d; "
        "operator action required: inspect RUNNING jobs and restore runner "
        "shutdown proof before recovery",
        (2, 2, 1),
    )

    # A real recovery clears the limiter, so a later independent saturation is
    # visible immediately rather than suppressed by the previous incident.
    runner.status_value = RunStatus.SUCCEEDED
    await drive(service)
    runner.status_value = RunStatus.RUNNING
    await drive(service)
    for _ in range(2):
        await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    await drive(service)
    await drive(service)

    assert len(warnings) == 2


async def test_concurrent_workers_serialize_running_capacity(engine, runner) -> None:
    from ge_core.adapters.factory import build_services

    settings = WorkerSettings(max_launches_per_tick=4, max_running_jobs=2)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    services = replace(
        build_services(Settings(gcpbatch=GcpBatchSettings())), runner=runner
    )
    workers = [JobService(factory, services, settings) for _ in range(2)]
    job_ids = []
    async with factory() as session:
        for _ in range(5):
            job = await store.enqueue(session, harbor_job_config={"jobs": []})
            job_ids.append(job.job_id)
        await session.commit()

    try:
        await asyncio.gather(*(drive(worker) for worker in workers))
        async with factory() as session:
            running = await session.scalar(
                sa.select(sa.func.count()).where(
                    JobSubmission.status == RunStatus.RUNNING
                )
            )
        assert running == 2
        assert len(runner.submissions) == 2
        assert len({spec.job_id for spec in runner.submissions}) == 2
    finally:
        async with engine.begin() as connection:
            await connection.execute(
                sa.delete(JobSubmission).where(JobSubmission.job_id.in_(job_ids))
            )


async def test_capacity_lock_is_released_before_runner_submit(engine) -> None:
    from ge_core.adapters.factory import build_services

    class BlockingRunner(FakeRunner):
        def __init__(self) -> None:
            super().__init__()
            self.started = asyncio.Event()
            self.release = asyncio.Event()

        async def submit(self, spec: JobSpec) -> RunHandle:
            self.started.set()
            await self.release.wait()
            return await super().submit(spec)

    runner = BlockingRunner()
    settings = WorkerSettings(max_launches_per_tick=2, max_running_jobs=2)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    services = replace(
        build_services(Settings(gcpbatch=GcpBatchSettings())), runner=runner
    )
    first = JobService(factory, services, settings)
    second = JobService(factory, services, settings)
    async with factory() as session:
        jobs = [
            await store.enqueue(session, harbor_job_config={"jobs": []})
            for _ in range(3)
        ]
        job_ids = [job.job_id for job in jobs]
        await session.commit()

    first_tick = asyncio.create_task(drive(first))
    started = asyncio.create_task(runner.started.wait())
    try:
        await asyncio.wait(
            {started, first_tick}, timeout=60, return_when=asyncio.FIRST_COMPLETED
        )
        assert started.done(), "first tick did not reach runner.submit"
        # `started` fires after admit() committed both slots, so a second pass that
        # returns proves the lock is free. A held lock blocks forever; 60s is a guard.
        assert await asyncio.wait_for(second.admit(), timeout=60) == []
        assert len(runner.submissions) == 0
    finally:
        started.cancel()
        runner.release.set()
        await first_tick
        async with engine.begin() as connection:
            await connection.execute(
                sa.delete(JobSubmission).where(JobSubmission.job_id.in_(job_ids))
            )


async def test_slow_launch_cancellation_is_attempted_only_once_in_the_tick(
    engine,
) -> None:
    """A cancel committed while `runner.submit` runs reaches `runner.cancel`
    once per tick."""
    from ge_core.adapters.factory import build_services

    class BlockingRunner(FakeRunner):
        """A runner whose `submit` parks until the test releases it."""

        def __init__(self) -> None:
            """Create the `started` and `release` events."""
            super().__init__()
            self.started = asyncio.Event()
            self.release = asyncio.Event()

        async def submit(self, spec: JobSpec) -> RunHandle:
            """Signal `started`, wait for `release`, then submit."""
            self.started.set()
            await self.release.wait()
            return await super().submit(spec)

        async def cancel(self, handle: RunHandle) -> RunHandle:
            """Record the cancelled job and keep the run RUNNING."""
            self.cancellations.append(handle.job_id)
            return handle.model_copy(update={"status": RunStatus.RUNNING})

    runner = BlockingRunner()
    factory = async_sessionmaker(engine, expire_on_commit=False)
    services = replace(
        build_services(Settings(gcpbatch=GcpBatchSettings())), runner=runner
    )
    worker = JobService(factory, services, WorkerSettings())
    async with factory() as session:
        job = await store.enqueue(session, harbor_job_config={"jobs": []})
        job_id = job.job_id
        await session.commit()

    tick = asyncio.create_task(drive(worker))
    started = asyncio.create_task(runner.started.wait())
    try:
        await asyncio.wait(
            {started, tick}, timeout=HANG_GUARD_S, return_when=asyncio.FIRST_COMPLETED
        )
        assert started.done(), "runner.submit was not reached"
        async with factory() as cancel_session:
            # The worker holds no row lock across submit, so NOWAIT answers at once;
            # NullPool and no DDL leave nothing else to wait on, so no guard.
            cancelling = await cancel_session.scalar(
                sa.select(JobSubmission)
                .where(JobSubmission.job_id == job_id)
                .with_for_update(nowait=True)
            )
            assert cancelling is not None
            await request_job_cancellation(cancel_session, cancelling)
        runner.release.set()
        await asyncio.wait_for(tick, timeout=HANG_GUARD_S)
        async with factory() as check:
            finished = await check.get(JobSubmission, job_id)
            assert finished is not None
            assert finished.status is RunStatus.RUNNING
            assert finished.cancel_requested_at is not None
        assert len(runner.submissions) == 1
        assert runner.cancellations == [job_id]
    finally:
        started.cancel()
        runner.release.set()
        if not tick.done():
            tick.cancel()
        with suppress(asyncio.CancelledError):
            await tick
        async with engine.begin() as connection:
            await connection.execute(
                sa.delete(JobSubmission).where(JobSubmission.job_id == job_id)
            )


async def test_a_running_job_is_adopted_not_relaunched(
    session, users, runner, worker_settings
) -> None:
    """The core restart guarantee.

    Harbor's child outlived us (`start_new_session=True`) and is still writing
    results. Re-queueing the job would start a *second* Harbor process against
    the same output directory; adopting it costs one poll interval.
    """
    service = make_service(session, runner, worker_settings)
    await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    launched = await launch_next(service, session)
    assert len(runner.submissions) == 1

    # The process dies; a new one's workflow finds the row RUNNING with a handle.
    await session.flush()
    fresh = make_service(session, runner, worker_settings)
    await drive(fresh)

    await session.refresh(launched)
    assert launched.status is RunStatus.RUNNING
    # The whole point: no second launch.
    assert len(runner.submissions) == 1
    assert launched.workflow_run_id is not None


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


async def test_a_checkpointed_capacity_failure_survives_a_restart(
    session, users, worker_settings
) -> None:
    """The terminal checkpoint carries the runner's classification (PR 210 r2).

    Without it the resumed job reports `run_result_missing` and loses the
    provider's reason, which is what the delayed capacity retry keys on.
    182: capacity_unavailable is in the retry-policy registry, so the
    checkpointed retryable=True survives the restart too.
    """
    crashing = _CapacityClassifyingRunner()
    service = make_service(session, crashing, worker_settings)
    await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    job = await launch_next(service, session)
    assert job is not None

    # Terminal is observed and checkpointed; the process dies during collect.
    crashing.collect_error = RuntimeError("worker died before bookkeeping")
    outcome = await service.poll(session, job)
    assert outcome.status is RunStatus.RUNNING
    assert job.terminal_status is RunStatus.FAILED
    assert job.failure_reason == "capacity_unavailable"

    # A brand-new service: the handle exists only as columns from here on.
    fresh_runner = FakeRunner(result=job_result([]))
    fresh = make_service(session, fresh_runner, worker_settings)
    outcome = await fresh.poll(session, job)

    assert outcome.status is RunStatus.FAILED
    assert fresh_runner.submissions == []
    assert job.failure_reason == "capacity_unavailable"
    assert job.failure_stage == "agent"
    assert job.failure_retryable is True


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


async def test_a_source_only_regrade_checkpoint_survives_a_restart(
    session, users, worker_settings
) -> None:
    """A replacement keeps grader-stage classification across terminal recovery."""
    crashing = _TransportClassifyingRunner()
    service = make_service(session, crashing, worker_settings)
    source = await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    source.status = RunStatus.FAILED
    replacement = await service.submit(
        session, {"jobs": []}, submitted_by="dev-contributor"
    )
    replacement.source_agent_job_id = source.job_id
    await session.flush()
    job = await launch_next(service, session)
    assert job is not None and job.job_id == replacement.job_id
    assert job.retry_of_trial_id is None

    crashing.collect_error = RuntimeError("worker died before bookkeeping")
    outcome = await service.poll(session, job)
    assert outcome.status is RunStatus.RUNNING
    assert job.terminal_status is RunStatus.FAILED
    assert (job.failure_stage, job.failure_reason, job.failure_retryable) == (
        "grader",
        "runner_transport",
        True,
    )

    await session.flush()
    await session.refresh(job)
    fresh_runner = FakeRunner(result=job_result([]))
    fresh = make_service(session, fresh_runner, worker_settings)
    outcome = await fresh.poll(session, job)
    assert outcome.status is RunStatus.FAILED
    assert fresh_runner.submissions == []
    assert (job.failure_stage, job.failure_reason, job.failure_retryable) == (
        "grader",
        "runner_transport",
        False,
    )


async def test_a_new_process_finds_the_handle_in_the_database_not_in_memory(
    session, users, runner, worker_settings
) -> None:
    """`poll` rebuilds the `RunHandle` from columns.

    There is no in-process state to lose, which is exactly what makes the
    resume path work rather than merely exist.
    """
    service = make_service(session, runner, worker_settings)
    await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    job = await launch_next(service, session)

    # A brand-new service, as after a deploy. It has never seen this job.
    fresh_runner = FakeRunner()
    fresh_runner.status_value = RunStatus.SUCCEEDED
    fresh = make_service(session, fresh_runner, worker_settings)

    outcome = await fresh.poll(session, job)
    assert outcome.status is RunStatus.SUCCEEDED
    assert fresh_runner.submissions == []


# --------------------------------------------------------------------------
# interrupted launches
# --------------------------------------------------------------------------


async def test_an_interrupted_launch_returns_the_job_to_the_queue(
    session, users, runner, worker_settings
) -> None:
    """A worker killed mid-launch must not take the job with it."""
    service = make_service(session, runner, worker_settings)
    await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    job = await launch_next(service, session)
    assert job is not None
    # The launch died before `record_handle`: a reservation with no handle.
    job.external_ref = None
    job.output_dir = None
    await session.commit()

    await service.recover_launch(job.job_id, job.workflow_run_id)

    await session.refresh(job)
    assert job.status is RunStatus.PENDING
    assert job.last_error == "launch interrupted; returned to the queue"


async def test_cancel_requested_job_is_never_claimed_for_launch(session, users) -> None:
    job = await store.enqueue(
        session,
        harbor_job_config={"jobs": []},
        submitted_by="dev-contributor",
    )
    job.cancel_requested_at = datetime.now(UTC)
    await session.flush()

    assert await claim(session) is None


async def test_cancel_intent_survives_worker_crash_without_duplicate_spend(
    session, users, runner, worker_settings
) -> None:
    """Lease recovery must finish cancellation, never launch Harbor again."""
    service = make_service(session, runner, worker_settings)
    await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    job = await launch_next(service, session)
    assert job is not None
    attempts = job.attempts

    # The API committed intent, then the worker that owned this lease died.
    job.cancel_requested_at = datetime.now(UTC)
    await session.flush()

    await drive(service)

    await session.refresh(job)
    assert job.status is RunStatus.CANCELLED
    assert job.attempts == attempts
    assert len(runner.submissions) == 1
    assert runner.cancellations == [job.job_id]
    assert runner.discarded == [job.job_id]


async def test_cancel_intent_after_reservation_prevents_first_launch(
    session, users, runner, worker_settings
) -> None:
    """A cancel committed during pre-launch IO closes the final launch race."""
    service = make_service(session, runner, worker_settings)
    await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    claimed = await claim(session)
    assert claimed is not None
    claimed.cancel_requested_at = datetime.now(UTC)
    await session.flush()

    assert claimed.workflow_run_id is not None
    await service.claim_and_launch(
        session, claimed_job=claimed, run_id=claimed.workflow_run_id
    )

    assert claimed.status is RunStatus.CANCELLED
    assert runner.submissions == []
    assert runner.discarded == [claimed.job_id]


async def test_cancel_intent_recovers_a_crash_before_handle_persistence(
    session, users, runner, worker_settings
) -> None:
    """A dead pre-launch reservation is cleaned up without spending an attempt."""
    service = make_service(session, runner, worker_settings)
    await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    job = await claim(session)
    assert job is not None
    job.cancel_requested_at = datetime.now(UTC)
    await session.flush()

    await drive(service)

    await session.refresh(job)
    assert job.status is RunStatus.CANCELLED
    assert runner.submissions == []
    assert runner.cancellations == []
    assert runner.discarded == [job.job_id]


async def test_unknown_cancelled_reservation_remains_retryable_until_inactive(
    session, users, worker_settings
) -> None:
    """Unknown is fail-closed, but cannot starve the cancellation lane."""

    class EventuallyInactiveRunner(FakeRunner):
        def __init__(self) -> None:
            super().__init__()
            self.probes = 0

        async def runtime_state(self, job_id: UUID) -> str:
            self.probes += 1
            return "unknown" if self.probes == 1 else "inactive"

    runner = EventuallyInactiveRunner()
    service = make_service(session, runner, worker_settings)
    await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    job = await claim(session)
    assert job is not None
    attempts = job.attempts
    job.cancel_requested_at = datetime.now(UTC)
    await session.flush()

    await drive(service)
    await session.refresh(job)
    assert job.status is RunStatus.RUNNING
    assert runner.discarded == []

    # Once the durable retry delay expires, the dedicated lane sees the
    # no-handle request even while its defensive lease is still live.
    job.available_at = datetime.now(UTC) - timedelta(seconds=1)
    await session.flush()
    await drive(service)
    await session.refresh(job)
    assert job.status is RunStatus.CANCELLED
    assert job.attempts == attempts
    assert runner.submissions == []
    assert runner.discarded == [job.job_id]


@pytest.mark.parametrize(
    ("runtime_state", "expected_status", "cancel_calls"),
    [
        ("active", RunStatus.CANCELLED, 1),
        ("inactive", RunStatus.RUNNING, 0),
        ("unknown", RunStatus.RUNNING, 0),
        ("invalid-runtime-state", RunStatus.RUNNING, 0),
    ],
)
async def test_string_runtime_states_preserve_fail_closed_cancellation(
    session, users, worker_settings, runtime_state, expected_status, cancel_calls
) -> None:
    class StringStateRunner(FakeRunner):
        async def runtime_state(self, job_id: UUID) -> str:
            return runtime_state

    runner = StringStateRunner()
    service = make_service(session, runner, worker_settings)
    await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    job = await launch_next(service, session)
    assert job is not None
    job.cancel_requested_at = datetime.now(UTC)
    await session.flush()

    outcome = await service.poll(session, job)

    assert outcome.status is expected_status
    assert len(runner.cancellations) == cancel_calls
    assert len(runner.submissions) == 1
    if runtime_state in ("inactive", "unknown", "invalid-runtime-state"):
        assert runner.discarded == []
        assert job.workflow_run_id is not None
    else:
        assert runner.discarded == [job.job_id]


async def test_cancel_after_runtime_completion_preserves_paid_trials(
    session, users, worker_settings
) -> None:
    """A late cancel cannot discard results Harbor already completed."""

    class CompletedRunner(FakeRunner):
        async def runtime_state(self, job_id: UUID) -> RuntimeState:
            return RuntimeState.INACTIVE

        def read_handle(self, job_id: UUID) -> RunHandle:
            return RunHandle(
                job_id=job_id,
                status=RunStatus.SUCCEEDED,
                external_ref="  4242 \t",
            )

        async def collect(self, handle: RunHandle) -> dict[str, Any]:
            assert handle.external_ref == "4242"
            return await super().collect(handle)

    runner = CompletedRunner()
    runner.status_value = RunStatus.SUCCEEDED
    service = make_service(session, runner, worker_settings)
    await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    job = await launch_next(service, session)
    assert job is not None
    job.cancel_requested_at = datetime.now(UTC)
    await session.flush()

    outcome = await service.poll(session, job)

    assert outcome.status is RunStatus.SUCCEEDED
    assert job.status is RunStatus.SUCCEEDED
    assert job.external_ref == "4242"
    assert runner.cancellations == []
    assert runner.discarded == [job.job_id]
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(Trial)
            .where(Trial.job_id == job.job_id)
        )
        == 1
    )


async def test_a_remote_lanes_async_handle_and_cleanup_are_awaited(
    session, users, worker_settings
) -> None:
    """SN-U10: a remote runner reads its handle row and deletes its secret with
    coroutines; the worker awaits both rather than running them off-loop."""

    class RowBackedRunner(FakeRunner):
        """A runner whose handle is only a row: nothing live, a settled handle."""

        async def runtime_state(self, job_id: UUID) -> RuntimeState:
            """Nothing is live."""
            return RuntimeState.INACTIVE

        async def read_handle(self, job_id: UUID) -> RunHandle:
            """The settled handle its row records."""
            return RunHandle(
                job_id=job_id, status=RunStatus.SUCCEEDED, external_ref="4242"
            )

        async def discard_secrets(self, job_id: UUID) -> EvidenceCleanupResult:
            """Record the discard and report it complete."""
            self.discarded.append(job_id)
            return EvidenceCleanupResult(complete=True, progressed=True)

    runner = RowBackedRunner()
    runner.status_value = RunStatus.SUCCEEDED
    service = make_service(session, runner, worker_settings)
    await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    job = await launch_next(service, session)
    assert job is not None
    job.cancel_requested_at = datetime.now(UTC)
    await session.flush()

    outcome = await service.poll(session, job)

    assert outcome.status is RunStatus.SUCCEEDED
    assert job.external_ref == "4242"
    assert runner.discarded == [job.job_id]


@pytest.mark.parametrize("lane", ["gcpbatch", "docker"])
async def test_ingest_reads_tasks_from_the_store_and_a_local_root_only_locally(
    session, users, worker_settings, monkeypatch, lane
) -> None:
    """SN-U11: every lane's ingest gets the task store, so verifier details never
    depend on a cached bundle; only a local lane's own disk holds a wrapper task."""
    from unittest.mock import AsyncMock

    import ge_worker.service as worker_service
    from ge_core.ports.gateway_route import GatewayUsage

    seen: dict[str, object] = {}
    real = worker_service.ingest_job_result

    async def spy(*args, **kwargs):
        """Record the ingest's keyword arguments, then ingest."""
        seen.update(kwargs)
        return await real(*args, **kwargs)

    monkeypatch.setattr(worker_service, "ingest_job_result", spy)
    runner = FakeRunner(result=job_result([trial_result()]))
    service = make_service(session, runner, worker_settings)
    monkeypatch.setattr(service, "_runner_for", lambda job, **kwargs: runner)
    judge = GatewayUsage(
        requests=3, prompt_tokens=40, completion_tokens=8, spend_usd=0.07
    )
    judge_usage = AsyncMock(return_value=judge)
    monkeypatch.setattr(service, "_judge_usage", judge_usage)
    await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    job = await launch_next(service, session)
    assert job is not None
    move_to_lane(job, lane)
    await session.flush()
    runner.status_value = RunStatus.SUCCEEDED

    await service.poll(session, job)

    assert seen["task_storage"] is service._services.storage
    local_root = service._services.settings.bundle_root
    assert seen["task_bundle_root"] == (None if lane == "gcpbatch" else local_root)
    # Ingest also gets the judge key's reading, kept apart from the agent's (TM-26).
    judge_usage.assert_awaited_once_with(session, job)
    assert seen["judge_usage"] is judge


async def test_cancel_rehydrates_terminal_result_without_database_external_ref(
    session, users, worker_settings
) -> None:
    class CompletedRunner(FakeRunner):
        async def runtime_state(self, job_id: UUID) -> RuntimeState:
            return RuntimeState.INACTIVE

        def read_handle(self, job_id: UUID) -> RunHandle:
            return RunHandle(
                job_id=job_id,
                status=RunStatus.SUCCEEDED,
                external_ref="4242",
            )

        async def collect(self, handle: RunHandle) -> dict[str, Any]:
            assert handle.external_ref == "4242"
            return await super().collect(handle)

    runner = CompletedRunner()
    runner.status_value = RunStatus.SUCCEEDED
    service = make_service(session, runner, worker_settings)
    await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    job = await launch_next(service, session)
    assert job is not None
    job.external_ref = None
    job.cancel_requested_at = datetime.now(UTC)
    await session.flush()

    outcome = await service.poll(session, job)

    assert outcome.status is RunStatus.SUCCEEDED
    assert job.status is RunStatus.SUCCEEDED
    assert job.external_ref == "4242"
    assert runner.cancellations == []
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(Trial)
            .where(Trial.job_id == job.job_id)
        )
        == 1
    )


async def test_cancel_result_that_won_the_signal_race_is_ingested(
    session, users, worker_settings
) -> None:
    class RacingRunner(FakeRunner):
        async def runtime_state(self, job_id: UUID) -> RuntimeState:
            return RuntimeState.ACTIVE

        async def cancel(self, handle: RunHandle) -> RunHandle:
            return handle.model_copy(update={"status": RunStatus.SUCCEEDED})

    runner = RacingRunner()
    service = make_service(session, runner, worker_settings)
    await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    job = await launch_next(service, session)
    assert job is not None
    job.cancel_requested_at = datetime.now(UTC)
    await session.flush()

    outcome = await service.poll(session, job)

    assert outcome.status is RunStatus.SUCCEEDED
    assert job.status is RunStatus.SUCCEEDED


async def test_cancelled_run_ingests_completed_paid_trials(
    session, users, worker_settings
) -> None:
    """Cancellation keeps every completed trial Harbor made collectible."""

    class PartiallyCompletedRunner(FakeRunner):
        async def runtime_state(self, job_id: UUID) -> RuntimeState:
            return RuntimeState.ACTIVE

    runner = PartiallyCompletedRunner()
    service = make_service(session, runner, worker_settings)
    await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    job = await launch_next(service, session)
    assert job is not None
    job.cancel_requested_at = datetime.now(UTC)
    await session.flush()

    outcome = await service.poll(session, job)

    assert outcome.status is RunStatus.CANCELLED
    assert job.status is RunStatus.CANCELLED
    assert outcome.ingested is not None
    assert outcome.ingested.n_trials == 1
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(Trial)
            .where(Trial.job_id == job.job_id)
        )
        == 1
    )


async def test_cancel_defers_when_persisted_handle_cannot_be_rehydrated(
    session, users, worker_settings
) -> None:
    class CorruptHandleRunner(FakeRunner):
        async def runtime_state(self, job_id: UUID) -> RuntimeState:
            return RuntimeState.INACTIVE

        def read_handle(self, job_id: UUID) -> RunHandle:
            raise ValueError("corrupt handle")

    runner = CorruptHandleRunner()
    service = make_service(session, runner, worker_settings)
    await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    job = await launch_next(service, session)
    assert job is not None
    job.external_ref = None
    job.cancel_requested_at = datetime.now(UTC)
    await session.flush()

    outcome = await service.poll(session, job)

    assert outcome.status is RunStatus.RUNNING
    assert job.workflow_run_id is not None
    assert runner.discarded == []


@pytest.mark.parametrize(
    ("invalid_handle", "external_ref"),
    [
        ("wrong-job", "9999"),
        ("no-ref", None),
        ("blank-ref", ""),
        ("whitespace-ref", "  \t "),
    ],
)
async def test_cancel_rejects_identity_invalid_durable_handle(
    session, users, worker_settings, invalid_handle, external_ref
) -> None:
    class InvalidHandleRunner(FakeRunner):
        async def runtime_state(self, job_id: UUID) -> RuntimeState:
            return RuntimeState.INACTIVE

        def read_handle(self, job_id: UUID) -> RunHandle:
            return RunHandle(
                job_id=uuid4() if invalid_handle == "wrong-job" else job_id,
                status=RunStatus.SUCCEEDED,
                external_ref=external_ref,
            )

    runner = InvalidHandleRunner()
    service = make_service(session, runner, worker_settings)
    await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    job = await launch_next(service, session)
    assert job is not None
    job.external_ref = None
    job.output_dir = None
    job.cancel_requested_at = datetime.now(UTC)
    await session.flush()

    outcome = await service.poll(session, job)

    assert outcome.status is RunStatus.RUNNING
    assert job.status is RunStatus.RUNNING
    assert job.external_ref is None
    assert job.workflow_run_id is not None
    assert runner.discarded == []


async def test_cancelled_terminal_ingest_failure_is_bounded_and_never_relaunched(
    session, users, worker_settings
) -> None:
    class CompletedRunner(FakeRunner):
        async def runtime_state(self, job_id: UUID) -> RuntimeState:
            return RuntimeState.INACTIVE

    runner = CompletedRunner()
    runner.status_value = RunStatus.SUCCEEDED
    runner.collect_error = RuntimeError("corrupt result")
    service = make_service(session, runner, worker_settings)
    await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    job = await launch_next(service, session)
    assert job is not None
    job.cancel_requested_at = datetime.now(UTC)
    await session.flush()

    for _ in range(job.max_attempts):
        await service.poll(session, job)

    assert job.status is RunStatus.FAILED
    assert len(runner.submissions) == 1
    assert "ingest failed" in (job.last_error or "")


@pytest.mark.parametrize("terminal_status", [RunStatus.SUCCEEDED, RunStatus.FAILED])
@pytest.mark.parametrize("failure_stage", ["collect", "ingest"])
async def test_terminal_processing_retry_never_relaunches_paid_work(
    session,
    users,
    worker_settings,
    monkeypatch,
    terminal_status,
    failure_stage,
) -> None:
    """A restart retries the durable result, never the completed Harbor run."""
    from ge_worker import service as service_module

    class OnceFailingRunner(FakeRunner):
        def __init__(self) -> None:
            super().__init__(result=job_result([trial_result()]))
            self.collect_calls = 0

        async def collect(self, handle: RunHandle) -> dict[str, Any]:
            self.collect_calls += 1
            if failure_stage == "collect" and self.collect_calls == 1:
                raise RuntimeError("transient collect failure")
            return await super().collect(handle)

    runner = OnceFailingRunner()
    runner.status_value = terminal_status
    if failure_stage == "ingest":
        real_ingest = service_module.ingest_job_result
        ingest_calls = 0

        async def ingest_once(*args, **kwargs):
            nonlocal ingest_calls
            ingest_calls += 1
            if ingest_calls == 1:
                # A real database error leaves PostgreSQL's transaction
                # aborted; recovery must rollback and reacquire the durable
                # terminal lease before recording its retry bookkeeping.
                await args[0].execute(sa.text("SELECT 1 / 0"))
            return await real_ingest(*args, **kwargs)

        monkeypatch.setattr(service_module, "ingest_job_result", ingest_once)

    service = make_service(session, runner, worker_settings)
    await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    job = await launch_next(service, session)
    assert job is not None

    first = await service.poll(session, job)
    await session.commit()

    assert first.status is RunStatus.RUNNING
    assert job.status is RunStatus.RUNNING
    assert job.terminal_status is terminal_status
    if failure_stage == "collect":
        assert "transient collect failure" in job.last_error
    assert len(runner.submissions) == 1

    # A committed retry heartbeat belongs to this worker until its lease
    # expires; a restarted worker may take over only after that fence.
    await session.commit()
    restarted = make_service(session, runner, worker_settings)
    await drive(restarted)
    await session.refresh(job)

    assert job.status is terminal_status
    assert len(runner.submissions) == 1
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(Trial)
            .where(Trial.job_id == job.job_id)
        )
        == 1
    )


async def test_later_terminal_failure_cannot_rollback_an_earlier_terminal_job(
    session, users, worker_settings
) -> None:
    """Each irreversible terminal pass owns an independent DB boundary."""

    class SecondCollectFails(FakeRunner):
        def __init__(self) -> None:
            super().__init__(result=job_result([trial_result()]))
            self.collect_calls = 0

        async def collect(self, handle: RunHandle) -> dict[str, Any]:
            self.collect_calls += 1
            if self.collect_calls == 2:
                raise RuntimeError("second result is temporarily unreadable")
            return await super().collect(handle)

    runner = SecondCollectFails()
    watcher = RecordingTrialWatcher()
    service = make_service(session, runner, worker_settings, trial_watcher=watcher)
    first = await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    second = await service.submit(session, {"jobs": []}, submitted_by="dev-lab")
    assert first.job_id != second.job_id
    first.submitted_at = datetime.now(UTC) - timedelta(seconds=1)
    second.submitted_at = datetime.now(UTC)
    for job in (first, second):
        job.status = RunStatus.RUNNING
        job.external_ref = "4242"
        job.output_dir = f"/tmp/ge-runs/{job.job_id}/jobs/{job.job_id}"
        job.terminal_status = RunStatus.SUCCEEDED
    await session.commit()

    await drive(service)
    await _drain_live_previews(service)
    await session.refresh(first)
    await session.refresh(second)

    assert first.status is RunStatus.SUCCEEDED
    assert second.status is RunStatus.RUNNING
    assert second.terminalization_attempts == 1
    assert watcher.retired == [Path(first.output_dir)]
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(Trial)
            .where(Trial.job_id == first.job_id)
        )
        == 1
    )


async def test_schema_ingest_error_parks_completed_job_and_stops_worker(
    session, users, runner, worker_settings, monkeypatch, caplog
) -> None:
    async def stale_ingest(*_args, **_kwargs):
        raise sa.exc.ProgrammingError(
            "SELECT missing_column FROM trials",
            {},
            RuntimeError("column does not exist"),
        )

    monkeypatch.setattr("ge_worker.service.ingest_job_result", stale_ingest)
    monkeypatch.setattr("ge_worker.service.logger.disabled", False)
    service = make_service(session, runner, worker_settings)
    await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    job = await launch_next(service, session)
    assert job is not None
    runner.status_value = RunStatus.SUCCEEDED

    with (
        caplog.at_level(logging.ERROR, logger="ge_worker.service"),
        pytest.raises(WorkerRestartRequired, match="ProgrammingError"),
    ):
        await service.poll(session, job)
    await session.refresh(job)

    assert job.status is RunStatus.RUNNING
    assert job.terminal_status is RunStatus.SUCCEEDED
    assert job.terminalization_attempts == 1
    assert "column does not exist" in (job.last_error or "")
    assert len(runner.submissions) == 1
    assert [r for r in caplog.records if r.name == "ge_worker.service"] == []

    monkeypatch.setattr("ge_worker.service.ingest_job_result", real_ingest_job_result)
    assert await drive(service) == 1
    await session.refresh(job)

    assert job.status is RunStatus.SUCCEEDED
    assert len(runner.submissions) == 1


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


async def test_missing_success_result_is_bounded_without_relaunch(
    session, users, worker_settings, tmp_path
) -> None:
    runner = FakeRunner()
    service = make_service(session, runner, worker_settings)
    await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    job = await launch_next(service, session)
    assert job is not None

    output = tmp_path / "output"
    trial = output / "preview-trial"
    (trial / "agent").mkdir(parents=True)
    (trial / "config.json").write_text(
        json.dumps({"agent": {"name": "codex", "model_name": "gpt-5.2"}})
    )
    job.output_dir = str(output)
    await service.poll(session, job)
    await _drain_live_previews(service)
    assert read_meta(trial).state is LiveStreamState.RUNNING

    runner.status_value = RunStatus.SUCCEEDED
    runner.collect_error = FileNotFoundError("result.json is not published")

    await service.poll(session, job)
    await session.commit()
    await session.flush()
    assert await claim(session) is None
    for _ in range(job.max_attempts + 1):
        await session.commit()
        await drive(service)
    await session.refresh(job)

    assert job.status is RunStatus.FAILED
    assert len(runner.submissions) == 1
    assert "wrote no result" in (job.last_error or "")
    meta = read_meta(trial)
    assert meta is not None and meta.state is LiveStreamState.FAILED
    assert meta.detail == "authoritative trajectory is unavailable"


async def test_tick_attempts_a_deferred_cancellation_only_once(
    session, users, worker_settings
) -> None:
    """A run whose ingest fails spends one attempt and is not launched again."""

    class CompletedRunner(FakeRunner):
        async def runtime_state(self, job_id: UUID) -> RuntimeState:
            return RuntimeState.INACTIVE

    runner = CompletedRunner()
    runner.status_value = RunStatus.SUCCEEDED
    runner.collect_error = RuntimeError("corrupt result")
    service = make_service(session, runner, worker_settings)
    await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    job = await launch_next(service, session)
    assert job is not None
    job.cancel_requested_at = datetime.now(UTC)
    job.cancellation_started_at = datetime.now(UTC)
    await session.flush()

    touched = await drive(service)

    assert touched == 2  # The cancel stops at the proof; terminalize then tries once.
    assert job.status is RunStatus.RUNNING
    assert job.terminalization_attempts == 1
    assert len(runner.submissions) == 1


async def test_new_pending_cancellation_bypasses_queue_retry_delay(
    session, users, worker_settings
) -> None:
    """Backoff schedules retries, never a first request that has spent nothing."""
    runner = FakeRunner()
    service = make_service(session, runner, worker_settings)
    job = await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    job.available_at = datetime.now(UTC) + timedelta(hours=1)
    job.cancel_requested_at = datetime.now(UTC)
    await session.flush()

    await drive(service)

    assert job.status is RunStatus.CANCELLED
    assert runner.submissions == []


@pytest.mark.parametrize("runtime_state", ["active", "unknown"])
async def test_expired_lease_does_not_relaunch_a_residual_runtime(
    session, users, worker_settings, runtime_state
) -> None:
    """A stale worker lease is not proof that Harbor stopped spending."""

    class ResidualRuntimeRunner(FakeRunner):
        async def runtime_state(self, job_id: UUID) -> str:
            return runtime_state

    runner = ResidualRuntimeRunner()
    service = make_service(session, runner, worker_settings)
    await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    job = await launch_next(service, session)
    attempts = job.attempts
    await session.flush()

    await drive(service)

    await session.refresh(job)
    assert job.status is RunStatus.RUNNING
    assert job.attempts == attempts
    assert len(runner.submissions) == 1


async def test_expired_post_submit_crash_rehydrates_handle_and_ingests_once(
    session, users, worker_settings
) -> None:
    """A durable local handle must win over an empty database handle."""

    class DurableHandleRunner(FakeRunner):
        def __init__(self) -> None:
            super().__init__(result=job_result([trial_result()]))
            self.handle: RunHandle | None = None
            self.runtime = RuntimeState.ACTIVE

        async def submit(self, spec: JobSpec) -> RunHandle:
            self.handle = await super().submit(spec)
            return self.handle

        def read_handle(self, job_id: UUID) -> RunHandle | None:
            assert self.handle is None or self.handle.job_id == job_id
            return self.handle

        async def runtime_state(self, job_id: UUID) -> RuntimeState:
            return self.runtime

        async def status(self, handle: RunHandle) -> RunHandle:
            status = (
                RunStatus.RUNNING
                if self.runtime is RuntimeState.ACTIVE
                else RunStatus.SUCCEEDED
            )
            return handle.model_copy(update={"status": status})

    runner = DurableHandleRunner()
    service = make_service(session, runner, worker_settings)
    await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    job = await launch_next(service, session)
    assert job is not None

    # Simulate a process crash after LocalHarborRunner wrote handle.json but
    # before record_handle's transaction committed.
    job.external_ref = None
    job.output_dir = None
    await session.flush()

    await drive(service)
    await session.refresh(job)
    assert job.status is RunStatus.RUNNING
    assert job.external_ref == "4242"
    assert len(runner.submissions) == 1

    runner.runtime = RuntimeState.INACTIVE
    await drive(service)
    await session.refresh(job)

    assert job.status is RunStatus.SUCCEEDED
    assert len(runner.submissions) == 1
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(Trial)
            .where(Trial.job_id == job.job_id)
        )
        == 1
    )


async def test_real_supervisor_handle_recovers_fast_result_after_launcher_sigkill(
    session, users, worker_settings, tmp_path
) -> None:
    """Restart recovery ingests the first run and never submits it twice."""
    marker = tmp_path / "invocations"
    result_payload = json.dumps(job_result([trial_result()]))
    harbor = tmp_path / "harbor"
    harbor.write_text(
        f"""#!{sys.executable}
import json
import pathlib
import sys
import yaml

args = sys.argv[1:]
config = yaml.safe_load(pathlib.Path(args[args.index("-c") + 1]).read_text())
with pathlib.Path({str(marker)!r}).open("a") as stream:
    stream.write("x")
output = pathlib.Path(config["jobs_dir"]) / config["job_name"]
output.mkdir(parents=True, exist_ok=True)
(output / "result.json").write_text({result_payload!r})
"""
    )
    harbor.chmod(0o755)
    work_dir = tmp_path / "work"
    runner = LocalHarborRunner(work_dir, harbor_bin=str(harbor))
    service = make_service(session, runner, worker_settings)
    job = await service.submit(
        session,
        {"agents": [{"name": "nop"}]},
        submitted_by="dev-contributor",
    )
    job.status = RunStatus.RUNNING
    job.attempts = 1
    await session.flush()
    spec = JobSpec(job_id=job.job_id, harbor_job_config=job.harbor_job_config)
    launcher = textwrap.dedent(
        f"""\
        import os
        import signal
        from ge_core.adapters.local_runner import LocalHarborRunner
        from ge_core.ports.runner import JobSpec

        runner = LocalHarborRunner({str(work_dir)!r}, harbor_bin={str(harbor)!r})
        runner._write_handle = lambda handle: os.kill(os.getpid(), signal.SIGKILL)
        runner._submit_sync(JobSpec.model_validate_json({spec.model_dump_json()!r}))
        """
    )
    launched = subprocess.Popen([sys.executable, "-c", launcher])
    assert launched.wait(timeout=5) == -signal.SIGKILL
    exit_code = runner.job_dir(job.job_id) / "exit_code"
    deadline = asyncio.get_running_loop().time() + 5
    while not exit_code.exists():
        if asyncio.get_running_loop().time() >= deadline:
            raise AssertionError("supervisor did not finish the fast Harbor run")
        await asyncio.sleep(0.01)

    await drive(service)  # recovery stops at the proof
    await drive(service)  # terminalize
    await session.refresh(job)

    assert job.status is RunStatus.SUCCEEDED
    assert marker.read_text() == "x"
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(Trial)
            .where(Trial.job_id == job.job_id)
        )
        == 1
    )


@pytest.mark.parametrize(
    ("handle_failure", "external_ref"),
    [
        ("malformed", "9999"),
        ("wrong-job", "9999"),
        ("blank-ref", ""),
        ("whitespace-ref", " \n "),
    ],
)
async def test_invalid_durable_handle_blocks_expired_lease_relaunch(
    session, users, worker_settings, handle_failure, external_ref
) -> None:
    class InvalidHandleRunner(FakeRunner):
        async def runtime_state(self, job_id: UUID) -> RuntimeState:
            return RuntimeState.INACTIVE

        def read_handle(self, job_id: UUID) -> RunHandle:
            if handle_failure == "malformed":
                raise ValueError("malformed handle")
            return RunHandle(
                job_id=uuid4() if handle_failure == "wrong-job" else job_id,
                status=RunStatus.RUNNING,
                external_ref=external_ref,
            )

    runner = InvalidHandleRunner()
    service = make_service(session, runner, worker_settings)
    await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    job = await launch_next(service, session)
    assert job is not None
    job.external_ref = None
    job.output_dir = None
    await session.flush()

    await drive(service)
    await session.refresh(job)

    assert job.status is RunStatus.RUNNING
    assert job.external_ref is None
    assert len(runner.submissions) == 1


async def test_an_exhausted_job_fails_instead_of_looping(
    session, users, runner, worker_settings
) -> None:
    """A job that has burned its attempts is failed, not retried forever."""
    service = make_service(session, runner, worker_settings)
    await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    job = await launch_next(service, session)
    assert job is not None

    job.attempts = worker_settings.max_attempts
    job.external_ref = None
    job.output_dir = None
    await session.commit()

    await service.recover_launch(job.job_id, job.workflow_run_id)
    await session.refresh(job)
    assert job.status is RunStatus.FAILED
    assert job.failure_reason == "runner_transport"


@pytest.mark.parametrize("kind", ["validity_gate", "trial_analyze"])
@pytest.mark.parametrize("operation", ["nack", "fail_unstarted"])
async def test_unsupported_job_kinds_never_record_retryable_failures(
    session, users, kind, operation
) -> None:
    job = await store.enqueue(
        session,
        harbor_job_config={"jobs": []},
        submitted_by="dev-contributor",
        kind=kind,
        max_attempts=1,
    )
    claimed = await claim(session, kinds=[kind])
    assert claimed is job

    fail = store.nack if operation == "nack" else store.fail_unstarted_launch
    await fail(
        session,
        job,
        error="transport failed",
        failure_stage="agent",
        failure_reason="runner_transport",
        failure_retryable=True,
    )

    assert job.status is RunStatus.FAILED
    assert job.failure_retryable is False


async def test_a_run_that_lost_the_row_cannot_act_on_it(
    session, users, runner, worker_settings
) -> None:
    """The owning chain is what stops two workflows finishing the same job.

    Without it, a terminated chain's late activity acts on work its replacement
    has taken over -- and the symptom appears much later, somewhere else.
    """
    service = make_service(session, runner, worker_settings)
    await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    job = await launch_next(service, session)
    assert job is not None
    runner.status_value = RunStatus.SUCCEEDED
    await session.commit()

    with pytest.raises(store.StaleRun):
        store.require_run(job, "a-terminated-chain")
    assert not await service.poll_once(job.job_id, "a-terminated-chain")
    assert not await service.bind(job.job_id, "a-terminated-chain")
    await session.refresh(job)
    assert job.status is RunStatus.RUNNING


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


async def test_a_launch_that_lost_its_row_mid_submit_records_no_handle(
    session, users, worker_settings
) -> None:
    """A chain replaced while `runner.submit` ran leaves the row to the new owner,
    whose launch recovery finds the runtime as it would after a crash."""

    class RebindingRunner(FakeRunner):
        async def submit(self, spec: JobSpec) -> RunHandle:
            await _another_chain_takes(session, spec.job_id)
            return await super().submit(spec)

    runner = RebindingRunner()
    service = make_service(session, runner, worker_settings)
    await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    job_id, run_id = await _admitted_reservation(service, session)

    with pytest.raises(store.StaleRun):
        await service.launch(job_id, run_id)

    job = await session.get(JobSubmission, job_id, populate_existing=True)
    assert job is not None
    assert len(runner.submissions) == 1
    assert job.workflow_run_id == "a-new-chain"
    assert job.external_ref is None
    assert job.status is RunStatus.RUNNING


async def test_the_start_pass_restarts_a_recovered_result(
    session, users, runner, worker_settings
) -> None:
    """`recover_run_group_results` leaves a row RUNNING with its terminal status kept
    and no owner; the start pass is the only thing that gives it a workflow."""
    from temporalio.testing import ActivityEnvironment

    from ge_core.config import TemporalSettings
    from ge_worker.activities import JobActivities

    service = make_service(session, runner, worker_settings)
    job = await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    job.status = RunStatus.RUNNING
    job.terminal_status = RunStatus.SUCCEEDED
    job.terminalization_attempts = 0
    job.workflow_run_id = None
    await session.commit()
    started: list[str] = []

    class Client:
        async def start_workflow(self, workflow, request, *, id, **_) -> None:
            started.append(id)

    activities = JobActivities(
        service, Client(), TemporalSettings(), host_queue=HOST_QUEUE
    )  # type: ignore[arg-type]

    assert await ActivityEnvironment().run(activities.start_workflows) == 1
    assert started == [f"job-{job.job_id}"]


async def test_the_start_pass_leaves_a_lane_the_deployment_does_not_allow_unowned(
    session, users, runner, worker_settings
) -> None:
    """The hosted VM allows only gcpbatch: a docker row must not start a workflow
    on the VM's own host queue, where no Docker runs."""
    from temporalio.testing import ActivityEnvironment

    from ge_core.config import TemporalSettings
    from ge_worker.activities import JobActivities

    service = make_service(session, runner, worker_settings)
    settings = service._services.settings
    runner_settings = type(settings.runner).model_validate(
        {**settings.runner.model_dump(), "allowed_lanes": ["gcpbatch"]}
    )
    service._services = replace(
        service._services,
        settings=settings.model_copy(update={"runner": runner_settings}),
    )
    docker = await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    remote = await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    remote.environment = "gcpbatch"
    await session.commit()
    started: list[str] = []

    class Client:
        async def start_workflow(self, workflow, request, *, id, **_) -> None:
            started.append(id)

    activities = JobActivities(
        service, Client(), TemporalSettings(), host_queue=HOST_QUEUE
    )  # type: ignore[arg-type]

    assert await ActivityEnvironment().run(activities.start_workflows) == 1
    assert started == [f"job-{remote.job_id}"]
    assert docker.environment == "docker"


async def test_cancellations_are_delivered_only_to_owned_rows_not_yet_cancelling(
    session, users, runner, worker_settings, caplog
) -> None:
    from temporalio.service import RPCError, RPCStatusCode
    from temporalio.testing import ActivityEnvironment

    from ge_core.config import TemporalSettings
    from ge_worker.activities import JobActivities
    from ge_worker.testing import bind_all

    service = make_service(session, runner, worker_settings)
    jobs = [
        await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
        for _ in range(4)
    ]
    await bind_all(service)
    wanted, started, finished, gone = jobs
    now = datetime.now(UTC)
    for job in jobs:
        job.cancel_requested_at = now
    started.cancellation_started_at = now
    finished.status = RunStatus.SUCCEEDED
    await session.commit()
    signalled: list[str] = []

    class Handle:
        def __init__(self, workflow_id: str) -> None:
            self.workflow_id = workflow_id

        async def signal(self, name: str) -> None:
            if self.workflow_id == f"job-{gone.job_id}":
                raise RPCError("workflow not found", RPCStatusCode.NOT_FOUND, b"")
            signalled.append(self.workflow_id)

    class Client:
        def get_workflow_handle(self, workflow_id: str) -> Handle:
            return Handle(workflow_id)

    activities = JobActivities(
        service, Client(), TemporalSettings(), host_queue=HOST_QUEUE
    )  # type: ignore[arg-type]

    with caplog.at_level("WARNING", logger="ge_worker.activities"):
        woken = await ActivityEnvironment().run(activities.deliver_cancellations)

    assert woken == 1
    assert signalled == [f"job-{wanted.job_id}"]
    assert "wake job-" not in caplog.text


async def test_a_new_chain_on_a_released_row_admits_only_after_its_own_admit(
    session, users, runner, worker_settings
) -> None:
    """A dead chain's `mark_waiting` left `capacity`; the chain that binds after
    `orphan-reconcile` must see ADMIT first, or it recovers instead of launching."""
    from ge_worker.testing import bind_all

    service = make_service(session, runner, worker_settings)
    job = await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    dead = (await bind_all(service))[job.job_id]
    await service.mark_waiting(job.job_id, dead)
    job.workflow_run_id = None
    await session.commit()

    assert await service.bind(job.job_id, "a-new-chain")
    admitted = await service.admit()

    await session.refresh(job)
    assert admitted == []
    assert job.wait_reason is None
    assert job.status is RunStatus.PENDING


async def test_orphan_reconcile_pages_through_every_owned_row(
    session, users, runner, worker_settings, monkeypatch
) -> None:
    from temporalio.service import RPCError, RPCStatusCode

    from ge_core.config import TemporalSettings
    from ge_worker import activities as activities_module
    from ge_worker.activities import JobActivities
    from ge_worker.testing import bind_all

    service = make_service(session, runner, worker_settings)
    for _ in range(3):
        await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    owners = await bind_all(service)

    class Gone:
        async def describe(self) -> None:
            raise RPCError("workflow not found", RPCStatusCode.NOT_FOUND, b"")

    class Client:
        def get_workflow_handle(self, workflow_id: str) -> Gone:
            return Gone()

    monkeypatch.setattr(activities_module, "_PASS_LIMIT", 1)
    activities = JobActivities(
        service, Client(), TemporalSettings(), host_queue=HOST_QUEUE
    )  # type: ignore[arg-type]

    assert await activities.reconcile_orphans() == len(owners)
    rows = await session.scalars(
        sa.select(JobSubmission.workflow_run_id).where(
            JobSubmission.job_id.in_(list(owners))
        )
    )
    assert set(rows) == {None}


async def test_a_launch_that_lost_its_row_and_then_failed_leaves_the_row_alone(
    session, users, worker_settings
) -> None:
    """Devin, PR 503: a terminated chain's late launch failure must not nack or
    fail the row its replacement now owns."""

    class RebindThenFail(FakeRunner):
        async def submit(self, spec: JobSpec) -> RunHandle:
            await _another_chain_takes(session, spec.job_id)
            raise RuntimeError("provider refused the submit")

    service = make_service(session, RebindThenFail(), worker_settings)
    await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    job_id, run_id = await _admitted_reservation(service, session)

    with pytest.raises(store.StaleRun):
        await service.launch(job_id, run_id)
    # One shared test session: the rollback drops the takeover and the refused
    # nack alike, so a nack that committed would be the only thing left.
    await session.rollback()

    job = await session.get(JobSubmission, job_id, populate_existing=True)
    assert job is not None
    assert job.status is RunStatus.RUNNING
    assert job.last_error is None


async def test_a_poll_that_lost_its_row_writes_nothing_to_it(
    session, users, worker_settings
) -> None:
    """Devin, PR 503: a slow status call returning after a takeover must not
    commit its terminal result onto the replacement's row."""
    runner = FakeRunner()
    service = make_service(session, runner, worker_settings)
    await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    job = await launch_next(service, session)
    assert job is not None
    stale = job.workflow_run_id
    assert stale is not None
    await session.commit()

    async def status_then_lose(handle: RunHandle) -> RunHandle:
        await _another_chain_takes(session, handle.job_id)
        return handle.model_copy(update={"status": RunStatus.SUCCEEDED})

    runner.status = status_then_lose  # type: ignore[method-assign]

    with pytest.raises(store.StaleRun):
        await service.poll_once(job.job_id, stale)
    # As above: a terminal write that committed would survive this rollback.
    await session.rollback()

    await session.refresh(job)
    assert job.terminal_status is None
    assert job.status is RunStatus.RUNNING


async def test_a_launch_holds_no_row_lock_across_submit(
    session, users, worker_settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ownership fence before `runner.submit` reads without `FOR UPDATE`, so an
    API cancel committed while a large bundle starts is never blocked by it."""
    statements: list[str] = []
    connection = await session.connection()
    sync = connection.sync_connection
    sa.event.listen(
        sync,
        "before_cursor_execute",
        lambda _c, _cur, statement, *_: statements.append(statement),
    )
    for end in ("commit", "rollback", "release_savepoint", "rollback_savepoint"):
        sa.event.listen(sync, end, lambda *_: statements.append("-- end --"))
    locked_during_submit: list[str] = []

    class Runner(FakeRunner):
        async def submit(self, spec: JobSpec) -> RunHandle:
            open_txn = statements[mark[0] :]
            if "-- end --" in open_txn:
                open_txn = open_txn[len(open_txn) - open_txn[::-1].index("-- end --") :]
            locked_during_submit.extend(s for s in open_txn if "FOR UPDATE" in s)
            return await super().submit(spec)

    runner = Runner()
    service = make_service(session, runner, worker_settings)
    await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    job_id, run_id = await _admitted_reservation(service, session)
    mark = [0]
    capture = service._capture_log_redaction_context

    async def capture_then_mark(session_, job, spec, *ids) -> None:
        await capture(session_, job, spec, *ids)
        mark[0] = len(statements)

    monkeypatch.setattr(service, "_capture_log_redaction_context", capture_then_mark)

    await service.launch(job_id, run_id)

    assert len(runner.submissions) == 1
    assert locked_during_submit == []


async def test_a_launch_that_lost_its_row_before_submit_starts_nothing(
    session, users, runner, worker_settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = make_service(session, runner, worker_settings)
    await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    job_id, run_id = await _admitted_reservation(service, session)
    capture = service._capture_log_redaction_context

    async def capture_then_lose(session_, job, spec, *ids) -> None:
        await capture(session_, job, spec, *ids)
        await _another_chain_takes(session_, job.job_id)

    monkeypatch.setattr(service, "_capture_log_redaction_context", capture_then_lose)

    with pytest.raises(store.StaleRun):
        await service.launch(job_id, run_id)

    job = await session.get(JobSubmission, job_id, populate_existing=True)
    assert job is not None
    assert runner.submissions == []
    assert job.external_ref is None
    assert job.workflow_run_id == "a-new-chain"


async def test_a_chain_that_lost_the_row_neither_cancels_nor_terminalizes_it(
    session, users, runner, worker_settings
) -> None:
    service = make_service(session, runner, worker_settings)
    await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    job = await launch_next(service, session)
    assert job is not None
    job.cancel_requested_at = datetime.now(UTC)
    job.terminal_status = RunStatus.SUCCEEDED
    await session.commit()
    stale = job.workflow_run_id
    assert stale is not None
    await _another_chain_takes(session, job.job_id)
    await session.commit()

    await service.cancel(job.job_id, stale)
    await service.terminalize(job.job_id, stale)

    await session.refresh(job)
    assert job.status is RunStatus.RUNNING
    assert job.cancellation_started_at is None
    assert job.finished_at is None
    assert runner.cancellations == []


async def test_running_poll_refreshes_live_preview_with_job_scrubber(
    session, users, runner, worker_settings
) -> None:
    watcher = RecordingTrialWatcher()
    service = make_service(session, runner, worker_settings, trial_watcher=watcher)
    await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    job = await launch_next(service, session)
    assert job is not None and job.output_dir is not None

    outcome = await service.poll(session, job)
    await _drain_live_previews(service)

    assert outcome.status is RunStatus.RUNNING
    assert watcher.calls == [
        (
            Path(job.output_dir),
            job.job_id,
            "[redacted:openai-api-key]",
        )
    ]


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


async def test_worker_retires_its_preview_when_another_worker_finishes_job(
    session, users, runner, worker_settings
) -> None:
    """Terminal ownership on worker A must retire worker B's local watcher, on the
    job row's notice and with no sweep; A's own retirement is not repeated."""
    watcher_a = RecordingTrialWatcher()
    watcher_b = RecordingTrialWatcher()
    service_a = make_service(session, runner, worker_settings, trial_watcher=watcher_a)
    service_b = make_service(session, runner, worker_settings, trial_watcher=watcher_b)
    await service_a.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    job = await launch_next(service_a, session)
    assert job is not None and job.output_dir is not None

    await service_a.poll(session, job)
    await service_b.poll(session, job)
    await _drain_live_previews(service_a)
    await _drain_live_previews(service_b)
    wait_a = service_a._preview_waits[job.job_id]
    wait_b = service_b._preview_waits[job.job_id]

    runner.status_value = RunStatus.SUCCEEDED
    outcome = await service_a.poll(session, job)
    await session.commit()
    await _drain_live_previews(service_a)
    assert outcome.status is RunStatus.SUCCEEDED
    assert watcher_a.retired == [Path(job.output_dir)]
    # A retired its own preview, so its wait ends with it instead of outliving the job.
    await asyncio.wait({wait_a}, timeout=2)
    assert wait_a.done() and job.job_id not in service_a._preview_waits

    # What the live-change trigger sends once the row's terminal state commits.
    worker_wakes.receive(None, 0, LIVE_CHANNEL, f"job:{job.job_id}")
    await asyncio.wait({wait_b}, timeout=5)
    assert wait_b.done()
    await _drain_live_previews(service_b)

    # The idle build poll rolls back and expires this fixture's shared session.
    await session.refresh(job)
    assert watcher_b.retired == [Path(job.output_dir)]
    assert watcher_a.retired == [Path(job.output_dir)]
    assert service_b._preview_outputs == {} and service_b._preview_waits == {}


async def test_a_notice_for_a_job_still_running_retires_no_preview(
    session, users, runner, worker_settings
) -> None:
    """The waiter reads the row after each notice and retires only a job that is no
    longer live; a notice about a running one leaves the watcher and the wait."""
    watcher = RecordingTrialWatcher()
    service = make_service(session, runner, worker_settings, trial_watcher=watcher)
    await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    job = await launch_next(service, session)
    assert job is not None and job.output_dir is not None
    await service.poll(session, job)
    await _drain_live_previews(service)
    waiter = service._preview_waits[job.job_id]

    worker_wakes.receive(None, 0, LIVE_CHANNEL, f"job:{job.job_id}")
    await asyncio.wait({waiter}, timeout=0.2)

    assert not waiter.done()
    assert watcher.retired == []
    assert job.job_id in service._preview_outputs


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


async def test_closing_service_cancels_a_parked_preview_wait(
    session, users, runner, worker_settings, monkeypatch
) -> None:
    """Service shutdown cancels the active preview wait for a live job."""
    service = make_service(
        session, runner, worker_settings, trial_watcher=RecordingTrialWatcher()
    )
    parked = _spy_first_read(service, monkeypatch)
    await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    job = await launch_next(service, session)
    assert job is not None and job.output_dir is not None

    try:
        await service.poll(session, job)
        await _drain_live_previews(service)
        wait = service._preview_waits[job.job_id]
        await asyncio.wait_for(parked.wait(), timeout=10)
        await service.close()
        await asyncio.wait({wait}, timeout=2)
        assert wait.cancelled()
    finally:
        tasks = (*service._preview_tasks.values(), *service._preview_waits.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


# #2283 review: call the collected shutdown test directly; a shared helper would pass
# even if the test leaked before try/finally, as when _drain_live_previews timed out.
@pytest.mark.parametrize("failure", ["drain", "park"])
async def test_preview_wait_is_cancelled_when_test_setup_wait_fails(
    session, users, runner, worker_settings, monkeypatch, failure: str
) -> None:
    """A setup timeout in drain or park cannot leave preview tasks or waits running."""
    tasks: list[asyncio.Task[None]] = []
    waits: list[asyncio.Task[None]] = []
    original_spy = _spy_first_read

    class FailedPark:
        """Fail the setup wait without changing the real preview task."""

        async def wait(self):
            """Raise as a failed parking wait does."""
            raise TimeoutError("parking failed")

    def fail_spy(service, monkeypatch):
        """Retain the actual preview task and wait started by the shutdown test."""
        track_task = service._track_preview_task
        track_wait = service._track_preview_wait

        def capture_task(job_id, task):
            """Record the preview refresh task before the service tracks it."""
            tasks.append(task)
            track_task(job_id, task)

        def capture_wait(job_id, wait):
            """Record the preview wait before the service tracks it."""
            waits.append(wait)
            track_wait(job_id, wait)

        monkeypatch.setattr(service, "_track_preview_task", capture_task)
        monkeypatch.setattr(service, "_track_preview_wait", capture_wait)
        if failure == "park":
            return FailedPark()
        return original_spy(service, monkeypatch)

    async def fail_drain(_service, *, timeout: float = 10.0) -> None:
        """Fail after poll has scheduled preview work."""
        raise TimeoutError("preview drain failed")

    module = sys.modules[__name__]
    monkeypatch.setattr(module, "_spy_first_read", fail_spy)
    if failure == "drain":
        monkeypatch.setattr(module, "_drain_live_previews", fail_drain)
    expected = "preview drain failed" if failure == "drain" else "parking failed"
    try:
        with pytest.raises(TimeoutError, match=expected):
            await test_closing_service_cancels_a_parked_preview_wait(
                session, users, runner, worker_settings, monkeypatch
            )
        assert len(tasks) == 1 and len(waits) == 1
        assert waits[0].cancelled()
        assert tasks[0].cancelled() if failure == "drain" else tasks[0].done()
    finally:
        for task in (*tasks, *waits):
            task.cancel()
        await asyncio.gather(*tasks, *waits, return_exceptions=True)


async def test_a_failed_retirement_is_tried_again_after_a_backoff(
    session, users, runner, worker_settings, monkeypatch
) -> None:
    """A retirement that raised keeps its entry, and the wait tries it again, since
    no sweep is left to."""

    class FlakyWatcher(RecordingTrialWatcher):
        """Fails its first retirement."""

        attempts = 0

        def retire_job(self, output_dir) -> None:
            """Raise once, then record."""
            self.attempts += 1
            if self.attempts == 1:
                raise OSError("transient")
            super().retire_job(output_dir)

    monkeypatch.setattr(
        "ge_worker.service._PREVIEW_RETIRE_RETRY_SECONDS", 0.01, raising=False
    )
    watcher = FlakyWatcher()
    service = make_service(session, runner, worker_settings, trial_watcher=watcher)
    parked = _spy_first_read(service, monkeypatch)
    await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    job = await launch_next(service, session)
    assert job is not None and job.output_dir is not None
    await service.poll(session, job)
    await _drain_live_previews(service)
    wait = service._preview_waits[job.job_id]
    await asyncio.wait_for(parked.wait(), timeout=10)

    job.status = RunStatus.FAILED
    await session.flush()
    worker_wakes.receive(None, 0, LIVE_CHANNEL, f"job:{job.job_id}")
    await asyncio.wait({wait}, timeout=5)

    assert wait.done()
    assert (watcher.attempts, watcher.retired) == (2, [Path(job.output_dir)])
    assert service._preview_outputs == {}


async def test_a_wait_told_to_stop_does_not_stand_in_for_a_new_preview(
    session, users, runner, worker_settings, monkeypatch
) -> None:
    """A wait whose cancel is requested but not yet processed is still listed, and a
    preview begun in that gap (a requeued run launched here again) starts its own."""
    service = make_service(
        session, runner, worker_settings, trial_watcher=RecordingTrialWatcher()
    )
    parked = _spy_first_read(service, monkeypatch)
    await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    job = await launch_next(service, session)
    assert job is not None and job.output_dir is not None
    await service.poll(session, job)
    await _drain_live_previews(service)
    old = service._preview_waits[job.job_id]
    await asyncio.wait_for(parked.wait(), timeout=10)

    old.cancel()
    service._schedule_live_preview(job)
    new = service._preview_waits[job.job_id]
    await _drain_live_previews(service)
    new.cancel()
    await asyncio.gather(old, new, return_exceptions=True)

    assert new is not old


async def test_a_lane_that_ships_its_output_keeps_no_preview_state(
    session, users, runner, worker_settings
) -> None:
    """A batch VM publishes to its bucket and the API reads it there, so the polling
    worker holds no entry, task or wait for the job."""
    service = make_service(
        session, runner, worker_settings, trial_watcher=RecordingTrialWatcher()
    )
    job = SimpleNamespace(
        job_id=uuid4(), output_dir="/runs/out", environment="gcpbatch"
    )

    service._schedule_live_preview(job)  # type: ignore[arg-type]

    assert service._preview_outputs == {}
    assert service._preview_tasks == {}
    assert service._preview_waits == {}


async def test_live_preview_failure_never_interrupts_the_poll(
    session, users, runner, worker_settings
) -> None:
    watcher = RecordingTrialWatcher(fail=True)
    service = make_service(session, runner, worker_settings, trial_watcher=watcher)
    await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    job = await launch_next(service, session)
    assert job is not None
    await session.flush()

    outcome = await service.poll(session, job)
    await _drain_live_previews(service)

    assert outcome.status is RunStatus.RUNNING


async def test_running_poll_without_output_skips_live_preview(
    session, users, runner, worker_settings
) -> None:
    watcher = RecordingTrialWatcher()
    service = make_service(session, runner, worker_settings, trial_watcher=watcher)
    await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    job = await launch_next(service, session)
    assert job is not None
    job.output_dir = None
    await session.flush()

    outcome = await service.poll(session, job)

    assert outcome.status is RunStatus.RUNNING
    assert watcher.calls == []


async def test_blocking_live_preview_cannot_delay_cancellation(
    session, users, worker_settings
) -> None:
    class CancellableRunner(FakeRunner):
        async def runtime_state(self, job_id: UUID) -> RuntimeState:
            return RuntimeState.ACTIVE

    watcher = BlockingTrialWatcher()
    runner = CancellableRunner()
    service = make_service(session, runner, worker_settings, trial_watcher=watcher)
    await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    job = await launch_next(service, session)
    assert job is not None
    await session.flush()

    running = await service.poll(session, job)
    assert running.status is RunStatus.RUNNING
    assert await asyncio.to_thread(watcher.entered.wait, 1)

    job.cancel_requested_at = datetime.now(UTC)
    await session.flush()
    cancelled = await service.poll(session, job)

    assert cancelled.status is RunStatus.CANCELLED
    assert runner.cancellations == [job.job_id]
    watcher.release.set()
    await _drain_live_previews(service)
    assert watcher.retired == [Path(job.output_dir)]


# --------------------------------------------------------------------------
# completion
# --------------------------------------------------------------------------


async def test_a_finished_job_is_ingested_and_acked(
    session, users, runner, worker_settings
) -> None:
    """The full loop: submit -> launch -> poll -> ingest -> ack."""
    runner.result = job_result([trial_result(), trial_result()])
    service = make_service(session, runner, worker_settings)
    await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    job = await launch_next(service, session)

    runner.status_value = RunStatus.SUCCEEDED
    outcome = await service.poll(session, job)

    assert outcome.status is RunStatus.SUCCEEDED
    assert outcome.ingested.n_trials == 2
    await session.refresh(job)
    assert job.status is RunStatus.SUCCEEDED
    assert job.finished_at is not None

    assert await session.scalar(sa.select(sa.func.count()).select_from(Job)) == 1
    assert await session.scalar(sa.select(sa.func.count()).select_from(Trial)) == 2


async def test_terminal_ingest_reconciles_live_preview_with_database_trial_ids(
    session, users, runner, worker_settings
) -> None:
    runner.result = job_result([trial_result()])
    watcher = RecordingTrialWatcher()
    service = make_service(session, runner, worker_settings, trial_watcher=watcher)
    await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    job = await launch_next(service, session)
    assert job is not None and job.output_dir is not None
    await service.poll(session, job)
    await _drain_live_previews(service)
    runner.status_value = RunStatus.SUCCEEDED

    outcome = await service.poll(session, job)
    stored_trial = await session.scalar(
        sa.select(Trial).where(Trial.job_id == job.job_id)
    )

    await _drain_live_previews(service)
    assert outcome.status is RunStatus.SUCCEEDED
    assert watcher.retired == [Path(job.output_dir)]
    assert stored_trial is not None
    assert watcher.reconciliations == [
        (
            Path(job.output_dir),
            job.job_id,
            {stored_trial.trial_name: stored_trial.trial_id},
            LiveStreamState.COMPLETE,
            "[redacted:openai-api-key]",
        )
    ]


async def test_terminal_preview_failure_cannot_block_ack_or_secret_cleanup(
    session, users, runner, worker_settings
) -> None:
    watcher = RecordingTrialWatcher(reconcile_fail=True)
    service = make_service(session, runner, worker_settings, trial_watcher=watcher)
    await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    job = await launch_next(service, session)
    assert job is not None
    runner.status_value = RunStatus.FAILED

    outcome = await service.poll(session, job)

    assert outcome.status is RunStatus.FAILED
    assert job.status is RunStatus.FAILED
    assert runner.discarded == [job.job_id]


async def test_ingest_failure_never_publishes_a_terminal_preview(
    session, users, runner, worker_settings
) -> None:
    watcher = RecordingTrialWatcher()
    service = make_service(session, runner, worker_settings, trial_watcher=watcher)
    await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    job = await launch_next(service, session)
    assert job is not None
    runner.status_value = RunStatus.SUCCEEDED
    runner.collect_error = RuntimeError("transient result failure")

    outcome = await service.poll(session, job)

    assert outcome.status is RunStatus.RUNNING
    assert watcher.reconciliations == []


@pytest.mark.parametrize(
    ("terminal", "live_state"),
    [
        (RunStatus.FAILED, LiveStreamState.FAILED),
        (RunStatus.CANCELLED, LiveStreamState.CANCELLED),
    ],
)
async def test_missing_result_uses_exact_credential_scrubber_for_terminal_preview(
    session, users, runner, worker_settings, tmp_path, terminal, live_state
) -> None:
    from ge_api.services.credentials import register_credential
    from ge_core.adapters.local_secrets import LocalFileSecretStore
    from ge_core.scrubber import scrub as shape_scrub

    secret = "opaque-vendor-token-94_XyZ!garden-satellite"
    assert shape_scrub(secret) == secret
    secrets = LocalFileSecretStore(tmp_path / "secrets")
    credential = await register_credential(
        session,
        secrets,
        user_id="dev-contributor",
        provider=CredentialProvider.OPENAI,
        kind=CredentialKind.API_KEY,
        label="opaque exact-only credential",
        secret=secret,
        salt="test-salt",
    )
    service = make_service(session, runner, worker_settings, secrets=secrets)
    job = await service.submit(
        session, {"jobs": [{"name": "acme/widget"}]}, submitted_by="dev-contributor"
    )
    await _bind(session, job, credential)
    claimed = await launch_next(service, session)
    assert claimed is not None

    output = tmp_path / "output"
    trial = output / "opaque-trial"
    (trial / "agent").mkdir(parents=True)
    (trial / "config.json").write_text(
        json.dumps({"agent": {"name": "codex", "model_name": "gpt-5.2"}})
    )
    (trial / "agent" / "trajectory.json").write_text(
        json.dumps({"steps": [{"message": f"terminal echoed {secret}"}]})
    )
    job.output_dir = str(output)
    runner.status_value = terminal
    runner.collect_error = FileNotFoundError("aggregate result unavailable")

    outcome = await service.poll(session, job)

    assert outcome.status is terminal
    meta = read_meta(trial)
    assert meta is not None and meta.state is live_state
    authoritative = read_authoritative(trial, stream_ref=meta.stream_ref)
    assert authoritative is not None
    rendered = json.dumps(authoritative)
    assert secret not in rendered
    assert "[redacted:credential]" in rendered


async def test_revoked_bound_secret_cannot_leak_into_terminal_preview(
    session, users, runner, worker_settings, tmp_path
) -> None:
    from ge_api.services.credentials import register_credential, revoke_credential
    from ge_core.adapters.local_secrets import LocalFileSecretStore
    from ge_core.scrubber import scrub as shape_scrub

    secret = "opaque-revoked-value-94_XyZ!garden-satellite"
    assert shape_scrub(secret) == secret
    secrets = LocalFileSecretStore(tmp_path / "secrets")
    credential = await register_credential(
        session,
        secrets,
        user_id="dev-contributor",
        provider=CredentialProvider.OPENAI,
        kind=CredentialKind.API_KEY,
        label="revoked preview credential",
        secret=secret,
        salt="test-salt",
    )
    service = make_service(session, runner, worker_settings, secrets=secrets)
    job = await service.submit(
        session, {"jobs": [{"name": "acme/widget"}]}, submitted_by="dev-contributor"
    )
    await _bind(session, job, credential)
    assert await launch_next(service, session) is not None

    output = tmp_path / "output"
    trial = output / "revoked-trial"
    (trial / "agent").mkdir(parents=True)
    (trial / "config.json").write_text(
        json.dumps({"agent": {"name": "codex", "model_name": "gpt-5.2"}})
    )
    (trial / "agent" / "trajectory.json").write_text(
        json.dumps({"steps": [{"message": f"terminal echoed {secret}"}]})
    )
    job.output_dir = str(output)
    await revoke_credential(
        session,
        credential_id=credential.credential_id,
        user_id="dev-contributor",
    )
    await secrets.delete(credential.secret_ref)  # the route's delete after the commit
    runner.status_value = RunStatus.FAILED
    runner.collect_error = FileNotFoundError("aggregate result unavailable")

    outcome = await service.poll(session, job)

    assert outcome.status is RunStatus.FAILED
    meta = read_meta(trial)
    assert meta is not None and meta.state is LiveStreamState.FAILED
    assert meta.detail == "authoritative trajectory is unavailable"
    assert read_authoritative(trial, stream_ref=meta.stream_ref) is None
    assert secret not in meta.model_dump_json()


async def test_a_success_with_no_result_file_is_retried(
    session, users, runner, worker_settings
) -> None:
    """Harbor claiming success and writing nothing is a real failure mode.

    Acking it would silently record a job with no trials as complete.
    """
    service = make_service(session, runner, worker_settings)
    await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    job = await launch_next(service, session)

    runner.status_value = RunStatus.SUCCEEDED
    runner.collect_error = FileNotFoundError("no result.json")
    outcome = await service.poll(session, job)

    assert outcome.status is RunStatus.RUNNING
    await session.refresh(job)
    assert job.status is RunStatus.RUNNING
    assert job.terminal_status is RunStatus.SUCCEEDED
    assert len(runner.submissions) == 1


async def test_exhausted_result_processing_names_its_failure(
    session, users, runner, worker_settings
) -> None:
    """Six runs of 2026-09-18 ended FAILED with no stage, reason or verdict, so
    the API read them as "classification pending" for ever (445)."""
    service = make_service(session, runner, worker_settings)
    await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    job = await launch_next(service, session)
    runner.status_value = RunStatus.SUCCEEDED
    runner.collect_error = FileNotFoundError("no result.json")

    outcome = await service.poll(session, job)
    for _ in range(job.max_attempts):
        if outcome.status is not RunStatus.RUNNING:
            break
        await session.refresh(job)
        outcome = await service.poll(session, job)

    await session.refresh(job)
    assert job.status is RunStatus.FAILED
    assert job.terminal_status is RunStatus.SUCCEEDED
    assert (job.failure_stage, job.failure_reason, job.failure_retryable) == (
        "agent",
        "terminal_result_processing_failed",
        False,
    )


async def test_a_recovered_run_is_ingested_by_the_terminalization_lane(
    session, users, runner, worker_settings
) -> None:
    """445: `recover_run_group_results` hands a failed run back as RUNNING with
    its terminal status kept; the next tick must ingest it without a launch."""
    service = make_service(session, runner, worker_settings)
    await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    job = await launch_next(service, session)
    runner.status_value = RunStatus.SUCCEEDED
    runner.collect_error = FileNotFoundError("no result.json")
    outcome = await service.poll(session, job)
    for _ in range(job.max_attempts):
        if outcome.status is not RunStatus.RUNNING:
            break
        await session.refresh(job)
        outcome = await service.poll(session, job)
    await session.refresh(job)
    assert job.status is RunStatus.FAILED

    # The exact fields the API's recovery resets.
    job.status = RunStatus.RUNNING
    job.finished_at = None
    job.terminalization_attempts = 0
    job.last_error = None
    job.failure_stage = job.failure_reason = job.failure_retryable = None
    await session.commit()
    runner.collect_error = None
    runner.result = job_result([trial_result()])

    await drive(service)

    await session.refresh(job)
    assert job.status is RunStatus.SUCCEEDED
    assert len(runner.submissions) == 1  # no relaunch, no new spend
    assert await session.scalar(sa.select(sa.func.count()).select_from(Trial)) == 1


async def test_tick_evaluates_a_bounded_automatic_retry_lane(
    session, users, runner, worker_settings, monkeypatch
) -> None:
    """A worker tick sends its storage and configured retry limit to the scheduler."""
    from ge_api.services.run_group_retries import AutomaticRetryBatchResult

    calls = []

    async def schedule(
        session_arg,
        *,
        now,
        limit,
        gateway_route_lifecycle,
        storage,
        source_job_ids=None,
        exclude_source_job_ids=(),
        deployment=None,
    ):
        """Record the worker's scheduler arguments."""
        calls.append(
            (session_arg, now, limit, gateway_route_lifecycle, deployment, storage)
        )
        return AutomaticRetryBatchResult(evaluated=2, created=1, exhausted=1, refused=0)

    monkeypatch.setattr(
        "ge_worker.service.schedule_automatic_run_group_retries", schedule
    )
    settings = worker_settings.model_copy(
        update={"max_launches_per_tick": 0, "max_run_group_retry_sources_per_tick": 7}
    )
    service = make_service(session, runner, settings)

    touched = await drive(service)

    assert touched == 2
    assert len(calls) == 1
    # The service hands the suite session through its non-closing wrapper.
    assert calls[0][0]._session is session
    assert calls[0][2] == 7
    assert calls[0][3] is service._services.gateway_route_lifecycle
    assert calls[0][4] == service.deployment
    assert calls[0][5] is service._services.storage


async def test_finish_evaluates_only_its_own_failed_source(
    session, users, runner, worker_settings, monkeypatch
) -> None:
    """`job_finish` is each workflow's last step; the hourly sweep is a backstop."""
    from ge_api.services.run_group_retries import AutomaticRetryBatchResult
    from ge_worker.testing import bind_all

    scheduled: list[list[UUID] | None] = []

    async def schedule(session_arg, *, source_job_ids=None, **_):
        scheduled.append(source_job_ids)
        return AutomaticRetryBatchResult(1, 1, 0, 0)

    released: list[UUID] = []

    async def release(job) -> None:
        released.append(job.job_id)

    monkeypatch.setattr(
        "ge_worker.service.schedule_automatic_run_group_retries", schedule
    )
    service = make_service(session, runner, worker_settings)
    monkeypatch.setattr(service, "_release_gateway_route", release)
    failed = await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    succeeded = await service.submit(
        session, {"jobs": []}, submitted_by="dev-contributor"
    )
    owners = await bind_all(service)
    failed.status = RunStatus.FAILED
    succeeded.status = RunStatus.SUCCEEDED
    await session.commit()

    await service.finish(failed.job_id, owners[failed.job_id])
    await service.finish(succeeded.job_id, owners[succeeded.job_id])
    await service.finish(failed.job_id, "a-terminated-chain")

    assert scheduled == [[failed.job_id]]
    assert released == [failed.job_id, succeeded.job_id]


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


async def test_a_timed_out_retry_decision_fails_the_finish_and_its_retry_repeats_it(
    session, users, runner, worker_settings, monkeypatch
) -> None:
    """A lock wait past its timeout fails the activity retryably, after the earlier
    steps' commit and before the copies; the retry decides, changing no job column."""
    from unittest.mock import AsyncMock

    from temporalio.exceptions import ApplicationError

    from ge_api.services.run_group_retries import AutomaticRetryBatchResult
    from ge_core.config import TemporalSettings
    from ge_worker.activities import JobActivities
    from ge_worker.workflows.payloads import JobStep

    service = make_service(session, runner, worker_settings)
    failed, run_id = await _failed_and_owned(session, service)
    _answers(
        monkeypatch,
        lock_timeout(),
        AutomaticRetryBatchResult(1, 1, 0, 0, sources=(failed.job_id,)),
    )
    copies, reviews = AsyncMock(), AsyncMock()
    monkeypatch.setattr(service, "_save_trial_copies", copies)
    monkeypatch.setattr(service, "prepare_human_reviews", reviews)
    activities = JobActivities(
        service,
        object(),  # type: ignore[arg-type]
        TemporalSettings(),
        host_queue=None,
    )
    step = JobStep(job_id=str(failed.job_id), run_id=run_id)

    with pytest.raises(ApplicationError) as raised:
        await activities.finish(step)

    assert raised.value.non_retryable is False
    copies.assert_not_awaited()
    reviews.assert_not_awaited()
    columns = sa.inspect(JobSubmission).column_attrs
    before = {c.key: getattr(failed, c.key) for c in columns}

    await activities.finish(step)

    await session.refresh(failed)
    assert {c.key: getattr(failed, c.key) for c in columns} == before
    copies.assert_awaited_once_with(failed.job_id)
    reviews.assert_awaited_once_with(job_id=failed.job_id)


async def test_a_deferred_retry_fails_finish_until_the_source_store_recovers(
    session, users, runner, worker_settings, monkeypatch
) -> None:
    """A deferred named decision retries the finish before copies or reviews."""
    from unittest.mock import AsyncMock

    from temporalio.exceptions import ApplicationError

    from ge_api.services.run_group_retries import AutomaticRetryBatchResult
    from ge_core.config import TemporalSettings
    from ge_worker.activities import JobActivities
    from ge_worker.workflows.payloads import JobStep

    service = make_service(session, runner, worker_settings)
    failed, run_id = await _failed_and_owned(session, service)
    unasked = _answers(
        monkeypatch,
        AutomaticRetryBatchResult(0, 0, 0, 0, deferred=(failed.job_id,)),
        AutomaticRetryBatchResult(1, 1, 0, 0, sources=(failed.job_id,)),
    )
    copies, reviews = AsyncMock(), AsyncMock()
    monkeypatch.setattr(service, "_save_trial_copies", copies)
    monkeypatch.setattr(service, "prepare_human_reviews", reviews)
    activities = JobActivities(
        service,
        object(),
        TemporalSettings(),
        host_queue=None,
    )
    step = JobStep(job_id=str(failed.job_id), run_id=run_id)

    with pytest.raises(ApplicationError) as raised:
        await activities.finish(step)
    assert raised.value.non_retryable is False
    copies.assert_not_awaited()
    reviews.assert_not_awaited()
    assert len(unasked) == 1

    await activities.finish(step)

    assert unasked == []
    copies.assert_awaited_once_with(failed.job_id)
    reviews.assert_awaited_once_with(job_id=failed.job_id)


# --------------------------------------------------------------------------
# credential injection (ticket 101, SPEC 5.3c)
# --------------------------------------------------------------------------


async def test_agent_env_is_composed_from_the_users_credential(
    session, users, runner, worker_settings, tmp_path, monkeypatch
) -> None:
    """A `claude-code` run on an OAuth credential carries no API key.

    This is the whole vault, end to end, in one assertion: a row in
    `user_credentials`, a `credential_id` on the queued job, resolution one
    step before the subprocess, and an environment that matches what Harbor's
    `claude_code` agent actually reads (`CLAUDE_CODE_OAUTH_TOKEN`, with its API
    key absent -- claude_code.py:1607).

    The inherited `ANTHROPIC_API_KEY` is deliberate. A developer with one
    exported is the realistic case, and before the credential got its own layer
    in the agent role channel it would have won on dictionary order --
    producing a run billed to an API key while `credential_source` recorded
    `byo_oauth`.
    """
    from ge_api.services.credentials import register_credential
    from ge_core.adapters.local_runner import LocalHarborRunner
    from ge_core.adapters.local_secrets import LocalFileSecretStore
    from ge_core.models.credential import CredentialKind, CredentialProvider
    from ge_core.models.market import CredentialSource

    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api03-inherited-from-the-shell")
    token = "sk-ant-oat01-" + "A9x_Kd3" * 8
    store_ = LocalFileSecretStore(tmp_path / "secrets")
    credential = await register_credential(
        session,
        store_,
        user_id="dev-contributor",
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        label="claude-code subscription",
        secret=token,
        salt="test-salt",
    )

    service = make_service(session, runner, worker_settings, secrets=store_)
    job = await service.submit(
        session,
        {"jobs": [{"name": "acme/widget"}], "agents": [{"name": "claude-code"}]},
        submitted_by="dev-contributor",
    )
    # Set here rather than by a production path because `JobService.submit`
    # takes a raw Harbor config and is not the vault-aware entrypoint --
    # `submit_task_job` is, and `test_submitting_a_job_attaches_the_stored_credential`
    # in the API suite is what proves the real path attaches it. This test is
    # about what the agent channel composes once a job carries one.
    await _bind(session, job, credential)

    await launch_next(service, session)

    assert len(runner.submissions) == 1
    spec = runner.submissions[0]
    assert spec.credential_source is CredentialSource.BYO_OAUTH

    local_runner = LocalHarborRunner(tmp_path / "work", harbor_bin="true")
    child_env = local_runner._child_env(spec)
    agent_env, verifier_env = local_runner._credential_channels(
        spec, local_runner.job_dir(spec.job_id)
    )
    assert agent_env["CLAUDE_CODE_OAUTH_TOKEN"] == token
    assert {"CLAUDE_FORCE_OAUTH", "ANTHROPIC_API_KEY"} <= agent_env.unset
    assert all(agent_env.env.values())
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in verifier_env
    assert token not in child_env.values()


@pytest.mark.parametrize(
    (
        "provider",
        "hours_left",
        "run_seconds",
        "unavailable",
        "expected_calls",
        "launches",
    ),
    [
        (CredentialProvider.OPENAI, -1, None, False, 1, True),
        (CredentialProvider.XAI, -1, None, False, 1, True),
        (CredentialProvider.OPENAI, 3, 8 * 3600, False, 1, True),
        (CredentialProvider.OPENAI, 3, 8 * 3600, True, 1, True),
        (CredentialProvider.OPENAI, 3, None, False, 0, True),
        (CredentialProvider.OPENAI, -1, None, True, 1, False),
    ],
)
async def test_a_queued_job_refreshes_an_expired_sign_in_before_launch(
    session,
    users,
    runner,
    worker_settings,
    tmp_path,
    monkeypatch,
    provider,
    hours_left,
    run_seconds,
    unavailable,
    expected_calls,
    launches,
) -> None:
    """Launch uses the stored run length and never sends an expired token."""
    import base64

    from ge_api.services.credentials import register_credential
    from ge_core.adapters.local_secrets import LocalFileSecretStore
    from ge_core.credentials import oauth_refresh

    def jwt(expiry: datetime) -> str:
        """Make the provider's synthetic access-token shape."""
        claims = {"exp": int(expiry.timestamp()), "client_id": "test-client"}
        payload = (
            base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
        )
        return f"eyJhbGciOiJub25lIn0.{payload}.sig"

    expired = datetime.now(UTC) + timedelta(hours=hours_left)
    fresh = datetime.now(UTC) + timedelta(days=10)
    if provider is CredentialProvider.OPENAI:
        secret = json.dumps(
            {
                "auth_mode": "chatgpt",
                "tokens": {
                    "id_token": "id-old",
                    "access_token": jwt(expired),
                    "refresh_token": "rt-old",
                    "account_id": "acct-1",
                },
            }
        )
    else:
        secret = json.dumps(
            {
                "https://auth.x.ai::client": {
                    "key": jwt(expired),
                    "auth_mode": "oidc",
                    "user_id": "user-1",
                    "team_id": "team-1",
                    "refresh_token": "rt-old",
                    "expires_at": expired.isoformat(),
                    "oidc_issuer": "https://auth.x.ai",
                    "oidc_client_id": "test-client",
                }
            }
        )

    calls: list[str] = []

    async def exchange(url, **kwargs):
        """Answer the refresh grant with a new provider access token."""
        calls.append(url)
        if unavailable:
            raise oauth_refresh.OAuthRefreshUnavailable("test provider unavailable")
        return {
            "access_token": jwt(fresh),
            "refresh_token": "rt-new",
            "id_token": "id-new",
            "expires_in": 21600,
        }

    monkeypatch.setattr(oauth_refresh, "_exchange", exchange)
    store_ = LocalFileSecretStore(tmp_path / "secrets")
    credential = await register_credential(
        session,
        store_,
        user_id="dev-contributor",
        provider=provider,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        secret=secret,
        salt="test-salt",
        label="queued subscription",
        expires_at=expired,
    )
    before = credential.secret_ref
    service = make_service(session, runner, worker_settings, secrets=store_)
    config = {"jobs": [{"name": "acme/widget"}]}
    if run_seconds is not None:
        config["credential_run_seconds"] = run_seconds
    job = await service.submit(session, config, submitted_by="dev-contributor")
    await _bind(session, job, credential)

    await launch_next(service, session)

    assert len(calls) == expected_calls
    assert (credential.secret_ref != before) is (expected_calls > 0 and not unavailable)
    if not launches:
        assert runner.submissions == []
        await session.refresh(job)
        assert "expired" in (job.last_error or "")
        return
    assert len(runner.submissions) == 1
    material = runner.submissions[0].credential
    assert material is not None
    assert jwt(fresh if expected_calls and not unavailable else expired) in json.dumps(
        material.env
    )


async def test_a_refused_refresh_with_unknown_expiry_allows_job_launch(
    session, users, runner, worker_settings, tmp_path, monkeypatch, caplog
) -> None:
    """Launch asks once and keeps an unknown-expiry sign-in after a refusal."""
    from test_cli_model_listing import _codex_auth

    from ge_api.services.credentials import register_credential
    from ge_core.adapters.local_secrets import LocalFileSecretStore
    from ge_core.credentials import oauth_refresh

    calls: list[str] = []

    async def exchange(url, **kwargs):
        """Record the provider's refusal of the refresh."""
        calls.append(url)
        raise oauth_refresh.OAuthRefreshRefused("test provider refused")

    monkeypatch.setattr(oauth_refresh, "_exchange", exchange)
    store_ = LocalFileSecretStore(tmp_path / "secrets")
    credential = await register_credential(
        session,
        store_,
        user_id="dev-contributor",
        provider=CredentialProvider.OPENAI,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        secret=_codex_auth(),
        salt="test-salt",
        label="unknown-expiry sign-in",
    )
    credential.expires_at = None
    await session.flush()
    before = credential.secret_ref
    service = make_service(session, runner, worker_settings, secrets=store_)
    job = await service.submit(
        session, {"jobs": [{"name": "acme/widget"}]}, submitted_by="dev-contributor"
    )
    await _bind(session, job, credential)

    await launch_next(service, session)

    assert len(calls) == 1
    assert credential.secret_ref == before
    assert len(runner.submissions) == 1
    assert runner.submissions[0].credential is not None
    assert "re-login required" in caplog.text


async def test_an_unusable_credential_nacks_the_job_with_the_reason(
    session, users, runner, worker_settings, tmp_path
) -> None:
    """A revoked credential fails the launch by name, not inside a container.

    "credential unusable: ... was revoked at ..." is a sentence a contributor
    can act on. An authentication error from a vendor CLI, buried in
    `harbor.log`, is not.
    """
    from ge_api.services.credentials import register_credential, revoke_credential
    from ge_core.adapters.local_secrets import LocalFileSecretStore
    from ge_core.models.credential import CredentialKind, CredentialProvider

    store_ = LocalFileSecretStore(tmp_path / "secrets")
    credential = await register_credential(
        session,
        store_,
        user_id="dev-contributor",
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        label="claude-code subscription",
        secret="sk-ant-oat01-" + "A9x_Kd3" * 8,
        salt="test-salt",
    )
    await revoke_credential(
        session,
        credential_id=credential.credential_id,
        user_id="dev-contributor",
    )

    service = make_service(session, runner, worker_settings, secrets=store_)
    job = await service.submit(
        session, {"jobs": [{"name": "acme/widget"}]}, submitted_by="dev-contributor"
    )
    await _bind(session, job, credential)

    await launch_next(service, session)

    assert runner.submissions == []
    await session.refresh(job)
    assert "credential unusable" in (job.last_error or "")
    assert "revoked" in (job.last_error or "")


async def test_a_credential_without_a_submitter_is_refused_not_downgraded(
    session, users, runner, worker_settings, tmp_path
) -> None:
    """A job naming a credential but no submitter used to launch uncredentialed.

    Every other credential failure in that block nacks with a reason; this one
    fell through the `and` and became an invisible downgrade to a
    platform-metered run for a job that explicitly asked for BYO. A credential
    is scoped to a user, so a job with no `submitted_by` cannot resolve one --
    that is unresolvable, not unprivileged, and it must refuse.
    """
    from ge_api.services.credentials import register_credential
    from ge_core.adapters.local_secrets import LocalFileSecretStore
    from ge_core.models.credential import CredentialKind, CredentialProvider

    store_ = LocalFileSecretStore(tmp_path / "secrets")
    credential = await register_credential(
        session,
        store_,
        user_id="dev-contributor",
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        label="claude-code subscription",
        secret="sk-ant-oat01-" + "A9x_Kd3" * 8,
        salt="test-salt",
    )

    service = make_service(session, runner, worker_settings, secrets=store_)
    job = await service.submit(session, {"jobs": [{"name": "acme/widget"}]})
    await _bind(session, job, credential)

    await launch_next(service, session)

    assert runner.submissions == []
    await session.refresh(job)
    assert "no submitted_by" in (job.last_error or "")


async def test_credential_tier_lands_on_the_trial(
    session, users, worker_settings, tmp_path
) -> None:
    """A BYO trajectory never reads back as platform-metered, even with a virtual key.
    The job's credential sets provenance, so the job, cost row and trial all say BYO."""
    from ge_api.db.tables import CostAttribution
    from ge_api.services.credentials import register_credential
    from ge_core.adapters.local_secrets import LocalFileSecretStore
    from ge_core.models.credential import CredentialKind, CredentialProvider
    from ge_core.models.market import CredentialSource, is_delivery_eligible

    store_ = LocalFileSecretStore(tmp_path / "secrets")
    credential = await register_credential(
        session,
        store_,
        user_id="dev-contributor",
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        label="claude-code subscription",
        secret="sk-ant-oat01-" + "A9x_Kd3" * 8,
        salt="test-salt",
    )

    trial = trial_result(reward=1.0)
    finished = FakeRunner(result=job_result([trial]))
    service = make_service(session, finished, worker_settings, secrets=store_)
    job = await service.submit(
        session, {"jobs": [{"name": "acme/widget"}]}, submitted_by="dev-contributor"
    )
    # A platform virtual key present *and* a BYO credential: the case where the
    # old inference silently produced the wrong, dangerous answer.
    job.litellm_key = "sk-litellm-virtual-key"
    await _bind(session, job, credential)

    await launch_next(service, session)
    assert job.credential_source is CredentialSource.BYO_OAUTH
    # The launch snapshot, not mutable vault metadata, is terminal ingest's
    # authority. Changing the row afterwards must not relabel completed work.
    credential.kind = CredentialKind.API_KEY
    await session.flush()
    finished.status_value = RunStatus.SUCCEEDED
    await service.poll(session, job)

    row = await session.get(CostAttribution, UUID(trial["id"]))
    trial_row = await session.get(Trial, UUID(trial["id"]))
    assert row is not None
    assert row.credential_source is CredentialSource.BYO_OAUTH
    assert trial_row.credential_source is CredentialSource.BYO_OAUTH
    # Recorded provenance, and therefore deliverable (ruling, 2026-08-26).
    # What this test is about is the tier landing *at all* and surviving a
    # later mutation of the vault row.
    assert is_delivery_eligible(row.credential_source)


async def test_ingest_scrubs_the_submitters_credential_out_of_the_payload(
    session, users, worker_settings, tmp_path
) -> None:
    """An agent that echoes its environment leaks a token into a stored row.

    Coding agents genuinely dump their environment while debugging, and
    `harbor_payload` is stored verbatim in jsonb and served back out. Ingest is
    the only choke point -- the leak happens in output we did not write, so it
    cannot be prevented at registration. Before this the scrubber module had no
    production caller at all.
    """
    from ge_api.db.tables import Trial
    from ge_api.services.credentials import register_credential
    from ge_core.adapters.local_secrets import LocalFileSecretStore
    from ge_core.models.credential import CredentialKind, CredentialProvider

    token = "sk-ant-oat01-" + "A9x_Kd3" * 8
    store_ = LocalFileSecretStore(tmp_path / "secrets")
    credential = await register_credential(
        session,
        store_,
        user_id="dev-contributor",
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        label="claude-code subscription",
        secret=token,
        salt="test-salt",
    )

    trial = trial_result(reward=1.0)
    trial["exception_info"] = {
        "exception_message": f"agent dumped env: CLAUDE_CODE_OAUTH_TOKEN={token}",
    }
    finished = FakeRunner(result=job_result([trial]))
    service = make_service(session, finished, worker_settings, secrets=store_)
    job = await service.submit(
        session, {"jobs": [{"name": "acme/widget"}]}, submitted_by="dev-contributor"
    )
    await _bind(session, job, credential)

    await launch_next(service, session)
    finished.status_value = RunStatus.SUCCEEDED
    await service.poll(session, job)

    row = await session.get(Trial, UUID(trial["id"]))
    assert row is not None
    stored = json.dumps(row.harbor_payload)
    assert token not in stored
    assert "[redacted:" in stored
    # The rest of the payload survives -- this is a shape-keyed scrubber, not
    # Harbor's substring one, and the digits in a reward must come back intact.
    assert str(trial["id"]) in stored


@pytest.mark.parametrize(
    "terminal", [RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED]
)
async def test_a_finished_job_discards_its_credential_material(
    session, users, worker_settings, tmp_path, terminal
) -> None:
    """The production cleanup path, driven through `poll` for all three ends.

    The previous version of this test built a runner by hand and called
    `discard_secrets` itself, so `_discard_run_secrets`' `getattr` guard was
    never exercised and the wiring in `poll` was never run -- the same
    "asserts the half that works" pattern the review found twice elsewhere.
    `FakeRunner` now records the call, so this fails if the wiring is removed.
    """
    trial = trial_result(reward=1.0)
    runner = FakeRunner(result=job_result([trial]))
    service = make_service(session, runner, worker_settings)
    job = await service.submit(
        session, {"jobs": [{"name": "acme/widget"}]}, submitted_by="dev-contributor"
    )
    await launch_next(service, session)

    runner.status_value = terminal
    await service.poll(session, job)

    assert runner.discarded == [job.job_id]
    assert job.status is terminal
    assert await session.scalar(sa.select(sa.func.count()).select_from(Trial)) == 1


@pytest.mark.parametrize(
    "terminal", [RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED]
)
async def test_grading_retry_terminal_removes_only_its_source_wrapper(
    session, users, worker_settings, tmp_path, terminal
) -> None:
    runner = FakeRunner()
    service = make_service(session, runner, worker_settings)
    job = await service.submit(
        session, {"jobs": [{"name": "acme/widget"}]}, submitted_by="dev-contributor"
    )
    await launch_next(service, session)
    wrapper, retained = await _add_grading_retry_wrapper(
        session, service, job, tmp_path
    )

    live = await service.poll(session, job)
    assert live.status is RunStatus.RUNNING
    assert wrapper.exists()

    runner.status_value = terminal
    outcome = await service.poll(session, job)

    assert outcome.status is terminal
    assert not wrapper.exists()
    assert (retained / "result.json").read_text() == "retained"


@pytest.mark.parametrize(
    "terminal", [RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED]
)
async def test_grading_retry_terminal_removes_the_tree_rebuilt_from_the_bucket(
    session, users, worker_settings, tmp_path, terminal
) -> None:
    """457: `_shipped_trial_dir` rebuilds a trial at `<wrapper>-shipped`; the
    wrapper's removal left that tree behind on every regrade."""
    runner = FakeRunner()
    service = make_service(session, runner, worker_settings)
    job = await service.submit(
        session, {"jobs": [{"name": "acme/widget"}]}, submitted_by="dev-contributor"
    )
    await launch_next(service, session)
    wrapper, _retained = await _add_grading_retry_wrapper(
        session, service, job, tmp_path
    )
    rebuilt = wrapper.with_name(f"{wrapper.name}-shipped")
    (rebuilt / "jobs").mkdir(parents=True)
    (rebuilt / "jobs" / "result.json").write_text("from the bucket")

    runner.status_value = terminal
    outcome = await service.poll(session, job)

    assert outcome.status is terminal
    assert not wrapper.exists()
    assert not rebuilt.exists()


async def test_exhausted_terminalization_removes_only_grading_retry_wrapper(
    session, users, worker_settings, tmp_path
) -> None:
    service = make_service(session, FakeRunner(), worker_settings)
    job = await service.submit(
        session, {"jobs": [{"name": "acme/widget"}]}, submitted_by="dev-contributor"
    )
    await launch_next(service, session)
    wrapper, retained = await _add_grading_retry_wrapper(
        session, service, job, tmp_path
    )
    job.last_error = "terminal result processing failed"

    outcome = await service._finalize_terminalization_failure(session, job)

    assert outcome.status is RunStatus.FAILED
    assert not wrapper.exists()
    assert (retained / "result.json").read_text() == "retained"


async def test_non_run_terminal_failure_is_not_agent_retryable(
    session, users, worker_settings
) -> None:
    service = make_service(session, FakeRunner(), worker_settings)
    job = await service.submit(
        session, {"jobs": [{"name": "acme/widget"}]}, submitted_by="dev-contributor"
    )
    job.kind = GATE_KIND
    job.failure_retryable = True

    await service._record_terminal_failure(
        session,
        job,
        RunHandle(job_id=job.job_id, status=RunStatus.FAILED),
    )

    assert job.failure_retryable is False


async def test_zero_trial_run_failure_is_not_retryable(
    session, users, worker_settings
) -> None:
    service = make_service(session, FakeRunner(), worker_settings)
    job = await service.submit(
        session, {"jobs": [{"name": "acme/widget"}]}, submitted_by="dev-contributor"
    )

    await service._record_terminal_failure(
        session,
        job,
        RunHandle(job_id=job.job_id, status=RunStatus.FAILED),
    )

    assert job.failure_stage == "agent"
    assert job.failure_reason == "run_result_missing"
    assert job.failure_retryable is False


@pytest.mark.parametrize(
    ("exception_type", "retryable"),
    [
        ("AgentTransportError", True),
        ("AgentAuthenticationError", False),
        ("AgentSafetyRefusalError", False),
        ("ModelNotFoundError", False),
        # Harbor's table decides the rest (issue 1863): it retries a non-zero exit,
        # not a timeout or a bad request.
        ("AgentTimeoutError", False),
        ("BadRequestError", False),
        ("NonZeroAgentExitCodeError", True),
    ],
)
async def test_agent_failure_classification(
    session, users, worker_settings, exception_type, retryable
) -> None:
    service = make_service(session, FakeRunner(), worker_settings)
    job = await service.submit(
        session, {"jobs": [{"name": "acme/widget"}]}, submitted_by="dev-contributor"
    )
    session.add(Job(job_id=job.job_id, harbor_payload={}, n_total_trials=1))
    session.add(
        Trial(
            trial_id=uuid4(),
            job_id=job.job_id,
            trial_name="failed-agent",
            task_name="acme/widget",
            agent_name="codex",
            credential_source=CredentialSource.UNKNOWN,
            exception_type=exception_type,
            harbor_payload={"agent_result": None},
        )
    )
    await session.flush()

    await service._record_terminal_failure(
        session,
        job,
        RunHandle(job_id=job.job_id, status=RunStatus.FAILED),
    )

    assert job.failure_stage == "agent"
    assert job.failure_reason == "agent_execution"
    assert job.failure_retryable is retryable


async def test_completed_multi_step_agent_is_a_nonretryable_grader_failure(
    session, users, worker_settings
) -> None:
    """Every step's agent finished and the grader raised VerifierOutputParseError: the
    attempt fails at the grader as not scored, and a retry cannot fix it."""
    service = make_service(session, FakeRunner(), worker_settings)
    job = await service.submit(
        session, {"jobs": [{"name": "acme/widget"}]}, submitted_by="dev-contributor"
    )
    session.add(Job(job_id=job.job_id, harbor_payload={}, n_total_trials=1))
    session.add(
        Trial(
            trial_id=uuid4(),
            job_id=job.job_id,
            trial_name="failed-multi-step-grader",
            task_name="acme/widget",
            agent_name="codex",
            credential_source=CredentialSource.UNKNOWN,
            exception_type="VerifierOutputParseError",
            harbor_payload={
                "agent_result": None,
                "step_results": [
                    {"step_name": "setup", "agent_result": {"completed": True}},
                    {"step_name": "solve", "agent_result": {"completed": True}},
                ],
            },
        )
    )
    await session.flush()

    await service._record_terminal_failure(
        session,
        job,
        RunHandle(job_id=job.job_id, status=RunStatus.FAILED),
    )

    assert job.failure_stage == "grader"
    assert job.failure_reason == "verifier_not_scored"
    assert job.failure_retryable is False


async def test_failed_multi_step_agent_ignores_completed_trial_exception(
    session, users, worker_settings
) -> None:
    service = make_service(session, FakeRunner(), worker_settings)
    job = await service.submit(
        session, {"jobs": [{"name": "acme/widget"}]}, submitted_by="dev-contributor"
    )
    session.add(Job(job_id=job.job_id, harbor_payload={}, n_total_trials=2))
    session.add_all(
        [
            Trial(
                trial_id=uuid4(),
                job_id=job.job_id,
                trial_name="failed-multi-step-agent",
                task_name="acme/widget",
                agent_name="codex",
                credential_source=CredentialSource.UNKNOWN,
                exception_type="AgentTransportError",
                harbor_payload={
                    "agent_result": {"completed": True},
                    "step_results": [
                        {
                            "step_name": "setup",
                            "agent_result": {"completed": True},
                        },
                        {"step_name": "solve", "agent_result": None},
                    ],
                },
            ),
            Trial(
                trial_id=uuid4(),
                job_id=job.job_id,
                trial_name="completed-agent",
                task_name="acme/widget",
                agent_name="codex",
                credential_source=CredentialSource.UNKNOWN,
                exception_type="AgentAuthenticationError",
                harbor_payload={"agent_result": {"completed": True}},
            ),
        ]
    )
    await session.flush()

    await service._record_terminal_failure(
        session,
        job,
        RunHandle(job_id=job.job_id, status=RunStatus.FAILED),
    )

    assert job.failure_stage == "agent"
    assert job.failure_reason == "agent_execution"
    assert job.failure_retryable is True


async def test_reward_transport_error_is_a_retryable_grader_failure(
    session, users, worker_settings
) -> None:
    service = make_service(session, FakeRunner(), worker_settings)
    job = await service.submit(
        session, {"jobs": [{"name": "acme/widget"}]}, submitted_by="dev-contributor"
    )
    trial_id = uuid4()
    session.add(Job(job_id=job.job_id, harbor_payload={}, n_total_trials=1))
    session.add(
        Trial(
            trial_id=trial_id,
            job_id=job.job_id,
            trial_name="failed-grader",
            task_name="acme/widget",
            agent_name="codex",
            credential_source=CredentialSource.UNKNOWN,
            harbor_payload={"agent_result": {"completed": True}},
        )
    )
    session.add(
        TrialReward(
            trial_id=trial_id,
            dimension="reward",
            status="errored",
            kind="llm",
            error="judge connection reset",
        )
    )
    await session.flush()

    await service._record_terminal_failure(
        session,
        job,
        RunHandle(job_id=job.job_id, status=RunStatus.FAILED),
    )

    assert job.failure_stage == "grader"
    assert job.failure_reason == "grader_transport"
    assert job.failure_retryable is True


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


async def test_a_regrade_harbor_refused_names_its_evidence_and_says_why(
    session, users, worker_settings
) -> None:
    """Regrade 1669eb9a (2026-10-27) read "its connection failed" with no text, while
    Harbor had recorded that the source run never collected the verifier's input."""
    message = (
        "Task 'apex-agents-v1.1/shiva-task-01-world-129-fc919d98' cannot regrade "
        "source trial 'sha256-0d6d455f5810f368fde929282__F2jzT7J': "
        "/logs/agent/trajectory.json: collection failed in the source trial; the "
        "record does not contain it"
    )
    job, handle = await _record_grading_replacement_failure(
        session,
        worker_settings,
        exception_type="RegradeError",
        agent_result={"completed": True},
        exception_info={"exception_type": "RegradeError", "exception_message": message},
    )

    assert (job.failure_stage, job.failure_reason) == (
        "grader",
        "source_evidence_invalid",
    )
    assert job.failure_retryable is False
    assert handle.error == f"RegradeError: {message}"


async def test_grading_replacement_without_trial_is_retryable_transport_failure(
    session, users, worker_settings
) -> None:
    """A grading replacement that kept no trial proves only a transport failure: it is
    retryable `grader_transport` and carries no error text."""
    job, handle = await _record_grading_replacement_failure(
        session, worker_settings, include_trial=False
    )

    assert job.failure_stage == "grader"
    assert job.failure_reason == "grader_transport"
    assert job.failure_retryable is True
    assert handle.error is None
    job.status = RunStatus.FAILED
    assert grading_replacement_is_active(job) is False


@pytest.mark.parametrize(
    ("exception_type", "reward_error", "reason", "retryable"),
    [
        # Retry follows Harbor's row (issue 1863): no retry for a verifier timeout, and
        # its unknown row retries an exception its table does not name.
        ("VerifierTimeoutError", False, "verifier_not_scored", False),
        ("VerifierOutputParseError", True, "verifier_not_scored", True),
        ("VerifierOutputParseError", False, "verifier_not_scored", False),
        ("AddTestsDirError", False, "verifier_not_scored", True),
        ("CredentialNotFoundError", False, "grader_exception", True),
        ("ModelNotFoundError", False, "grader_exception", False),
        ("VerifierConfigError", False, "grader_exception", True),
    ],
)
async def test_grading_replacement_uses_grader_evidence_policy(
    session,
    users,
    worker_settings,
    exception_type,
    reward_error,
    reason,
    retryable,
) -> None:
    """A grading replacement's recorded Harbor exception picks its failure reason and
    retryability from `retry_policy`."""
    job, _ = await _record_grading_replacement_failure(
        session,
        worker_settings,
        exception_type=exception_type,
        reward_error=reward_error,
        agent_result=None,
    )

    assert job.failure_stage == "grader"
    assert job.failure_reason == reason
    assert job.failure_retryable is retryable
    # A finished replacement never blocks another regrade (2026-09-15).
    job.status = RunStatus.FAILED
    assert grading_replacement_is_active(job) is False


async def test_worker_records_regrade_evidence_digest_at_terminal_ingest(
    session, users, worker_settings, tmp_path
) -> None:
    service = make_service(session, FakeRunner(), worker_settings)
    job = await service.submit(
        session, {"jobs": [{"name": "acme/widget"}]}, submitted_by="dev-contributor"
    )
    job.output_dir = str(tmp_path / "retained-job")
    trial_name = "widget__retained"
    trial_dir = Path(job.output_dir) / trial_name
    (trial_dir / "agent").mkdir(parents=True)
    (trial_dir / "artifacts").mkdir()
    (trial_dir / "config.json").write_text("{}")
    (trial_dir / "result.json").write_text("{}")
    (trial_dir / "artifacts" / "manifest.json").write_text("[]")
    trial = Trial(
        trial_id=uuid4(),
        job_id=job.job_id,
        trial_name=trial_name,
        task_name="acme/widget",
        agent_name="codex",
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload={"agent_result": {"completed": True}},
    )
    session.add(Job(job_id=job.job_id, harbor_payload={}, n_total_trials=1))
    session.add(trial)
    await session.flush()

    await service._record_retained_evidence_digests(session, job)

    assert trial.artifacts_digest == tree_digest(trial_dir)


async def test_worker_records_regrade_evidence_digest_for_a_multi_step_trial(
    session, users, worker_settings, tmp_path
) -> None:
    """Harbor writes a multi-step trial's agent outputs under steps/<name>/ with no
    top-level agent/ (Nemotron 9936ea3f); its digest is retained all the same."""
    service = make_service(session, FakeRunner(), worker_settings)
    job = await service.submit(
        session, {"jobs": [{"name": "acme/widget"}]}, submitted_by="dev-contributor"
    )
    job.output_dir = str(tmp_path / "retained-steps-job")
    trial_name = "widget__retained-steps"
    trial_dir = Path(job.output_dir) / trial_name
    for step in ("security", "validator"):
        (trial_dir / "steps" / step / "agent").mkdir(parents=True)
        (trial_dir / "steps" / step / "artifacts").mkdir()
        (trial_dir / "steps" / step / "artifacts" / "manifest.json").write_text("[]")
    (trial_dir / "config.json").write_text("{}")
    (trial_dir / "result.json").write_text("{}")
    trial = Trial(
        trial_id=uuid4(),
        job_id=job.job_id,
        trial_name=trial_name,
        task_name="acme/widget",
        agent_name="claude-code",
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload={
            "agent_result": None,
            "step_results": [
                {"step_name": "security", "agent_result": {"completed": True}},
                {"step_name": "validator", "agent_result": {"completed": True}},
            ],
        },
    )
    session.add(Job(job_id=job.job_id, harbor_payload={}, n_total_trials=1))
    session.add(trial)
    await session.flush()

    await service._record_retained_evidence_digests(session, job)

    assert trial.artifacts_digest == tree_digest(trial_dir)


async def test_worker_records_regrade_evidence_digest_for_a_gke_job(
    session, users, worker_settings, tmp_path
) -> None:
    """Codex PR 397 r6: the gke lane runs on this worker too; without its
    digest a regrade 409s whenever the API cannot see the worker's path."""
    service = make_service(session, FakeRunner(), worker_settings)
    job = await service.submit(
        session, {"jobs": [{"name": "acme/widget"}]}, submitted_by="dev-contributor"
    )
    job.environment = "gke"
    job.output_dir = str(tmp_path / "retained-gke-job")
    trial_name = "widget__retained-gke"
    trial_dir = Path(job.output_dir) / trial_name
    (trial_dir / "agent").mkdir(parents=True)
    (trial_dir / "artifacts").mkdir()
    (trial_dir / "config.json").write_text("{}")
    (trial_dir / "result.json").write_text("{}")
    (trial_dir / "artifacts" / "manifest.json").write_text("[]")
    trial = Trial(
        trial_id=uuid4(),
        job_id=job.job_id,
        trial_name=trial_name,
        task_name="acme/widget",
        agent_name="codex",
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload={"agent_result": {"completed": True}},
    )
    session.add(Job(job_id=job.job_id, harbor_payload={}, n_total_trials=1))
    session.add(trial)
    await session.flush()

    await service._record_retained_evidence_digests(session, job)

    assert trial.artifacts_digest == tree_digest(trial_dir)


async def test_worker_skips_retaining_a_digest_for_a_tree_over_the_evidence_bound(
    session, users, worker_settings, tmp_path, monkeypatch
) -> None:
    """Codex PR 397 r7: retention walks the tree under the API's admission
    bounds; an oversized tree is left without a digest instead of digested."""
    service = make_service(session, FakeRunner(), worker_settings)
    job = await service.submit(
        session, {"jobs": [{"name": "acme/widget"}]}, submitted_by="dev-contributor"
    )
    job.output_dir = str(tmp_path / "retained-big-job")
    trial_name = "widget__retained-big"
    trial_dir = Path(job.output_dir) / trial_name
    (trial_dir / "agent").mkdir(parents=True)
    (trial_dir / "artifacts").mkdir()
    (trial_dir / "config.json").write_text("{}")
    (trial_dir / "result.json").write_text("{}")
    (trial_dir / "artifacts" / "manifest.json").write_text("[]")
    (trial_dir / "agent" / "big.bin").write_bytes(b"x" * 64)
    trial = Trial(
        trial_id=uuid4(),
        job_id=job.job_id,
        trial_name=trial_name,
        task_name="acme/widget",
        agent_name="codex",
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload={"agent_result": {"completed": True}},
    )
    session.add(Job(job_id=job.job_id, harbor_payload={}, n_total_trials=1))
    session.add(trial)
    await session.flush()
    monkeypatch.setattr("ge_api.services.jobs.REGRADE_EVIDENCE_MAX_BYTES", 32)

    await service._record_retained_evidence_digests(session, job)

    assert trial.artifacts_digest is None


async def test_non_run_nack_clears_all_retry_metadata(session, users) -> None:
    job = await store.enqueue(
        session,
        kind=IMAGE_BUILD_KIND,
        harbor_job_config={},
        submitted_by="dev-contributor",
        max_attempts=1,
    )
    claimed = await claim(session, kinds=[IMAGE_BUILD_KIND])
    assert claimed is job

    await store.nack(
        session,
        job,
        error="build failed",
        failure_stage="agent",
        failure_reason="runner_transport",
        failure_retryable=True,
    )

    assert job.failure_stage is None
    assert job.failure_reason is None
    assert job.failure_retryable is False


async def test_giving_up_on_an_interrupted_launch_discards_the_material(
    session, users, worker_settings
) -> None:
    """The give-up path is terminal too, and nothing else cleans up after it.

    A reservation whose launch died past `max_attempts` is failed by recovery;
    the codex `auth.json` written for it -- a live token pair -- must go with it.
    """
    runner = FakeRunner()
    watcher = RecordingTrialWatcher()
    service = make_service(session, runner, worker_settings, trial_watcher=watcher)
    job = await service.submit(
        session, {"jobs": [{"name": "acme/widget"}]}, submitted_by="dev-contributor"
    )
    await launch_next(service, session)

    await service.poll(session, job)
    await _drain_live_previews(service)
    wait = service._preview_waits[job.job_id]

    job.attempts = job.max_attempts
    job.external_ref = None
    await session.flush()

    await drive(service)
    # The notice the job row's own write sends once recovery commits it as failed.
    worker_wakes.receive(None, 0, LIVE_CHANNEL, f"job:{job.job_id}")
    await asyncio.wait({wait}, timeout=5)
    assert wait.done()
    await _drain_live_previews(service)

    await session.refresh(job)
    assert job.status is RunStatus.FAILED
    assert job.job_id in runner.discarded
    assert watcher.retired == [Path(job.output_dir)]


async def test_a_platform_run_still_gets_the_shape_scrubber(
    session, users, worker_settings
) -> None:
    """The half that catches a credential the vault has never seen.

    A run with no BYO credential has nothing to mask *by value* -- and is
    exactly the case where the token being echoed came from the host rather
    than from us. Returning no scrubber there turned the shape pass off on the
    only path with no other defence.
    """
    from ge_api.db.tables import Trial

    trial = trial_result(reward=1.0)
    trial["exception_info"] = {
        "exception_message": "env: OPENAI_API_KEY=sk-proj-" + "Lb4Rt8v" * 7,
    }
    runner = FakeRunner(result=job_result([trial]))
    service = make_service(session, runner, worker_settings)
    job = await service.submit(
        session, {"jobs": [{"name": "acme/widget"}]}, submitted_by="dev-contributor"
    )
    await launch_next(service, session)
    runner.status_value = RunStatus.SUCCEEDED
    await service.poll(session, job)

    row = await session.get(Trial, UUID(trial["id"]))
    assert row is not None
    stored = json.dumps(row.harbor_payload)
    assert "Lb4Rt8v" not in stored
    assert "[redacted:openai-api-key]" in stored


async def test_a_json_escaped_composite_secret_is_masked_at_ingest(
    session, users, worker_settings, tmp_path
) -> None:
    """The escaping bug: a Codex blob is quotes and backslashes all the way down.

    Scrubbing the *serialised* payload showed the scrubber JSON-encoded text
    while the store held the raw secret, so nothing matched and only the two
    JWTs were caught incidentally by shape -- the refresh token and account id
    came through verbatim. Walking string leaves is what fixes it, and this is
    the regression.
    """
    from ge_api.db.tables import Trial
    from ge_api.services.credentials import register_credential
    from ge_core.adapters.local_secrets import LocalFileSecretStore

    blob = json.dumps(
        {
            "auth_mode": "chatgpt",
            "tokens": {
                "access_token": "eyJhbGciOiJSUzI1NiJ9.eyJzIjoiZiJ9.c2lnbmF0dXJlXw",
                "refresh_token": "rt_9f3Kd0aQ81Zx_secret_refresh_material",
                "account_id": "acct_884412_not_a_real_one",
            },
        }
    )
    store_ = LocalFileSecretStore(tmp_path / "secrets")
    credential = await register_credential(
        session,
        store_,
        user_id="dev-contributor",
        provider=CredentialProvider.OPENAI,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        label="codex",
        secret=blob,
        salt="test-salt",
    )

    shell_escaped_blob = blob.replace('"', r"\"")
    trial = trial_result(reward=1.0)
    trial["exception_info"] = {
        "exception_message": f"env: CODEX_AUTH_JSON={blob}",
        # Numbers must not be string-replaced by an artifact scrubber. This is
        # the exact corruption Harbor produced for a sensitive flag set to 1.
        "attempt": 101,
    }
    trial["debug_auth"] = json.loads(blob)
    trial["double_encoded_auth"] = json.dumps(json.dumps(blob))
    deeply_encoded_blob = blob
    for _ in range(6):
        deeply_encoded_blob = json.dumps(deeply_encoded_blob)
    trial["deeply_encoded_auth"] = deeply_encoded_blob
    trial["shell_escaped_auth"] = f"shell --auth '{shell_escaped_blob}'"
    runner = FakeRunner(result=job_result([trial]))
    service = make_service(session, runner, worker_settings, secrets=store_)
    job = await service.submit(
        session, {"jobs": [{"name": "acme/widget"}]}, submitted_by="dev-contributor"
    )
    await _bind(session, job, credential)
    await launch_next(service, session)
    runner.status_value = RunStatus.SUCCEEDED
    await service.poll(session, job)

    row = await session.get(Trial, UUID(trial["id"]))
    assert row is not None
    stored = json.dumps(row.harbor_payload)
    # Every field, not just the ones a shape pattern happens to catch.
    assert "rt_9f3Kd0aQ81Zx" not in stored
    assert "acct_884412" not in stored
    assert "eyJhbGciOiJSUzI1NiJ9" not in stored
    # The whole registered composite matched before its JWT was shape-masked.
    assert row.harbor_payload["exception_info"]["exception_message"] == (
        "env: CODEX_AUTH_JSON=[redacted:credential]"
    )
    assert row.harbor_payload["exception_info"]["attempt"] == 101
    assert row.harbor_payload["debug_auth"] == "[redacted:credential]"
    # An encoded copy keeps each layer's quotes, so it still decodes down to the marker.
    for field, layers in (("double_encoded_auth", 2), ("deeply_encoded_auth", 6)):
        masked = row.harbor_payload[field]
        for _ in range(layers):
            masked = json.loads(masked)
        assert masked == "[redacted:credential]"
    assert row.harbor_payload["shell_escaped_auth"] == (
        "shell --auth '[redacted:credential]'"
    )


async def test_revoking_mid_run_does_not_unmask_the_artifacts(
    session, users, worker_settings, tmp_path
) -> None:
    """Revoking is what you do when you think a token leaked.

    Doing it while the job is running must not remove that secret from the
    scrubber for the very artifacts most likely to contain it.
    """
    from ge_api.db.tables import Trial
    from ge_api.services.credentials import register_credential, revoke_credential
    from ge_core.adapters.local_secrets import LocalFileSecretStore

    token = "sk-ant-oat01-" + "A9x_Kd3" * 8
    store_ = LocalFileSecretStore(tmp_path / "secrets")
    credential = await register_credential(
        session,
        store_,
        user_id="dev-contributor",
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        label="leaked",
        secret=token,
        salt="test-salt",
    )

    trial = trial_result(reward=1.0)
    trial["exception_info"] = {"exception_message": f"env: TOKEN={token}"}
    runner = FakeRunner(result=job_result([trial]))
    service = make_service(session, runner, worker_settings, secrets=store_)
    job = await service.submit(
        session, {"jobs": [{"name": "acme/widget"}]}, submitted_by="dev-contributor"
    )
    await _bind(session, job, credential)
    await launch_next(service, session)

    await revoke_credential(
        session,
        credential_id=credential.credential_id,
        user_id="dev-contributor",
    )

    runner.status_value = RunStatus.SUCCEEDED
    await service.poll(session, job)

    row = await session.get(Trial, UUID(trial["id"]))
    assert row is not None
    # Shape catches it even once the material is destroyed, which is the
    # backstop the `include_revoked` lookup is layered on top of.
    assert token not in json.dumps(row.harbor_payload)


async def test_the_launch_environment_carries_both_roles_and_the_selector(
    session, users, worker_settings, tmp_path, monkeypatch
) -> None:
    """End to end, what 015's failing oracle rung needed and did not get.

    Agent material, judge material, and the selector that tells rewardkit which
    judge to run — all three in one child environment, resolved one step before
    the subprocess.
    """
    from ge_api.db.tables import JobEnv
    from ge_api.services.credentials import register_credential
    from ge_core.adapters.local_runner import LocalHarborRunner
    from ge_core.adapters.local_secrets import LocalFileSecretStore

    token = "sk-ant-oat01-" + "A9x_Kd3" * 8
    blob = '{"auth_mode": "chatgpt", "tokens": {"access_token": "abcdefghij"}}'
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "ambient-aws-secret")
    monkeypatch.setenv("GITHUB_TOKEN", "ambient-github-secret")
    monkeypatch.setenv(
        "GE_API_DATABASE_URL", "postgresql://ge:ambient-password@localhost/ge"
    )
    store_ = LocalFileSecretStore(tmp_path / "secrets")
    agent = await register_credential(
        session,
        store_,
        user_id="dev-contributor",
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        label="claude",
        secret=token,
        salt="test-salt",
    )
    judge = await register_credential(
        session,
        store_,
        user_id="dev-contributor",
        provider=CredentialProvider.OPENAI,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        label="codex",
        secret=blob,
        salt="test-salt",
    )

    runner = FakeRunner()
    service = make_service(session, runner, worker_settings, secrets=store_)
    job = await service.submit(
        session,
        {"jobs": [{"name": "acme/widget"}], "agents": [{"name": "claude-code"}]},
        submitted_by="dev-contributor",
    )
    await _bind(session, job, agent, CredentialRole.AGENT)
    await _bind(session, job, judge, CredentialRole.JUDGE)
    session.add(JobEnv(job_id=job.job_id, name="REWARDKIT_JUDGE", value="codex"))
    await session.flush()
    await session.refresh(job)

    await launch_next(service, session)

    spec = runner.submissions[0]
    local_runner = LocalHarborRunner(tmp_path / "work", harbor_bin="true")
    child_env = local_runner._child_env(spec, tmp_path / "work" / str(spec.job_id))
    agent_env, verifier_env = local_runner._credential_channels(
        spec, tmp_path / "work" / str(spec.job_id)
    )
    # The agent half.
    assert agent_env["CLAUDE_CODE_OAUTH_TOKEN"] == token
    assert {"CLAUDE_FORCE_OAUTH", "ANTHROPIC_API_KEY"} <= agent_env.unset
    assert all(agent_env.env.values())
    # The judge half — the part that was missing when rewardkit died on
    # `Missing credentials … OPENAI_API_KEY`.
    assert verifier_env["CODEX_AUTH_JSON"] == blob
    assert verifier_env["CODEX_AUTH_JSON_B64"]
    assert {
        "CODEX_FORCE_AUTH_JSON",
        "CODEX_AUTH_JSON_PATH",
    } <= verifier_env.unset
    assert all(verifier_env.env.values())
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in verifier_env
    # And the selector that says which judge to run with it.
    assert child_env["REWARDKIT_JUDGE"] == "codex"
    # Nothing else from the worker host crosses the same process boundary.
    assert "AWS_SECRET_ACCESS_KEY" not in child_env
    assert "GITHUB_TOKEN" not in child_env
    assert "GE_API_DATABASE_URL" not in child_env
    assert token not in child_env.values()
    assert blob not in child_env.values()


async def test_a_job_naming_only_a_judge_still_resolves_it(
    session, users, worker_settings, tmp_path
) -> None:
    """The gate's oracle rung: no agent spend, all the spend in the verifier."""
    from ge_api.services.credentials import register_credential
    from ge_core.adapters.local_secrets import LocalFileSecretStore

    blob = '{"auth_mode": "chatgpt", "tokens": {"access_token": "abcdefghij"}}'
    store_ = LocalFileSecretStore(tmp_path / "secrets")
    judge = await register_credential(
        session,
        store_,
        user_id="dev-contributor",
        provider=CredentialProvider.OPENAI,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        label="codex",
        secret=blob,
        salt="test-salt",
    )

    runner = FakeRunner()
    service = make_service(session, runner, worker_settings, secrets=store_)
    job = await service.submit(
        session, {"jobs": [{"name": "acme/widget"}]}, submitted_by="dev-contributor"
    )
    await _bind(session, job, judge, CredentialRole.JUDGE)

    await launch_next(service, session)

    spec = runner.submissions[0]
    assert spec.credential is None
    assert spec.judge_credential is not None
    assert spec.judge_credential.env["CODEX_AUTH_JSON"] == blob


async def test_a_judge_only_job_records_byo_and_scrubs(
    session, users, worker_settings, tmp_path
) -> None:
    """The gate's oracle rung binds only a judge, so its spend is the judge's.
    Provenance follows any role's credential: the job records BYO, scrubs the secret."""
    from ge_api.db.tables import CostAttribution, Trial
    from ge_api.services.credentials import register_credential
    from ge_core.adapters.local_secrets import LocalFileSecretStore
    from ge_core.models.market import CredentialSource, is_delivery_eligible

    token = "sk-ant-oat01-" + "A9x_Kd3" * 8
    store_ = LocalFileSecretStore(tmp_path / "secrets")
    judge = await register_credential(
        session,
        store_,
        user_id="dev-contributor",
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        label="judge",
        secret=token,
        salt="test-salt",
    )

    trial = trial_result(reward=1.0)
    trial["exception_info"] = {"exception_message": f"env dump: TOKEN={token}"}
    runner = FakeRunner(result=job_result([trial]))
    service = make_service(session, runner, worker_settings, secrets=store_)
    job = await service.submit(
        session, {"jobs": [{"name": "acme/widget"}]}, submitted_by="dev-contributor"
    )
    await _bind(session, job, judge, CredentialRole.JUDGE)

    await launch_next(service, session)
    runner.status_value = RunStatus.SUCCEEDED
    await service.poll(session, job)

    cost = await session.get(CostAttribution, UUID(trial["id"]))
    assert cost is not None
    assert cost.credential_source is CredentialSource.BYO_OAUTH
    assert is_delivery_eligible(cost.credential_source)
    assert cost.credential_id == judge.credential_id
    # And the scrubber was built from the submitter's secrets, not skipped.
    row = await session.get(Trial, UUID(trial["id"]))
    assert row is not None
    assert token not in json.dumps(row.harbor_payload)


async def test_the_queue_refuses_a_credential_shaped_env_value(
    session, users, worker_settings
) -> None:
    """`store.enqueue` used to skip the checks and rely on the CHECK constraint.

    That turns a fixable mistake into an IntegrityError nobody can read, and
    the value-shape rule has no database half at all — Postgres cannot see our
    pattern set — so this path had no protection whatsoever.
    """
    from ge_api.services.job_env import JobEnvRefused
    from ge_worker import store as store_module

    with pytest.raises(JobEnvRefused):
        await store_module.enqueue(
            session,
            harbor_job_config={"jobs": []},
            submitted_by="dev-contributor",
            env={"REWARDKIT_JUDGE": "sk-ant-api03-" + "Zq7Wm2p" * 8},
        )


async def test_giving_up_on_a_launch_destroys_the_credential_material(
    session, users, worker_settings, tmp_path
) -> None:
    """A launch that keeps failing is terminal, and nothing else cleaned up.

    `_materialise_credential_files` writes the 0600 `auth.json` just before
    `Popen`. If the launch raises, the job is nacked; on the last attempt
    `store.nack` marks it FAILED directly. `poll` never sees a job that never
    reached RUNNING and the lease sweep never sees one whose lease was already
    released — so the OAuth bundle stayed on disk permanently.
    """
    runner = FakeRunner()
    runner.submit_error = RuntimeError("docker daemon unreachable")
    service = make_service(session, runner, worker_settings)
    job = await service.submit(
        session, {"jobs": [{"name": "acme/widget"}]}, submitted_by="dev-contributor"
    )

    # Make each backed-off retry available without sleeping.
    for attempt in range(1, worker_settings.max_attempts + 1):
        job.available_at = datetime.now(UTC) - timedelta(seconds=1)
        await session.flush()
        await launch_next(service, session)
        assert job.attempts == attempt
        assert "docker daemon unreachable" in job.last_error
        if attempt < worker_settings.max_attempts:
            assert job.status is RunStatus.PENDING

    await session.refresh(job)
    assert job.status is RunStatus.FAILED
    assert job.attempts == worker_settings.max_attempts
    assert job.job_id in runner.discarded


async def test_cleanup_deferral_preserves_the_original_launch_error(
    session, users, worker_settings
) -> None:
    cleanup_secret = "cleanup-secret-value-must-not-persist"

    class CleanupRefusingRunner(FakeRunner):
        def discard_secrets(self, job_id: UUID) -> None:
            raise RuntimeError(cleanup_secret)

    runner = CleanupRefusingRunner()
    runner.submit_error = RuntimeError("original safe launch failure")
    service = make_service(session, runner, worker_settings)
    job = await service.submit(
        session, {"jobs": [{"name": "acme/widget"}]}, submitted_by="dev-contributor"
    )

    for _ in range(job.max_attempts):
        job.available_at = datetime.now(UTC) - timedelta(seconds=1)
        await session.flush()
        await launch_next(service, session)

    await session.refresh(job)
    assert job.status is RunStatus.RUNNING
    assert job.attempts == job.max_attempts
    assert job.terminalization_attempts == 1
    assert job.last_error == (
        "RuntimeError: original safe launch failure; runtime cleanup made no progress"
    )
    assert cleanup_secret not in job.last_error


async def test_failed_launch_keeps_true_runtime_shutdown_unproven(
    session, users, worker_settings
) -> None:
    class RuntimeUnknownRunner(FakeRunner):
        async def runtime_state(self, job_id: UUID) -> RuntimeState:
            return RuntimeState.UNKNOWN

        def discard_secrets(self, job_id: UUID) -> None:
            raise AssertionError("cleanup must not run while runtime is unproven")

    runner = RuntimeUnknownRunner()
    runner.submit_error = RuntimeError("original safe launch failure")
    service = make_service(session, runner, worker_settings)
    job = await service.submit(
        session, {"jobs": [{"name": "acme/widget"}]}, submitted_by="dev-contributor"
    )

    for _ in range(job.max_attempts):
        job.available_at = datetime.now(UTC) - timedelta(seconds=1)
        await session.flush()
        await launch_next(service, session)

    await session.refresh(job)
    assert job.status is RunStatus.RUNNING
    assert job.external_ref is None
    assert job.attempts == job.max_attempts
    assert job.terminalization_attempts == 0
    assert job.last_error == (
        "RuntimeError: original safe launch failure; "
        "runtime cleanup deferred: shutdown is not proven"
    )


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


async def test_failed_launch_progressive_cleanup_finishes_without_losing_progress(
    session, users, worker_settings
) -> None:
    progress = EvidenceCleanupResult(complete=False, progressed=True)
    complete = EvidenceCleanupResult(complete=True, progressed=True)
    runner, service, job = await _failed_launch_cleanup_case(
        session, worker_settings, [progress, progress, complete]
    )

    assert job.status is RunStatus.RUNNING
    assert job.external_ref is None
    assert job.attempts == job.max_attempts
    assert job.terminalization_attempts == 0
    assert runner.cleanup_calls == 1
    assert runner.retained_entries == 66

    await _expire_failed_launch_lease(session, service, job)
    assert job.status is RunStatus.RUNNING
    assert job.terminalization_attempts == 0
    assert runner.retained_entries == 2

    await _expire_failed_launch_lease(session, service, job)
    assert job.status is RunStatus.FAILED
    assert job.terminalization_attempts == 0
    assert runner.retained_entries == 0
    assert runner.cleanup_calls == 3
    assert runner.submit_calls == job.max_attempts
    assert runner.submissions == []
    assert job.last_error == "RuntimeError: fixed launch failure"


@pytest.mark.parametrize("provider_blocked", [False, True])
async def test_failed_launch_zero_progress_cleanup_is_bounded(
    session,
    users,
    worker_settings,
    monkeypatch: pytest.MonkeyPatch,
    provider_blocked: bool,
) -> None:
    warnings: list[str] = []
    monkeypatch.setattr(
        "ge_worker.service.logger.warning",
        lambda message, *args: warnings.append(message % args),
    )
    blocked = EvidenceCleanupResult(
        complete=False,
        progressed=False,
        provider_blocked=provider_blocked,
    )
    runner, service, job = await _failed_launch_cleanup_case(
        session, worker_settings, [blocked]
    )

    assert job.status is RunStatus.RUNNING
    assert job.external_ref is None
    assert job.attempts == job.max_attempts
    assert job.terminalization_attempts == 1
    assert runner.retained_entries == 130

    await _expire_failed_launch_lease(session, service, job)

    assert job.status is RunStatus.FAILED
    assert job.terminalization_attempts == job.max_attempts
    assert runner.retained_entries == 130
    assert runner.cleanup_calls == job.max_attempts
    assert runner.submit_calls == job.max_attempts
    assert runner.submissions == []
    assert job.last_error == "RuntimeError: fixed launch failure"
    assert any(
        "launch cleanup exhausted automatic retries" in warning for warning in warnings
    )
    assert any("janitor or manual remediation" in warning for warning in warnings)


async def test_blocked_grading_cleanup_preserves_failure_classification(
    session, users, worker_settings, tmp_path
) -> None:
    service = make_service(session, FakeRunner(), worker_settings)
    job = await service.submit(
        session, {"jobs": [{"name": "acme/widget"}]}, submitted_by="dev-contributor"
    )
    claimed = await claim(session, kinds=worker_settings.kinds)
    assert claimed is job
    wrapper, retained = await _add_grading_retry_wrapper(
        session, service, job, tmp_path
    )
    job.attempts = job.max_attempts
    job.terminalization_attempts = job.max_attempts - 1

    await service._finish_exhausted_launch_cleanup(
        session,
        job,
        error="retained evidence invalid",
        failure_reason="source_evidence_invalid",
        failure_retryable=False,
        failure_stage="grader",
        cleanup=EvidenceCleanupResult(
            complete=False,
            progressed=False,
            provider_blocked=True,
        ),
    )

    assert job.status is RunStatus.FAILED
    assert job.failure_stage == "grader"
    assert job.failure_reason == "source_evidence_invalid"
    assert job.failure_retryable is False
    assert not wrapper.exists()
    assert (retained / "result.json").read_text() == "retained"


async def test_failed_launch_blocked_cleanup_recovery_preserves_normal_failure(
    session, users, worker_settings
) -> None:
    blocked = EvidenceCleanupResult(
        complete=False, progressed=False, provider_blocked=True
    )
    complete = EvidenceCleanupResult(complete=True, progressed=True)
    runner, service, job = await _failed_launch_cleanup_case(
        session, worker_settings, [blocked, complete]
    )

    assert job.status is RunStatus.RUNNING
    assert job.terminalization_attempts == 1
    assert runner.retained_entries == 130

    await _expire_failed_launch_lease(session, service, job)

    assert job.status is RunStatus.FAILED
    assert job.terminalization_attempts == 1
    assert runner.retained_entries == 0
    assert runner.cleanup_calls == 2
    assert runner.submit_calls == job.max_attempts
    assert runner.submissions == []
    assert job.last_error == "RuntimeError: fixed launch failure"


async def test_interleaved_exhausted_launch_progress_resets_cleanup_bound(
    session, users, worker_settings
) -> None:
    blocked = EvidenceCleanupResult(
        complete=False, progressed=False, provider_blocked=True
    )
    progress = EvidenceCleanupResult(complete=False, progressed=True)
    complete = EvidenceCleanupResult(complete=True, progressed=True)
    sequence = [blocked, progress, blocked, progress, blocked, progress, complete]
    runner, service, job = await _failed_launch_cleanup_case(
        session, worker_settings, sequence
    )

    observed_attempts = [job.terminalization_attempts]
    for _ in sequence[1:]:
        await _expire_failed_launch_lease(session, service, job)
        observed_attempts.append(job.terminalization_attempts)
        if job.status is not RunStatus.RUNNING:
            break

    assert observed_attempts == [1, 0, 1, 0, 1, 0, 0]
    assert job.status is RunStatus.FAILED
    assert runner.cleanup_calls == len(sequence)
    assert runner.retained_entries == 0
    assert runner.submit_calls == job.max_attempts
    assert runner.submissions == []
    assert job.last_error == "RuntimeError: fixed launch failure"


async def test_a_recovered_status_poll_clears_its_error_from_the_row(
    session, users, runner, worker_settings
) -> None:
    from ge_worker.service import STATUS_CHECK_ERROR

    service = make_service(session, runner, worker_settings)
    await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    job = await launch_next(service, session)
    assert job is not None

    runner.status_errors = [RuntimeError("provider unreachable")]
    outcome = await service.poll(session, job)
    assert outcome.status is RunStatus.RUNNING
    assert (job.last_error or "").startswith(STATUS_CHECK_ERROR)

    outcome = await service.poll(session, job)
    assert outcome.status is RunStatus.RUNNING
    assert job.last_error is None


async def test_a_rollback_inside_one_poll_does_not_break_the_rest_of_the_tick(
    session, users, runner, worker_settings, monkeypatch
) -> None:
    """2026-09-14: a poll's rollback expired the rows the tick still held; the
    next read raised `MissingGreenlet` and the remaining jobs were skipped."""
    service = make_service(session, runner, worker_settings)
    runner.status_value = RunStatus.RUNNING
    await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    first = await launch_next(service, session)
    second = await launch_next(service, session)
    assert first is not None and second is not None
    first_id, second_id = first.job_id, second.job_id
    # The transaction clock gives both submissions the same timestamp.
    first.submitted_at = second.submitted_at - timedelta(seconds=1)
    await session.flush()

    polled: list[UUID] = []
    real_poll = service.poll

    async def poll_with_a_rollback(poll_session, job, *, finish=True):
        """Roll back the first job's poll; pass the others to the real one."""
        job_id = job.job_id  # read before the rollback, as production does
        polled.append(job_id)
        if job_id == first_id:
            # `_retry_after_terminal_error`: partial ingest flushed, then undone.
            job.last_error = "terminal result processing failed"
            await poll_session.flush()
            await poll_session.rollback()
            return PollOutcome(job_id=job_id, status=RunStatus.RUNNING)
        return await real_poll(poll_session, job, finish=finish)

    monkeypatch.setattr(service, "poll", poll_with_a_rollback)

    await drive(service)

    assert polled == [first_id, second_id]


@pytest.mark.parametrize("lane", ["gcpbatch", "docker"])
async def test_a_finished_job_has_no_runner_output_for_the_worker_to_discard(
    session, users, worker_settings, monkeypatch, lane
) -> None:
    """SN-U11: a batch lane extracts nothing here, so there is no scratch to
    discard; the docker lane's run folder is its record and is never touched."""

    class DiscardingRunner(FakeRunner):
        def __init__(self, **kwargs) -> None:
            super().__init__(**kwargs)
            self.trees_discarded: list[UUID] = []

        def discard_output(self, job_id: UUID) -> list[str]:
            self.trees_discarded.append(job_id)
            return ["agent", "grader"]

    runner = DiscardingRunner(result=job_result([trial_result()]))
    service = make_service(
        session, runner, worker_settings, trial_watcher=RecordingTrialWatcher()
    )
    monkeypatch.setattr(service, "_runner_for", lambda job, **kwargs: runner)
    await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    job = await launch_next(service, session)
    assert job is not None
    move_to_lane(job, lane)
    await session.flush()
    await service.poll(session, job)
    assert runner.trees_discarded == []  # never while the job runs
    runner.status_value = RunStatus.SUCCEEDED

    finished = await service.poll(session, job)
    await _drain_live_previews(service)

    assert finished.status is RunStatus.SUCCEEDED
    assert runner.trees_discarded == []


async def test_a_finished_docker_job_records_a_provider_phase_row_with_its_digest(
    session, users, worker_settings, tmp_path
) -> None:
    """457: a finished docker job's tree ships, recorded by a phase row. The fixture
    is `LocalHarborRunner.job_dir`: `<job_dir>/jobs/<job_id>` beside `harbor.log`."""
    from ge_core.adapters.local_storage import LocalFileStorage

    storage = LocalFileStorage(tmp_path / "cas")
    service = make_service(session, FakeRunner(), worker_settings, storage=storage)
    job = await service.submit(
        session, {"jobs": []}, submitted_by="dev-contributor", environment="docker"
    )
    job_dir = tmp_path / "runs" / str(job.job_id)
    output_dir = job_dir / "jobs" / str(job.job_id)
    output_dir.mkdir(parents=True)
    (output_dir / "result.json").write_text("{}")
    (job_dir / "harbor.log").write_text("harbor: done\n")
    job.output_dir = str(output_dir)
    await session.flush()
    await session.refresh(job, attribute_names=["provider_phases"])

    await service._discard_run_output(session, job)

    rows = {row.phase: row for row in job.provider_phases}
    assert rows["grader"].provider == "docker"
    assert rows["grader"].external_job_name == str(job.job_id)
    digest = rows["grader"].output_digest
    assert digest is not None and await storage.exists(digest)
    # 457: the row is durable and the upload confirmed, so the folder is gone.
    # A local-lane regrade now rebuilds its trial from the shipped tree.
    assert not job_dir.exists()


async def test_a_docker_job_outside_a_run_folder_is_neither_shipped_nor_removed(
    session, users, worker_settings, tmp_path
) -> None:
    """457: a CLI import's `output_dir` is a snapshot (`bundle_path` under
    `trial-artifacts`), so its grandparent is the bundle store, not a run folder."""
    from ge_core.adapters.local_storage import LocalFileStorage

    storage = LocalFileStorage(tmp_path / "cas")
    service = make_service(session, FakeRunner(), worker_settings, storage=storage)
    job = await service.submit(
        session, {"jobs": []}, submitted_by="dev-contributor", environment="docker"
    )
    snapshot = tmp_path / "bundles" / "trial-artifacts" / f"sha256-{'c0' * 32}"
    snapshot.mkdir(parents=True)
    (snapshot / "result.json").write_text("{}")
    job.output_dir = str(snapshot)
    await session.flush()
    await session.refresh(job, attribute_names=["provider_phases"])

    await service._discard_run_output(session, job)

    assert snapshot.is_dir()
    assert job.provider_phases == []


async def test_an_upload_past_its_deadline_is_dropped_and_the_job_still_finishes(
    session, users, worker_settings, tmp_path, monkeypatch
) -> None:
    """PR 451 Codex security: the upload is awaited inside the poll loop, so a huge
    run folder (`LocalHarborRunner.job_dir`) held up every other local job."""
    from ge_core.adapters.local_storage import LocalFileStorage
    from ge_worker import service as worker_service

    class Stalled(LocalFileStorage):
        async def put_dir_layered(self, source: Path, *, resolve_links=False):
            """Never returns, so only the ship deadline ends the upload."""
            await asyncio.sleep(3600)

    monkeypatch.setattr(worker_service, "_SHIP_DEADLINE_SECONDS", 0.05)
    storage = Stalled(tmp_path / "cas")
    service = make_service(session, FakeRunner(), worker_settings, storage=storage)
    job = await service.submit(
        session, {"jobs": []}, submitted_by="dev-contributor", environment="docker"
    )
    job_dir = tmp_path / "runs" / str(job.job_id)
    output_dir = job_dir / "jobs" / str(job.job_id)
    output_dir.mkdir(parents=True)
    job.output_dir = str(output_dir)
    await session.flush()
    await session.refresh(job, attribute_names=["provider_phases"])

    await asyncio.wait_for(service._discard_run_output(session, job), timeout=5)

    assert job.provider_phases == []
    assert output_dir.is_dir()


async def test_a_cancelled_docker_job_ships_its_run_folder(
    session, users, worker_settings, tmp_path
) -> None:
    """457: `_finish_cancellation` acks CANCELLED too; a cancelled run's partial
    folder (`<job_dir>/jobs/<job_id>`, as `LocalHarborRunner` writes it) ships."""
    from ge_core.adapters.local_storage import LocalFileStorage

    complete = EvidenceCleanupResult(complete=True, progressed=True)
    runner, service, job = await _cleanup_cancellation_case(
        session, worker_settings, [complete]
    )
    service._services = replace(
        service._services, storage=LocalFileStorage(tmp_path / "cas")
    )
    job_dir = tmp_path / "runs" / str(job.job_id)
    output_dir = job_dir / "jobs" / str(job.job_id)
    output_dir.mkdir(parents=True)
    (job_dir / "harbor.log").write_text("harbor: cancelled\n")
    job.output_dir = str(output_dir)
    await session.flush()

    outcome = await service.poll(session, job)
    await session.refresh(job, attribute_names=["provider_phases"])

    assert outcome.status is RunStatus.CANCELLED
    rows = {row.phase: row for row in job.provider_phases}
    assert rows["grader"].output_digest is not None


async def test_a_docker_upload_keeps_its_folder_until_exists_confirms_it(
    session, users, worker_settings, tmp_path
) -> None:
    """457: an unconfirmed upload -- `exists(digest)` still false -- leaves the
    folder and records no phase row, the point batch confirms before deleting (449)."""
    from ge_core.adapters.local_storage import LocalFileStorage

    class UnconfirmedStorage(LocalFileStorage):
        def __init__(self, root: Path) -> None:
            super().__init__(root)
            self.exists_calls = 0

        async def exists(self, digest: str) -> bool:
            self.exists_calls += 1
            return False

    storage = UnconfirmedStorage(tmp_path / "cas")
    service = make_service(session, FakeRunner(), worker_settings, storage=storage)
    job = await service.submit(
        session, {"jobs": []}, submitted_by="dev-contributor", environment="docker"
    )
    job_dir = tmp_path / "runs" / str(job.job_id)
    output_dir = job_dir / "jobs" / str(job.job_id)
    output_dir.mkdir(parents=True)
    (output_dir / "result.json").write_text("{}")
    job.output_dir = str(output_dir)
    await session.flush()
    await session.refresh(job, attribute_names=["provider_phases"])

    await service._discard_run_output(session, job)

    # The upload really ran and was really checked -- a no-op path would
    # otherwise pass this test without exercising the confirmation gate at all.
    assert storage.exists_calls >= 1

    assert job_dir.is_dir()
    assert job.provider_phases == []


async def test_a_docker_upload_failure_keeps_the_folder_and_the_job_still_succeeds(
    session, users, worker_settings, tmp_path, monkeypatch
) -> None:
    """457: an upload failure logs and returns; the job still finishes, the same
    as a batch scratch-discard failure never fails one (445)."""
    from ge_core.adapters.local_storage import LocalFileStorage

    class FailingStorage(LocalFileStorage):
        def __init__(self, root: Path) -> None:
            super().__init__(root)
            self.put_dir_layered_calls = 0

        async def put_dir_layered(self, source: Path, *, resolve_links=False):
            """Count the call and fail as an unreachable bucket would."""
            self.put_dir_layered_calls += 1
            raise OSError("bucket unreachable")

    class RealFolderRunner(FakeRunner):
        async def submit(self, spec: JobSpec) -> RunHandle:
            self.submissions.append(spec)
            job_dir = tmp_path / "runs" / str(spec.job_id)
            output_dir = job_dir / "jobs" / str(spec.job_id)
            output_dir.mkdir(parents=True)
            (output_dir / "result.json").write_text("{}")
            return RunHandle(
                job_id=spec.job_id,
                status=RunStatus.RUNNING,
                external_ref="4242",
                output_dir=output_dir,
                started_at=datetime.now(UTC),
            )

    storage = FailingStorage(tmp_path / "cas")
    runner = RealFolderRunner(result=job_result([trial_result()]))
    service = make_service(
        session,
        runner,
        worker_settings,
        storage=storage,
        trial_watcher=RecordingTrialWatcher(),
    )
    monkeypatch.setattr(service, "_runner_for", lambda job, **kwargs: runner)
    await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    job = await launch_next(service, session)
    assert job is not None
    job.environment = "docker"
    await session.flush()
    await service.poll(session, job)
    runner.status_value = RunStatus.SUCCEEDED

    finished = await service.poll(session, job)
    await _drain_live_previews(service)

    job_dir = tmp_path / "runs" / str(job.job_id)
    assert finished.status is RunStatus.SUCCEEDED
    assert job_dir.is_dir()
    assert job.provider_phases == []
    # The upload really was attempted and really failed -- a no-op path would
    # otherwise pass this test without ever calling storage.
    assert storage.put_dir_layered_calls == 1


async def test_a_gcpbatch_job_is_never_uploaded_through_the_docker_ship_path(
    session, users, worker_settings, monkeypatch, tmp_path
) -> None:
    """457: `LOCAL_SHIP_LANES` names only the docker lane; a gcpbatch job's tree
    is still discarded through its own runner, never uploaded here."""
    from ge_core.adapters.local_storage import LocalFileStorage

    class SpyStorage(LocalFileStorage):
        def __init__(self, root: Path) -> None:
            super().__init__(root)
            self.put_dir_layered_calls = 0

        async def put_dir_layered(self, source: Path, *, resolve_links=False):
            """Count the call, then store as the real adapter does."""
            self.put_dir_layered_calls += 1
            return await super().put_dir_layered(source, resolve_links=resolve_links)

    class DiscardingRunner(FakeRunner):
        def discard_output(self, job_id: UUID) -> list[str]:
            return ["agent", "grader"]

    storage = SpyStorage(tmp_path / "cas")
    runner = DiscardingRunner(result=job_result([trial_result()]))
    service = make_service(
        session,
        runner,
        worker_settings,
        storage=storage,
        trial_watcher=RecordingTrialWatcher(),
    )
    monkeypatch.setattr(service, "_runner_for", lambda job, **kwargs: runner)
    await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    job = await launch_next(service, session)
    assert job is not None
    move_to_lane(job, "gcpbatch")
    await session.flush()
    await service.poll(session, job)
    runner.status_value = RunStatus.SUCCEEDED

    finished = await service.poll(session, job)
    await _drain_live_previews(service)

    assert finished.status is RunStatus.SUCCEEDED
    assert storage.put_dir_layered_calls == 0
    assert job.provider_phases == []


async def test_a_batch_lane_job_gets_no_preview_work_from_the_worker(
    session, users, worker_settings, monkeypatch
) -> None:
    """445: a batch VM publishes its preview to the bucket and the API reads it
    there, so the worker neither watches, pulls, nor seals for that lane. Replaces
    the four relay-pull tests (pull each poll, pull before sealing, and the two
    waits for an in-flight pull): there is no pull left to order against."""
    runner = FakeRunner(result=job_result([trial_result()]))
    watcher = RecordingTrialWatcher()
    service = make_service(session, runner, worker_settings, trial_watcher=watcher)
    monkeypatch.setattr(service, "_runner_for", lambda job, **kwargs: runner)
    await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    job = await launch_next(service, session)
    assert job is not None and job.output_dir is not None
    move_to_lane(job, "gcpbatch")
    await session.flush()

    running = await service.poll(session, job)
    await _drain_live_previews(service)
    runner.status_value = RunStatus.SUCCEEDED
    finished = await service.poll(session, job)
    await _drain_live_previews(service)

    assert running.status is RunStatus.RUNNING
    assert finished.status is RunStatus.SUCCEEDED
    assert watcher.calls == [] and watcher.reconciliations == []


async def test_a_running_trial_is_polled_without_runner_preparation(
    session, users, runner, worker_settings, monkeypatch
) -> None:
    """A worker upgrade must keep observing an already-running VM."""
    service = make_service(session, runner, worker_settings)
    await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    job = await launch_next(service, session)
    assert job is not None
    move_to_lane(job, "gcpbatch")

    async def prepare(*args):
        """A moved toolchain would need preparation only before another launch."""
        raise AssertionError("running trial requested a build")

    async def status(*args, session=None):
        """The existing VM keeps reporting its current execution state."""
        return RunHandle(job_id=job.job_id, status=RunStatus.RUNNING)

    monkeypatch.setattr(service, "_prepare_runner_image", prepare)
    monkeypatch.setattr(service, "_runner_status", status)
    outcome = await service.poll(session, job)
    assert outcome.status is RunStatus.RUNNING
    assert outcome.error is None
    assert job.last_error is None


@pytest.mark.parametrize(
    "case", ["pending", "failed_live", "failed_stopped", "failed_async"]
)
async def test_runner_preparation_at_a_phase_boundary_preserves_observation(
    session, users, runner, worker_settings, monkeypatch, case
) -> None:
    """A phase waits or fails only after cancellation confirms its runtime stopped."""
    from unittest.mock import AsyncMock

    from ge_core.runner_images import RunnerPreparationFailed, prepare_before_launch

    service = make_service(session, runner, worker_settings)
    await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    job = await launch_next(service, session)
    assert job is not None
    move_to_lane(job, "gcpbatch")

    async def status(*args, session=None):
        """The finished predecessor reaches an adapter's new-phase boundary."""
        await prepare_before_launch()
        raise AssertionError("unprepared phase was launched")

    preparation = AsyncMock(return_value=10)
    if case != "pending":
        preparation.side_effect = RunnerPreparationFailed("build failed")
    monkeypatch.setattr(service, "_prepare_runner_image", preparation)
    monkeypatch.setattr(service, "_runner_status", status)
    cancel = AsyncMock(
        return_value=RunHandle(
            job_id=job.job_id,
            status=RunStatus.CANCELLED
            if case == "failed_stopped"
            else RunStatus.RUNNING,
        )
    )
    finish = AsyncMock(
        return_value=PollOutcome(job_id=job.job_id, status=RunStatus.FAILED)
    )
    monkeypatch.setattr(service, "_runner_cancel", cancel)
    monkeypatch.setattr(service, "_claim_and_finish_observed_terminal", finish)
    outcome = await service.poll(session, job)
    if case == "failed_stopped":
        assert outcome.status is RunStatus.FAILED
        stopped = finish.await_args.args[-1]
        assert stopped.failure_reason == "runner_image_preparation_failed"
        assert stopped.failure_retryable is False
    else:
        assert outcome.status is RunStatus.RUNNING
        finish.assert_not_awaited()
    if case == "pending":
        cancel.assert_not_awaited()
    else:
        cancel.assert_awaited_once()
    if case == "failed_async":
        await session.commit()
        await session.refresh(job)
        assert job.runner_image_error == "build failed"
        monkeypatch.setattr(
            service,
            "_runner_status",
            AsyncMock(
                return_value=RunHandle(job_id=job.job_id, status=RunStatus.CANCELLED)
            ),
        )
        await service.poll(session, job)
        stopped = finish.await_args.args[-1]
        assert stopped.status is RunStatus.FAILED
        assert stopped.failure_reason == "runner_image_preparation_failed"
        assert stopped.failure_retryable is False
        assert stopped.error == "build failed"


async def test_gcp_preparation_pause_is_committed_in_the_job_handle(
    session, engine, users, runner, worker_settings, monkeypatch, tmp_path
):
    """A host replacement recovers the preparation clock from durable handle rows."""
    from unittest.mock import AsyncMock

    from sqlalchemy.ext.asyncio import async_sessionmaker

    from ge_api.db.tables import RunnerHandle
    from ge_api.services.runner_handles import PostgresHandleStore
    from ge_core.adapters.gcp_batch_runner import GcpBatchRunner
    from ge_core.gcp_batch.handle import GcpBatchHandle
    from ge_core.gcp_batch.testing import Harness

    service = make_service(session, runner, worker_settings)
    await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    job = await launch_next(service, session)
    assert job is not None
    factory = async_sessionmaker(engine, expire_on_commit=False)
    h = Harness(tmp_path)
    h.runner._handles = PostgresHandleStore(factory)
    try:
        handle = await h.runner.submit(h.spec(job.job_id))
        job.environment = "gcpbatch"
        job.external_ref = handle.external_ref
        await session.flush()
        monkeypatch.setattr(
            service, "_prepare_runner_image", AsyncMock(return_value=10)
        )
        monkeypatch.setattr(service, "_schedule_live_preview", lambda _: None)

        async def status(_, handle, *, session=None):
            """Use the real GCP phase boundary beneath the worker callback."""
            return await h.runner.status(handle)

        monkeypatch.setattr(service, "_runner_status", status)
        assert (await service.poll(session, job)).status is RunStatus.RUNNING
        await session.commit()
        await session.refresh(job)
        persisted = GcpBatchHandle.model_validate_json(job.external_ref)
        assert persisted.live().runner_preparation_held_at == h.now
        assert persisted.live().job_name is None
        assert h.batch.requests == []
        saved = await PostgresHandleStore(factory).load(job.job_id)
        assert saved is not None
        assert GcpBatchHandle.model_validate_json(saved) == persisted
        replacement = GcpBatchRunner(
            tmp_path / "replacement-host" / "runs",
            settings=h.settings,
            task_cas=h.runner._task_cas,
            clients=h._clients,
            handles=PostgresHandleStore(factory),
            clock=lambda: h.now,
        )
        assert not replacement.job_dir(job.job_id).exists()
        recovered = await replacement._rehydrate(RunHandle(job_id=job.job_id))
        assert recovered.live().runner_preparation_held_at == h.now
        assert recovered.live().job_name is None
        assert h.batch.requests == []
    finally:
        async with factory() as cleanup:
            await cleanup.execute(
                sa.delete(RunnerHandle).where(RunnerHandle.job_id == job.job_id)
            )
            await cleanup.commit()


async def test_retirement_failures_do_not_requery_the_terminal_job(
    session, users, runner, worker_settings, monkeypatch
) -> None:
    """Retrying a failed watcher retirement does not poll the terminal job row."""

    class FlakyWatcher(RecordingTrialWatcher):
        """Fail two retirements before succeeding."""

        attempts = 0

        def retire_job(self, output_dir) -> None:
            """Raise twice, then retire."""
            self.attempts += 1
            if self.attempts < 3:
                raise OSError("transient")
            super().retire_job(output_dir)

    watcher = FlakyWatcher()
    service = make_service(session, runner, worker_settings, trial_watcher=watcher)
    read_row = service._job_is_live
    reads = []
    parked = asyncio.Event()

    async def spy(job_id):
        """Record each actual row read and signal the initial live read."""
        live = await read_row(job_id)
        reads.append(live)
        if live:
            parked.set()
        return live

    monkeypatch.setattr(service, "_job_is_live", spy)
    monkeypatch.setattr("ge_worker.service._PREVIEW_RETIRE_RETRY_SECONDS", 0.01)
    await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    job = await launch_next(service, session)
    assert job is not None and job.output_dir is not None
    await service.poll(session, job)
    await _drain_live_previews(service)
    wait = service._preview_waits[job.job_id]
    await asyncio.wait_for(parked.wait(), timeout=10)
    job.status = RunStatus.FAILED
    await session.flush()
    worker_wakes.receive(None, 0, LIVE_CHANNEL, f"job:{job.job_id}")
    await asyncio.wait({wait}, timeout=5)
    assert wait.done()
    assert watcher.attempts == 3
    assert reads == [True, False]


async def test_repeated_preview_retirement_failures_use_the_job_retry_window(
    session, users, runner, worker_settings, monkeypatch
) -> None:
    """Repeated failures use the existing job-step maximum retry interval."""
    from ge_worker.workflows.retry import STEP_RETRY

    class FlakyWatcher(RecordingTrialWatcher):
        """Fail eight retirements before succeeding."""

        attempts = 0

        def retire_job(self, output_dir) -> None:
            """Raise eight times, then retire."""
            self.attempts += 1
            if self.attempts <= 8:
                raise OSError("transient")
            super().retire_job(output_dir)

    watcher = FlakyWatcher()
    service = make_service(session, runner, worker_settings, trial_watcher=watcher)
    parked = _spy_first_read(service, monkeypatch)
    await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    job = await launch_next(service, session)
    assert job is not None and job.output_dir is not None
    await service.poll(session, job)
    await _drain_live_previews(service)
    wait = service._preview_waits[job.job_id]
    await asyncio.wait_for(parked.wait(), timeout=10)
    delays = []

    async def expire(awaitable, *, timeout):
        """Record a retry wait and expire it without wall-clock sleeping."""
        delays.append(timeout)
        awaitable.close()
        await asyncio.sleep(0)
        raise TimeoutError

    monkeypatch.setattr(asyncio, "wait_for", expire)
    job.status = RunStatus.FAILED
    await session.flush()
    worker_wakes.receive(None, 0, LIVE_CHANNEL, f"job:{job.job_id}")
    await asyncio.wait({wait}, timeout=5)
    assert wait.done()
    assert watcher.attempts == 9
    assert STEP_RETRY.maximum_interval is not None
    maximum = STEP_RETRY.maximum_interval.total_seconds()
    assert max(delays) <= maximum
    assert delays[-2:] == [maximum, maximum]


async def test_notice_during_failed_retirement_rechecks_a_requeued_job(
    session, users, runner, worker_settings, monkeypatch
) -> None:
    """A new row event interrupts the failure wait and preserves a live preview."""

    class FlakyWatcher(RecordingTrialWatcher):
        """Fail the first retirement."""

        attempts = 0

        def retire_job(self, output_dir) -> None:
            """Raise once, then record a retirement."""
            self.attempts += 1
            if self.attempts == 1:
                raise OSError("transient")
            super().retire_job(output_dir)

    watcher = FlakyWatcher()
    service = make_service(session, runner, worker_settings, trial_watcher=watcher)
    read_row = service._job_is_live
    reads = []
    parked = asyncio.Event()
    rechecked = asyncio.Event()

    async def spy(job_id):
        """Record actual row reads and signal initial and requeued live reads."""
        live = await read_row(job_id)
        reads.append(live)
        if len(reads) == 1:
            parked.set()
        elif len(reads) == 3:
            rechecked.set()
        return live

    monkeypatch.setattr(service, "_job_is_live", spy)
    await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    job = await launch_next(service, session)
    assert job is not None and job.output_dir is not None
    await service.poll(session, job)
    await _drain_live_previews(service)
    wait = service._preview_waits[job.job_id]
    await asyncio.wait_for(parked.wait(), timeout=10)
    original_wait_for = asyncio.wait_for

    async def requeue(awaitable, *, timeout):
        """Commit a live-row notice while the failed retirement is waiting."""
        monkeypatch.setattr(asyncio, "wait_for", original_wait_for)
        job.status = RunStatus.RUNNING
        await session.flush()
        worker_wakes.receive(None, 0, LIVE_CHANNEL, f"job:{job.job_id}")
        return await original_wait_for(awaitable, timeout=timeout)

    monkeypatch.setattr(asyncio, "wait_for", requeue)
    job.status = RunStatus.FAILED
    await session.flush()
    worker_wakes.receive(None, 0, LIVE_CHANNEL, f"job:{job.job_id}")
    observed = asyncio.create_task(rechecked.wait())
    try:
        await asyncio.wait({observed}, timeout=5)
        assert observed.done()
        assert reads == [True, False, True]
        assert watcher.attempts == 1
        assert job.job_id in service._preview_outputs
    finally:
        observed.cancel()
        wait.cancel()
        await asyncio.gather(observed, wait, return_exceptions=True)


# Preview-wait tests stay beside the other preview and retirement tests here, since
# they share this module's RecordingTrialWatcher, make_service and
# _drain_live_previews helpers; moving only some would split that suite (2279 review).
async def test_preview_retirement_recovers_when_terminal_read_fails_once(
    session, users, runner, worker_settings, monkeypatch
) -> None:
    """A row read that fails after the terminal notice does not strand the watcher."""
    watcher = RecordingTrialWatcher()
    service = make_service(session, runner, worker_settings, trial_watcher=watcher)
    parked = asyncio.Event()
    read_row = service._job_is_live
    reads = 0

    async def fail_terminal_read_once(job_id):
        """Fail the first read after the live row has been observed."""
        nonlocal reads
        reads += 1
        if reads == 2:
            raise OSError("transient database failure")
        live = await read_row(job_id)
        if live:
            parked.set()
        return live

    monkeypatch.setattr(service, "_job_is_live", fail_terminal_read_once)
    monkeypatch.setattr("ge_worker.service._PREVIEW_RETIRE_RETRY_SECONDS", 0.01)
    await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    job = await launch_next(service, session)
    assert job is not None and job.output_dir is not None
    await service.poll(session, job)
    await _drain_live_previews(service)
    wait = service._preview_waits[job.job_id]
    await asyncio.wait_for(parked.wait(), timeout=10)
    job.status = RunStatus.FAILED
    await session.flush()
    worker_wakes.receive(None, 0, LIVE_CHANNEL, f"job:{job.job_id}")
    try:
        await asyncio.wait({wait}, timeout=0.5)
        assert wait.done()
        assert watcher.retired == [Path(job.output_dir)]
    finally:
        wait.cancel()
        await asyncio.gather(wait, return_exceptions=True)


async def test_preview_read_backoff_starts_over_once_the_row_reads_live(
    session, users, runner, worker_settings, monkeypatch
) -> None:
    """A read that finds the row live ends a failure streak, so the next failed read
    waits the first backoff again."""
    from ge_worker.service import _notice_or_backoff as backoff

    watcher = RecordingTrialWatcher()
    service = make_service(session, runner, worker_settings, trial_watcher=watcher)
    parked = asyncio.Event()
    relived = asyncio.Event()
    read_row = service._job_is_live
    reads = 0

    async def flaky_read(job_id):
        """Fail reads 2, 3 and 5; the others read the row."""
        nonlocal reads
        reads += 1
        if reads in (2, 3, 5):
            raise OSError("transient database failure")
        live = await read_row(job_id)
        if reads == 1:
            parked.set()
        elif reads == 4:
            relived.set()
        return live

    monkeypatch.setattr(service, "_job_is_live", flaky_read)
    monkeypatch.setattr("ge_worker.service._PREVIEW_RETIRE_RETRY_SECONDS", 0.01)
    await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    job = await launch_next(service, session)
    assert job is not None and job.output_dir is not None
    await service.poll(session, job)
    await _drain_live_previews(service)
    wait = service._preview_waits[job.job_id]
    await asyncio.wait_for(parked.wait(), timeout=10)
    delays = []

    async def record(changed, retry):
        """Record each failure backoff and wait it out for real."""
        delays.append(retry)
        return await backoff(changed, retry)

    monkeypatch.setattr("ge_worker.service._notice_or_backoff", record)
    worker_wakes.receive(None, 0, LIVE_CHANNEL, f"job:{job.job_id}")
    live_again = asyncio.create_task(relived.wait())
    try:
        await asyncio.wait({live_again}, timeout=10)
        assert live_again.done()
        job.status = RunStatus.FAILED
        await session.flush()
        worker_wakes.receive(None, 0, LIVE_CHANNEL, f"job:{job.job_id}")
        await asyncio.wait({wait}, timeout=5)
        assert wait.done()
        assert delays == [0.01, 0.02, 0.01]
        assert watcher.retired == [Path(job.output_dir)]
    finally:
        live_again.cancel()
        wait.cancel()
        await asyncio.gather(live_again, wait, return_exceptions=True)


async def test_a_notice_on_a_row_still_not_live_keeps_the_retirement_backoff(
    session, users, runner, worker_settings, monkeypatch
) -> None:
    """When a notice finds the row still not live, retirement retries on the streak's
    backoff, since that read does not end the retirement failures."""
    from ge_worker.service import _notice_or_backoff as backoff

    class FlakyWatcher(RecordingTrialWatcher):
        """Fail three retirements before succeeding."""

        attempts = 0

        def retire_job(self, output_dir) -> None:
            """Raise three times, then retire."""
            self.attempts += 1
            if self.attempts <= 3:
                raise OSError("transient")
            super().retire_job(output_dir)

    watcher = FlakyWatcher()
    service = make_service(session, runner, worker_settings, trial_watcher=watcher)
    parked = _spy_first_read(service, monkeypatch)
    monkeypatch.setattr("ge_worker.service._PREVIEW_RETIRE_RETRY_SECONDS", 0.01)
    await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    job = await launch_next(service, session)
    assert job is not None and job.output_dir is not None
    await service.poll(session, job)
    await _drain_live_previews(service)
    wait = service._preview_waits[job.job_id]
    await asyncio.wait_for(parked.wait(), timeout=10)
    retries = []

    async def record(changed, retry):
        """Record each retirement backoff, with a row notice during the second."""
        retries.append(retry)
        if len(retries) == 2:
            worker_wakes.receive(None, 0, LIVE_CHANNEL, f"job:{job.job_id}")
        return await backoff(changed, retry)

    monkeypatch.setattr("ge_worker.service._notice_or_backoff", record)
    job.status = RunStatus.FAILED
    await session.flush()
    worker_wakes.receive(None, 0, LIVE_CHANNEL, f"job:{job.job_id}")
    await asyncio.wait({wait}, timeout=5)
    assert wait.done()
    assert watcher.attempts == 4
    assert retries == [0.01, 0.02, 0.02]


async def test_a_reconnect_rereads_a_row_that_stopped_being_live_while_disconnected(
    session, users, runner, worker_settings, monkeypatch
) -> None:
    """A row that turned terminal while the listener was down sends no notice, so the
    reconnect's resync is what wakes the wait to read it again and retire."""
    wakes = WorkerWakes()
    monkeypatch.setattr("ge_worker.service.worker_wakes", wakes)
    wakes.resync()
    watcher = RecordingTrialWatcher()
    service = make_service(session, runner, worker_settings, trial_watcher=watcher)
    reads: list[bool] = []
    read_done = [asyncio.Event(), asyncio.Event(), asyncio.Event()]
    read_row = service._job_is_live

    async def spy(job_id):
        """Read the row as the worker does, signalling each read."""
        live = await read_row(job_id)
        reads.append(live)
        read_done[min(len(reads), 3) - 1].set()
        return live

    monkeypatch.setattr(service, "_job_is_live", spy)
    await service.submit(session, {"jobs": []}, submitted_by="dev-contributor")
    job = await launch_next(service, session)
    assert job is not None and job.output_dir is not None
    await service.poll(session, job)
    await _drain_live_previews(service)
    wait = service._preview_waits[job.job_id]
    try:
        await asyncio.wait_for(read_done[0].wait(), timeout=10)
        wakes.disconnect()
        await asyncio.wait_for(read_done[1].wait(), timeout=10)
        job.status = RunStatus.FAILED
        await session.flush()
        await asyncio.wait({wait}, timeout=0.2)
        assert not wait.done()
        wakes.resync()
        await asyncio.wait({wait}, timeout=5)
        assert wait.done()
        assert reads == [True, True, False]
        assert watcher.retired == [Path(job.output_dir)]
    finally:
        wait.cancel()
        await asyncio.gather(wait, return_exceptions=True)

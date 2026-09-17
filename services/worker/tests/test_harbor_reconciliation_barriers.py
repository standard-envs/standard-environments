"""R14a: blocking evidence operations preserve lease and terminal ordering."""

from __future__ import annotations

import asyncio
import inspect
import json
import threading
from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from reference_receipt_stager import ReferenceRunBinding, stage_reference_run
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.tables import Agent, JobSubmission, Model, Trial
from ge_api.services.results import ingest_job_result
from ge_core.adapters.factory import build_services
from ge_core.config import Settings
from ge_core.harbor import evidence as harbor_evidence
from ge_core.harbor.evidence import EvidenceCleanupResult
from ge_core.ports.runner import JobSpec, RunHandle, RunStatus
from ge_worker import store
from ge_worker.service import JobService
from ge_worker.settings import WorkerSettings

FIXTURE = Path(__file__).parent / "data/harbor_criterion_judged_v1/recovery"
AUTHORITY_KEY = "_ge_evidence_authority"
AUTHORITY_REASON_KEY = "_ge_evidence_reason"
BarrierName = Literal[
    "artifact_read",
    "artifact_hmac",
    "receipt_temp",
    "receipt_seal",
    "receipt_publish",
    "cleanup",
]


#: A loop blocked by the barrier never finishes a heartbeat at all; the bound
#: only absorbs CI load (2026-09-16: 1 s tripped beside the local-Harbor test).
HEARTBEAT_BOUND_SECONDS = 5


class _Barrier:
    """One test-only, once-consumed blocking operation."""

    def __init__(self, name: BarrierName) -> None:
        self.name = name
        self.reached = threading.Event()
        self.release = threading.Event()
        self.operation_counts: Counter[str] = Counter()
        self.consumed_counts: Counter[str] = Counter()
        self.timed_out = False

    def consume(self, name: BarrierName) -> None:
        self.operation_counts[name] += 1
        if name != self.name:
            return
        if self.consumed_counts[name]:
            raise AssertionError(f"configured barrier repeated: {name}")
        self.consumed_counts[name] += 1
        self.reached.set()
        if not self.release.wait(timeout=3):
            # A pre-GREEN event-loop block must fail instead of hanging pytest.
            self.timed_out = True

    async def wait_until_reached(self) -> bool:
        return await asyncio.to_thread(self.reached.wait, 1.5)

    def assert_consumed_once(self) -> None:
        assert self.operation_counts[self.name] == 1
        assert self.consumed_counts[self.name] == 1
        assert not self.timed_out


class _FaultOps(harbor_evidence._RealOps):  # noqa: SLF001 - required private R14a seam
    """Test-only scripted barriers; production never constructs or selects this."""

    def __init__(self, barrier: _Barrier) -> None:
        super().__init__()
        self.barrier = barrier

    def provider_session_state(self, _session_id: str) -> Literal["absent"]:
        return "absent"

    def read_bytes(self, path: Path) -> bytes:
        if path.name == "reward-details.json":
            self.barrier.consume("artifact_read")
        return super().read_bytes(path)

    def artifact_hmac(
        self,
        key: bytes,
        relative: str,
        identity: dict[object, object],
        payload: bytes,
    ) -> str:
        if relative.endswith("/reward-details.json"):
            self.barrier.consume("artifact_hmac")
        return super().artifact_hmac(key, relative, identity, payload)

    def write_receipt_temp(self, path: Path, payload: bytes) -> None:
        self.barrier.consume("receipt_temp")
        super().write_receipt_temp(path, payload)

    def seal_receipt_temp(self, path: Path) -> None:
        self.barrier.consume("receipt_seal")
        super().seal_receipt_temp(path)

    def publish_receipt(self, temporary: Path, receipt: Path, state_dir: Path) -> None:
        self.barrier.consume("receipt_publish")
        super().publish_receipt(temporary, receipt, state_dir)

    def unlink(self, name: str, *, dir_fd: int) -> None:
        if (
            self.barrier.name == "cleanup"
            and not self.barrier.consumed_counts["cleanup"]
        ):
            self.barrier.consume("cleanup")
        super().unlink(name, dir_fd=dir_fd)


class _FrozenClock:
    """Exclude an intentional ordering barrier from R12's separate GC budget."""

    @staticmethod
    def monotonic() -> float:
        return 0.0


def _stage(tmp_path: Path, platform_job_id: UUID):
    destination = tmp_path / f"reference-stage-{platform_job_id}"
    output = destination / "output"
    output.mkdir(parents=True)
    identity = output.stat()
    harbor_result = json.loads((FIXTURE / "result.json").read_text())
    staged = stage_reference_run(
        capture=FIXTURE,
        destination=destination,
        binding=ReferenceRunBinding(
            platform_job_id=platform_job_id,
            harbor_job_id=UUID(harbor_result["id"]),
            output_device=identity.st_dev,
            output_inode=identity.st_ino,
            launch_nonce=uuid4(),
        ),
        hmac_key=bytes(range(32)),
    )
    return staged, harbor_result


async def _leased_job(
    session: AsyncSession, *, submitted_by: str | None
) -> JobSubmission:
    job = await store.enqueue(
        session,
        harbor_job_config=json.loads((FIXTURE / "lock.json").read_text()),
        submitted_by=submitted_by,
        environment="docker",
    )
    job.status = RunStatus.RUNNING
    job.external_ref = "already-paid-terminal-run"
    job.lease_token = uuid4()
    job.lease_expires_at = datetime.now(UTC) + timedelta(seconds=30)
    await session.commit()
    return job


async def _heartbeat_once(
    factory: async_sessionmaker[AsyncSession], job_id: UUID
) -> datetime:
    async with factory() as heartbeat_session:
        job = await heartbeat_session.get(JobSubmission, job_id)
        assert job is not None
        await store.heartbeat(heartbeat_session, job, lease_seconds=120)
        expires = job.lease_expires_at
        assert expires is not None
        await heartbeat_session.commit()
        return expires


@pytest.mark.parametrize(
    "barrier_name",
    [
        "artifact_read",
        "artifact_hmac",
        "receipt_temp",
        "receipt_seal",
        "receipt_publish",
    ],
)
async def test_r14a_reconciliation_barriers_leave_event_loop_free_for_lease_work(
    session: AsyncSession,
    users,
    engine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    barrier_name: BarrierName,
) -> None:
    """Every blocking read/HMAC/sealer operation is reached once off-loop."""

    job = await _leased_job(session, submitted_by="dev-contributor")
    staged, harbor_result = _stage(tmp_path, job.job_id)
    barrier = _Barrier(barrier_name)
    ops = _FaultOps(barrier)
    monkeypatch.setattr(harbor_evidence, "_RealOps", lambda: ops)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as setup:
        lease_probe = await _leased_job(setup, submitted_by=None)
        lease_probe_id = lease_probe.job_id
        previous_expiry = lease_probe.lease_expires_at

    ingest = asyncio.create_task(
        ingest_job_result(
            session,
            job.job_id,
            harbor_result,
            submitted_by=job.submitted_by,
            output_dir=staged.output_dir,
        )
    )
    try:
        assert await barrier.wait_until_reached(), (
            f"barrier not reached: {barrier_name}"
        )
        renewed_expiry = await asyncio.wait_for(
            _heartbeat_once(factory, lease_probe_id), timeout=HEARTBEAT_BOUND_SECONDS
        )
        assert previous_expiry is not None
        assert renewed_expiry > previous_expiry
    finally:
        barrier.release.set()

    summary = await asyncio.wait_for(ingest, timeout=5)
    await session.commit()
    barrier.assert_consumed_once()
    assert summary.n_trials == 1
    receipt = staged.child_exit_path.parent / "receipt.json"
    assert receipt.is_file()
    trial = await session.scalar(sa.select(Trial).where(Trial.job_id == job.job_id))
    assert trial is not None
    # R4b activated this control. What this test pins is the barrier ordering,
    # not the authority -- but the authority has to be the activated one, because
    # an ordering proved over a refused run would prove nothing about the path
    # that actually publishes.
    assert trial.harbor_payload[AUTHORITY_KEY] == "host_attested"
    assert AUTHORITY_REASON_KEY not in trial.harbor_payload
    async with factory() as cleanup:
        await cleanup.execute(
            sa.delete(JobSubmission).where(JobSubmission.job_id == lease_probe_id)
        )
        await cleanup.commit()


class _TerminalRunner:
    def __init__(
        self,
        harbor_result: dict[str, Any],
        cleanup_state: Path,
        *,
        cleanup_ops: _FaultOps | None = None,
    ) -> None:
        self.harbor_result = harbor_result
        self.cleanup_state = cleanup_state
        self.cleanup_ops = cleanup_ops
        self.submissions: list[JobSpec] = []

    async def collect(self, _handle: RunHandle) -> dict[str, Any]:
        return self.harbor_result

    def discard_secrets(self, _job_id: UUID) -> EvidenceCleanupResult:
        if self.cleanup_ops is not None:
            return harbor_evidence._gc_plugin_state_pass(  # noqa: SLF001
                self.cleanup_state, (), self.cleanup_ops
            )
        return harbor_evidence.gc_plugin_state_pass(self.cleanup_state, ())

    async def submit(self, spec: JobSpec) -> RunHandle:
        self.submissions.append(spec)
        raise AssertionError("terminal evidence work must never relaunch Harbor")


async def test_r14a_cleanup_waits_for_durable_convergence_and_ack_waits_for_cleanup(
    engine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Receipt and relational rows commit before off-loop GC; ack follows GC."""

    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        existing_agent_ids = set(await session.scalars(sa.select(Agent.agent_id)))
        existing_model_ids = set(await session.scalars(sa.select(Model.model_id)))
        job = await _leased_job(session, submitted_by=None)
        attempts_before = job.attempts
        staged, harbor_result = _stage(tmp_path, job.job_id)
        cleanup_state = staged.child_exit_path.parent
        barrier = _Barrier("cleanup")
        ops = _FaultOps(barrier)
        monkeypatch.setattr(harbor_evidence, "_RealOps", lambda: ops)
        # R14a owns ordering; R12 owns the independent 50 ms GC budget contract.
        monkeypatch.setattr(
            harbor_evidence,
            "time",
            _FrozenClock,
        )

        runner = _TerminalRunner(harbor_result, cleanup_state, cleanup_ops=ops)
        job.output_dir = str(staged.output_dir)
        service = JobService(
            factory,
            replace(build_services(Settings()), runner=runner),
            WorkerSettings(lease_seconds=60),
        )
        job.terminal_status = RunStatus.SUCCEEDED
        await session.commit()

        ack_calls: list[UUID] = []
        real_ack = store.ack

        async def counted_ack(*args: Any, **kwargs: Any) -> None:
            ack_calls.append(args[1].job_id)
            await real_ack(*args, **kwargs)

        monkeypatch.setattr(store, "ack", counted_ack)
        poll = asyncio.create_task(service.poll(session, job))
        try:
            assert await barrier.wait_until_reached(), "cleanup barrier not reached"
            assert ack_calls == []
            assert (cleanup_state / "receipt.json").is_file()

            async with factory() as observer:
                durable_trial = await observer.scalar(
                    sa.select(Trial).where(Trial.job_id == job.job_id)
                )
                durable_job = await observer.get(JobSubmission, job.job_id)
                assert durable_trial is not None
                assert durable_trial.harbor_payload[AUTHORITY_KEY] == "host_attested"
                assert durable_job is not None
                assert durable_job.status is RunStatus.RUNNING
            await asyncio.wait_for(
                _heartbeat_once(factory, job.job_id), timeout=HEARTBEAT_BOUND_SECONDS
            )
            assert ack_calls == []
            assert cleanup_state.is_dir()
        finally:
            barrier.release.set()

        outcome = await asyncio.wait_for(poll, timeout=5)
        await session.commit()
        barrier.assert_consumed_once()
        assert outcome.status is RunStatus.SUCCEEDED
        assert ack_calls == [job.job_id]
        assert not cleanup_state.exists()
        assert runner.submissions == []
        assert job.attempts == attempts_before
        await session.execute(sa.delete(Trial).where(Trial.job_id == job.job_id))
        await session.execute(
            sa.delete(JobSubmission).where(JobSubmission.job_id == job.job_id)
        )
        if existing_agent_ids:
            await session.execute(
                sa.delete(Agent).where(Agent.agent_id.not_in(existing_agent_ids))
            )
        else:
            await session.execute(sa.delete(Agent))
        if existing_model_ids:
            await session.execute(
                sa.delete(Model).where(Model.model_id.not_in(existing_model_ids))
            )
        else:
            await session.execute(sa.delete(Model))
        await session.commit()


async def test_r14a_untampered_real_ops_worker_control_has_no_fault_selector(
    session: AsyncSession,
    users,
    tmp_path: Path,
) -> None:
    """The existing worker caller internally constructs only production `_RealOps`.

    This control deliberately does not stub the provider probe, so whether Docker
    can prove agent-session absence is a property of the host running the suite.
    That gives it two legitimate outcomes now that R4b has activated trust -- the
    attested one, or the exact liveness refusal -- and neither of them may expose
    a way to select a fault path, which is what this test is about.
    """

    job = await _leased_job(session, submitted_by="dev-contributor")
    attempts_before = job.attempts
    staged, harbor_result = _stage(tmp_path, job.job_id)
    cleanup_state = staged.child_exit_path.parent
    runner = _TerminalRunner(harbor_result, cleanup_state)
    job.output_dir = str(staged.output_dir)

    service = JobService(
        async_sessionmaker(session.bind, expire_on_commit=False),
        replace(build_services(Settings()), runner=runner),
        WorkerSettings(lease_seconds=60),
    )
    job.terminal_status = RunStatus.SUCCEEDED
    await session.commit()

    outcome = await service.poll(session, job)
    await session.commit()

    assert outcome.status is RunStatus.SUCCEEDED
    assert runner.submissions == []
    assert job.attempts == attempts_before
    assert not cleanup_state.exists()
    trial = await session.scalar(sa.select(Trial).where(Trial.job_id == job.job_id))
    assert trial is not None
    assert (
        trial.harbor_payload[AUTHORITY_KEY],
        trial.harbor_payload.get(AUTHORITY_REASON_KEY),
    ) in {
        ("host_attested", None),
        # `_provider_absence_reason` probes the agent session first and the
        # verifier session second, so either can be the one that fires on a
        # host where Docker answers. Listing only the agent reason made this
        # control flake on the second case; the omission predates R4b and is
        # fixed here because R4b rewrote these lines.
        ("invalid", "agent_session_absence_unproven"),
        ("invalid", "verifier_session_absence_unproven"),
        ("invalid", "verifier_isolation_unproven"),
    }

    public_parameters = inspect.signature(
        harbor_evidence.reconcile_completed_runs
    ).parameters
    assert "ops" not in public_parameters
    assert "_ops" not in public_parameters
    assert "_FaultOps" not in inspect.getsource(harbor_evidence)
    assert not {
        field
        for field in JobSpec.model_fields
        if "fault" in field.lower() or "barrier" in field.lower()
    }
